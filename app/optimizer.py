"""Optimización de rutas (VRP con capacidad) usando Google OR-Tools.

Por defecto las distancias se estiman con Haversine * factor urbano (offline).
Si defines OSRM_URL (p. ej. https://router.project-osrm.org) se usan distancias
reales por calle.
"""
import math
import os

import httpx
from ortools.constraint_solver import pywrapcp, routing_enums_pb2

URBAN_FACTOR = 1.3          # los caminos reales son ~30% más largos que la línea recta
AVG_SPEED_KMH = 30.0        # velocidad media urbana para estimar tiempos
OSRM_URL = os.environ.get("OSRM_URL")


def haversine_m(a, b):
    R = 6371000.0
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dla, dlo = la2 - la1, lo2 - lo1
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def distance_matrix(points):
    n = len(points)
    if OSRM_URL:
        try:
            coords = ";".join(f"{p[1]},{p[0]}" for p in points)
            r = httpx.get(f"{OSRM_URL}/table/v1/driving/{coords}",
                          params={"annotations": "distance"}, timeout=20)
            r.raise_for_status()
            m = r.json()["distances"]
            return [[int(x or 0) for x in row] for row in m]
        except Exception as e:  # cae a Haversine si OSRM falla
            print("OSRM falló, usando Haversine:", e)
    return [[int(haversine_m(points[i], points[j]) * URBAN_FACTOR) if i != j else 0
             for j in range(n)] for i in range(n)]


def optimize(depot, stops, vehicles, use_current_position=True, time_limit_s=5):
    """
    depot: (lat, lon)
    stops: [{id, lat, lon, demand}]
    vehicles: [{id, capacity, start: (lat, lon) | None}]
    Devuelve {routes: [{vehicle_id, stops:[ids], distance_m, load, eta_min}], unassigned:[ids]}
    """
    if not stops or not vehicles:
        return {"routes": [], "unassigned": [s["id"] for s in stops]}

    # nodos: 0 = depósito, 1..S = paradas, luego un nodo de inicio por vehículo
    points = [tuple(depot)] + [(s["lat"], s["lon"]) for s in stops]
    S = len(stops)
    starts = []
    for v in vehicles:
        if use_current_position and v.get("start"):
            points.append(tuple(v["start"]))
            starts.append(len(points) - 1)
        else:
            starts.append(0)
    ends = [0] * len(vehicles)

    dm = distance_matrix(points)
    manager = pywrapcp.RoutingIndexManager(len(points), len(vehicles), starts, ends)
    routing = pywrapcp.RoutingModel(manager)

    def dist_cb(i, j):
        return dm[manager.IndexToNode(i)][manager.IndexToNode(j)]
    t = routing.RegisterTransitCallback(dist_cb)
    routing.SetArcCostEvaluatorOfAllVehicles(t)

    demands = [0] + [s.get("demand", 1) for s in stops] + [0] * (len(points) - 1 - S)

    def dem_cb(i):
        return demands[manager.IndexToNode(i)]
    d = routing.RegisterUnaryTransitCallback(dem_cb)
    routing.AddDimensionWithVehicleCapacity(d, 0, [v["capacity"] for v in vehicles], True, "Carga")

    # permitir dejar paradas sin asignar (con penalización alta) en vez de fallar
    for node in range(1, S + 1):
        routing.AddDisjunction([manager.NodeToIndex(node)], 10_000_000)

    p = pywrapcp.DefaultRoutingSearchParameters()
    p.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    p.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    p.time_limit.seconds = time_limit_s
    sol = routing.SolveWithParameters(p)
    if not sol:
        return {"routes": [], "unassigned": [s["id"] for s in stops]}

    routes, assigned = [], set()
    for k, v in enumerate(vehicles):
        idx = routing.Start(k)
        seq, load, dist = [], 0, 0
        while not routing.IsEnd(idx):
            node = manager.IndexToNode(idx)
            if 1 <= node <= S:
                seq.append(stops[node - 1]["id"])
                load += stops[node - 1].get("demand", 1)
                assigned.add(stops[node - 1]["id"])
            nxt = sol.Value(routing.NextVar(idx))
            dist += dist_cb(idx, nxt)
            idx = nxt
        routes.append({
            "vehicle_id": v["id"], "stops": seq, "load": load,
            "distance_m": dist,
            "eta_min": round(dist / 1000 / AVG_SPEED_KMH * 60 + 5 * len(seq), 1),  # +5 min por parada
        })
    return {"routes": routes,
            "unassigned": [s["id"] for s in stops if s["id"] not in assigned]}
