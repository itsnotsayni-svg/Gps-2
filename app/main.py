import json
import os
import random
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db
from .optimizer import optimize
from .clients import router as clients_router

app = FastAPI(title="Flota GPS", version="1.0")
app.include_router(clients_router)
STATIC = os.path.join(os.path.dirname(__file__), "static")
API_KEY = os.environ.get("FLOTA_API_KEY")  # opcional: protege el envío de GPS

DEFAULT_DEPOT = (-33.052517, -71.431533)  # Peyronet 1294, Quilpué


@app.on_event("startup")
def startup():
    db.init()


# ---------- WebSocket (tiempo real) ----------
class Hub:
    def __init__(self):
        self.clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.clients.add(ws)

    def disconnect(self, ws: WebSocket):
        self.clients.discard(ws)

    async def broadcast(self, msg: dict):
        dead = []
        for ws in self.clients:
            try:
                await ws.send_text(json.dumps(msg))
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


hub = Hub()


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await hub.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        hub.disconnect(ws)


# ---------- Modelos ----------
class VehicleIn(BaseModel):
    name: str
    capacity: int = Field(1000, ge=1)  # kilos


class GpsIn(BaseModel):
    vehicle_id: int
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    speed: float = 0


class StopIn(BaseModel):
    name: str
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    demand: int = Field(1, ge=0)  # kilos


class OptimizeIn(BaseModel):
    depot_lat: Optional[float] = None
    depot_lon: Optional[float] = None
    use_current_position: bool = True
    only_pending: bool = True


# ---------- Vehículos ----------
@app.post("/api/vehicles")
def create_vehicle(v: VehicleIn):
    with db.conn() as c:
        cur = c.execute("INSERT INTO vehicles(name, capacity) VALUES (?,?)", (v.name, v.capacity))
        return {"id": cur.lastrowid, **v.model_dump()}


@app.put("/api/vehicles/{vid}")
def update_vehicle(vid: int, v: VehicleIn):
    with db.conn() as c:
        c.execute("UPDATE vehicles SET name=?, capacity=? WHERE id=?", (v.name, v.capacity, vid))
    return {"id": vid, **v.model_dump()}


@app.get("/api/vehicles")
def list_vehicles():
    with db.conn() as c:
        vs = db.rows(c.execute("SELECT * FROM vehicles ORDER BY id"))
        for v in vs:
            p = c.execute("SELECT lat, lon, speed, ts FROM positions WHERE vehicle_id=? "
                          "ORDER BY id DESC LIMIT 1", (v["id"],)).fetchone()
            v["last"] = dict(p) if p else None
        return vs


@app.delete("/api/vehicles/{vid}")
def delete_vehicle(vid: int):
    with db.conn() as c:
        c.execute("DELETE FROM vehicles WHERE id=?", (vid,))
    return {"ok": True}


@app.get("/api/vehicles/{vid}/track")
def track(vid: int, limit: int = 500):
    with db.conn() as c:
        return db.rows(c.execute(
            "SELECT lat, lon, speed, ts FROM positions WHERE vehicle_id=? "
            "ORDER BY id DESC LIMIT ?", (vid, limit)))[::-1]


# ---------- GPS ----------
@app.post("/api/gps")
async def ingest_gps(p: GpsIn, x_api_key: Optional[str] = Header(None)):
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(401, "API key inválida")
    with db.conn() as c:
        if not c.execute("SELECT 1 FROM vehicles WHERE id=?", (p.vehicle_id,)).fetchone():
            raise HTTPException(404, "Vehículo no existe")
        c.execute("INSERT INTO positions(vehicle_id, lat, lon, speed) VALUES (?,?,?,?)",
                  (p.vehicle_id, p.lat, p.lon, p.speed))
        # auto-completar parada si el vehículo está a < 50 m de su siguiente parada
        done = await _auto_arrive(c, p)
    await hub.broadcast({"type": "position", **p.model_dump()})
    for sid in done:
        await hub.broadcast({"type": "stop_done", "stop_id": sid})
    return {"ok": True, "stops_completed": done}


async def _auto_arrive(c, p: GpsIn):
    from .optimizer import haversine_m
    nxt = c.execute("SELECT * FROM stops WHERE vehicle_id=? AND status='pendiente' "
                    "ORDER BY seq LIMIT 1", (p.vehicle_id,)).fetchone()
    if nxt and haversine_m((p.lat, p.lon), (nxt["lat"], nxt["lon"])) < 50:
        c.execute("UPDATE stops SET status='completada' WHERE id=?", (nxt["id"],))
        return [nxt["id"]]
    return []


# ---------- Paradas ----------
@app.post("/api/stops")
def create_stop(s: StopIn):
    with db.conn() as c:
        cur = c.execute("INSERT INTO stops(name, lat, lon, demand) VALUES (?,?,?,?)",
                        (s.name, s.lat, s.lon, s.demand))
        return {"id": cur.lastrowid, **s.model_dump(), "status": "pendiente"}


@app.get("/api/stops")
def list_stops():
    with db.conn() as c:
        return db.rows(c.execute("SELECT * FROM stops ORDER BY vehicle_id, seq, id"))


@app.delete("/api/stops/{sid}")
def delete_stop(sid: int):
    with db.conn() as c:
        c.execute("DELETE FROM stops WHERE id=?", (sid,))
    return {"ok": True}


@app.post("/api/stops/{sid}/complete")
async def complete_stop(sid: int):
    with db.conn() as c:
        c.execute("UPDATE stops SET status='completada' WHERE id=?", (sid,))
    await hub.broadcast({"type": "stop_done", "stop_id": sid})
    return {"ok": True}


# ---------- Optimización ----------
@app.post("/api/optimize")
async def run_optimize(o: OptimizeIn):
    with db.conn() as c:
        if o.depot_lat is not None and o.depot_lon is not None:
            c.execute("INSERT OR REPLACE INTO settings VALUES ('depot', ?)",
                      (json.dumps([o.depot_lat, o.depot_lon]),))
        row = c.execute("SELECT value FROM settings WHERE key='depot'").fetchone()
        depot = tuple(json.loads(row["value"])) if row else DEFAULT_DEPOT

        q = "SELECT * FROM stops" + (" WHERE status='pendiente'" if o.only_pending else "")
        stops = db.rows(c.execute(q))
        vehicles = db.rows(c.execute("SELECT * FROM vehicles"))
        for v in vehicles:
            p = c.execute("SELECT lat, lon FROM positions WHERE vehicle_id=? "
                          "ORDER BY id DESC LIMIT 1", (v["id"],)).fetchone()
            v["start"] = (p["lat"], p["lon"]) if p else None

        if not stops:
            raise HTTPException(400, "No hay paradas pendientes")
        if not vehicles:
            raise HTTPException(400, "No hay vehículos")

        result = optimize(depot, stops, vehicles, o.use_current_position)

        c.execute("UPDATE stops SET vehicle_id=NULL, seq=NULL WHERE status='pendiente'")
        for r in result["routes"]:
            for i, sid in enumerate(r["stops"], 1):
                c.execute("UPDATE stops SET vehicle_id=?, seq=? WHERE id=?",
                          (r["vehicle_id"], i, sid))
    result["depot"] = depot
    await hub.broadcast({"type": "routes_updated"})
    return result


@app.get("/api/routes")
def current_routes():
    with db.conn() as c:
        stops = db.rows(c.execute(
            "SELECT * FROM stops WHERE vehicle_id IS NOT NULL ORDER BY vehicle_id, seq"))
        row = c.execute("SELECT value FROM settings WHERE key='depot'").fetchone()
    routes = {}
    for s in stops:
        routes.setdefault(s["vehicle_id"], []).append(s)
    depot = json.loads(row["value"]) if row else list(DEFAULT_DEPOT)
    return {"depot": depot, "routes": routes}


# ---------- Datos de demostración ----------
@app.post("/api/demo")
def demo(n_vehicles: int = 3, n_stops: int = 15):
    random.seed()
    lat0, lon0 = DEFAULT_DEPOT
    with db.conn() as c:
        for t in ("positions", "stops", "vehicles", "settings"):
            c.execute(f"DELETE FROM {t}")
        c.execute("INSERT INTO settings VALUES ('depot', ?)", (json.dumps([lat0, lon0]),))
        for i in range(n_vehicles):
            c.execute("INSERT INTO vehicles(name, capacity) VALUES (?,?)",
                      (f"Camión {i + 1}", 1000))
        for i in range(n_stops):
            c.execute("INSERT INTO stops(name, lat, lon, demand) VALUES (?,?,?,?)",
                      (f"Cliente {i + 1}", lat0 + random.uniform(-0.05, 0.05),
                       lon0 + random.uniform(-0.06, 0.06), random.randint(20, 150)))
    return {"vehicles": n_vehicles, "stops": n_stops}


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/driver")
def driver():
    return FileResponse(os.path.join(STATIC, "driver.html"))


app.mount("/static", StaticFiles(directory=STATIC), name="static")
