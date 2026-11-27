"""Directorio de clientes guardados + creación del reparto del día con los que pidieron."""
import os
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import db

router = APIRouter()
STATIC = os.path.join(os.path.dirname(__file__), "static")


def _ensure():
    with db.conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            address TEXT NOT NULL DEFAULT '',
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            demand INTEGER NOT NULL DEFAULT 1
        )""")


_ensure()


class ClientIn(BaseModel):
    name: str = Field(min_length=1)
    address: str = ""
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    demand: int = Field(1, ge=0)


class OrderItem(BaseModel):
    client_id: int
    demand: Optional[int] = Field(None, ge=0)


class OrderIn(BaseModel):
    items: List[OrderItem]
    replace: bool = True  # borra las paradas anteriores antes de crear el reparto


class ImportIn(BaseModel):
    clients: List[ClientIn]


@router.get("/clientes")
def page():
    return FileResponse(os.path.join(STATIC, "clientes.html"))


@router.get("/api/clients")
def list_clients():
    with db.conn() as c:
        return db.rows(c.execute("SELECT * FROM clients ORDER BY name COLLATE NOCASE"))


@router.post("/api/clients")
def create_client(cl: ClientIn):
    with db.conn() as c:
        cur = c.execute("INSERT INTO clients(name, address, lat, lon, demand) VALUES (?,?,?,?,?)",
                        (cl.name.strip(), cl.address.strip(), cl.lat, cl.lon, cl.demand))
        return {"id": cur.lastrowid, **cl.model_dump()}


@router.delete("/api/clients/{cid}")
def delete_client(cid: int):
    with db.conn() as c:
        c.execute("DELETE FROM clients WHERE id=?", (cid,))
    return {"ok": True}


@router.post("/api/clients/import")
def import_clients(data: ImportIn):
    with db.conn() as c:
        for cl in data.clients:
            c.execute("INSERT INTO clients(name, address, lat, lon, demand) VALUES (?,?,?,?,?)",
                      (cl.name.strip(), cl.address.strip(), cl.lat, cl.lon, cl.demand))
    return {"imported": len(data.clients)}


@router.post("/api/clients/order")
def create_order(o: OrderIn):
    """Crea las paradas del día solo con los clientes seleccionados."""
    if not o.items:
        raise HTTPException(400, "No seleccionaste ningún cliente")
    with db.conn() as c:
        found = []
        for it in o.items:
            row = c.execute("SELECT * FROM clients WHERE id=?", (it.client_id,)).fetchone()
            if row:
                found.append((row, it.demand if it.demand is not None else row["demand"]))
        if not found:
            raise HTTPException(404, "Los clientes seleccionados no existen")
        if o.replace:
            c.execute("DELETE FROM stops")
        for row, demand in found:
            c.execute("INSERT INTO stops(name, lat, lon, demand) VALUES (?,?,?,?)",
                      (row["name"], row["lat"], row["lon"], demand))
    return {"created": len(found)}
