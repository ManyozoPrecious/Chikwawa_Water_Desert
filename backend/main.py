"""Chikwawa water desert API.

Run from the backend/ folder:
    uvicorn main:app --reload --port 8000
Then open http://localhost:8000 (the front end is served from the same app).

All spatial analysis runs inside PostGIS on the projected columns (geom_utm,
EPSG:32736, metres). Results are transformed back to EPSG:4326 for Leaflet.
"""
import json
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

import db


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_pool()
    yield
    db.close_pool()


app = FastAPI(title="Chikwawa Water Deserts API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

EMPTY_FC = {"type": "FeatureCollection", "features": []}

# Shared CTEs.
#   sel   : settlements in the chosen TA (all of Chikwawa if :ta is NULL)
#   wp    : functional boreholes within :r metres of those settlements. Boreholes
#           just across a TA or district boundary still count, because villagers
#           can walk to them.
#   cover : union of the :r metre service buffers around those boreholes
#           (ST_Buffer + ST_Union). An empty collection is used if there are none.
CTES = """
WITH sel AS (
    SELECT id, name, ta, settlement_type, building_count, geom_utm
    FROM settlements
    WHERE (%(ta)s::text IS NULL OR ta = %(ta)s)
),
wp AS (
    SELECT w.id, w.name, w.geom_utm
    FROM water_points w
    WHERE w.status = 'functional'
      AND EXISTS (
          SELECT 1 FROM sel s WHERE ST_DWithin(s.geom_utm, w.geom_utm, %(r)s)
      )
),
cover AS (
    SELECT COALESCE(
        ST_Union(ST_Buffer(geom_utm, %(r)s)),
        ST_GeomFromText('GEOMETRYCOLLECTION EMPTY', 32736)
    ) AS g
    FROM wp
)
"""

# Per-settlement distance from its centroid to the nearest functional borehole
# anywhere in the database (KNN: ORDER BY <-> uses the GiST index).
NEAREST_LATERAL = """
CROSS JOIN LATERAL (
    SELECT ST_Distance(ST_Centroid(s.geom_utm), w.geom_utm) AS dist_m
    FROM water_points w
    WHERE w.status = 'functional'
    ORDER BY w.geom_utm <-> ST_Centroid(s.geom_utm)
    LIMIT 1
) n
"""


def _params(radius: int, ta: Optional[str]):
    return {"r": radius, "ta": ta or None}


@app.get("/api/tas")
def list_tas():
    rows = db.query_all("SELECT name FROM admin_boundaries WHERE level = 'ta' ORDER BY name")
    return [r["name"] for r in rows]


@app.get("/api/boundaries")
def boundaries(ta: Optional[str] = None):
    sql = """
    SELECT json_build_object(
        'type', 'FeatureCollection',
        'features', COALESCE(json_agg(json_build_object(
            'type', 'Feature',
            'geometry', ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, 0.0005), 5)::json,
            'properties', json_build_object('name', name)
        )), '[]'::json)
    ) AS fc
    FROM admin_boundaries
    WHERE level = 'ta' AND (%(ta)s::text IS NULL OR name = %(ta)s)
    """
    return db.query_one(sql, {"ta": ta or None})["fc"]


@app.get("/api/water-points")
def water_points(
    ta: Optional[str] = None,
    status: str = Query("all", pattern="^(functional|non-functional|all)$"),
    radius: int = Query(1000, ge=50, le=5000),
):
    sql = CTES + """
    SELECT json_build_object(
        'type', 'FeatureCollection',
        'features', COALESCE(json_agg(json_build_object(
            'type', 'Feature',
            'geometry', ST_AsGeoJSON(w.geom, 6)::json,
            'properties', json_build_object(
                'name', w.name, 'status', w.status, 'status_detail', w.status_detail,
                'ta', w.ta, 'source', w.source)
        )), '[]'::json)
    ) AS fc
    FROM water_points w
    WHERE (%(status)s = 'all' OR w.status = %(status)s)
      AND EXISTS (SELECT 1 FROM sel s WHERE ST_DWithin(s.geom_utm, w.geom_utm, %(r)s))
    """
    params = _params(radius, ta)
    params["status"] = status
    return db.query_one(sql, params)["fc"]


@app.get("/api/coverage")
def coverage(radius: int = Query(500, ge=50, le=5000), ta: Optional[str] = None):
    sql = CTES + """
    SELECT ST_AsGeoJSON(ST_Transform(g, 4326), 5) AS geojson
    FROM cover
    WHERE NOT ST_IsEmpty(g)
    """
    row = db.query_one(sql, _params(radius, ta))
    if not row or not row["geojson"]:
        return EMPTY_FC
    return json.loads(row["geojson"])


@app.get("/api/deserts")
def deserts(radius: int = Query(500, ge=50, le=5000), ta: Optional[str] = None):
    # ST_Difference: settlement area minus the served area = unserved "water desert".
    sql = CTES + """
    SELECT json_build_object(
        'type', 'FeatureCollection',
        'features', COALESCE(json_agg(json_build_object(
            'type', 'Feature',
            'geometry', ST_AsGeoJSON(ST_Transform(d.geom, 4326), 5)::json,
            'properties', json_build_object(
                'name', d.name, 'ta', d.ta, 'building_count', d.building_count)
        )), '[]'::json)
    ) AS fc
    FROM (
        SELECT s.name, s.ta, s.building_count,
               ST_SimplifyPreserveTopology(ST_Difference(s.geom_utm, c.g), 3) AS geom
        FROM sel s CROSS JOIN cover c
    ) d
    WHERE NOT ST_IsEmpty(d.geom)
    """
    return db.query_one(sql, _params(radius, ta))["fc"]


@app.get("/api/priority")
def priority(
    radius: int = Query(500, ge=50, le=5000),
    ta: Optional[str] = None,
    limit: int = Query(10, ge=1, le=100),
    sort: str = Query("buildings", pattern="^(buildings|distance)$"),
):
    """Unserved settlements. sort=buildings puts the biggest settlements first;
    sort=distance puts the ones furthest from a working borehole first."""
    order = (
        "s.building_count DESC NULLS LAST, n.dist_m DESC"
        if sort == "buildings"
        else "n.dist_m DESC, s.building_count DESC NULLS LAST"
    )
    sql = f"""
    WITH sel AS (
        SELECT id, name, ta, settlement_type, building_count, geom_utm
        FROM settlements
        WHERE (%(ta)s::text IS NULL OR ta = %(ta)s)
    )
    SELECT s.name, s.ta, s.settlement_type, s.building_count,
           round(n.dist_m::numeric, 0)::int AS dist_m,
           ST_Y(ST_Transform(ST_Centroid(s.geom_utm), 4326)) AS lat,
           ST_X(ST_Transform(ST_Centroid(s.geom_utm), 4326)) AS lon
    FROM sel s
    {NEAREST_LATERAL}
    WHERE n.dist_m > %(r)s
    ORDER BY {order}
    LIMIT %(limit)s
    """
    params = _params(radius, ta)
    params["limit"] = limit
    return db.query_all(sql, params)


@app.get("/api/stats")
def stats(radius: int = Query(500, ge=50, le=5000), ta: Optional[str] = None):
    sql = CTES + f"""
    , per_village AS (
        SELECT s.id, s.building_count,
               ST_Area(s.geom_utm) AS area_total,
               ST_Area(ST_Difference(s.geom_utm, c.g)) AS area_unserved,
               n.dist_m
        FROM sel s
        CROSS JOIN cover c
        {NEAREST_LATERAL}
    )
    SELECT
        COALESCE(100 * (1 - SUM(area_unserved) / NULLIF(SUM(area_total), 0)), 0) AS served_pct,
        COUNT(*) FILTER (WHERE dist_m > %(r)s) AS villages_unserved,
        COALESCE(SUM(building_count) FILTER (WHERE dist_m > %(r)s), 0) AS buildings_unserved,
        COUNT(*) AS villages_total,
        COALESCE(SUM(building_count), 0) AS buildings_total,
        (SELECT COUNT(*) FROM wp) AS boreholes_functional
    FROM per_village
    """
    row = db.query_one(sql, _params(radius, ta))
    return {
        "served_pct": float(row["served_pct"]),
        "villages_unserved": int(row["villages_unserved"]),
        "buildings_unserved": int(row["buildings_unserved"]),
        "villages_total": int(row["villages_total"]),
        "buildings_total": int(row["buildings_total"]),
        "boreholes_functional": int(row["boreholes_functional"]),
    }


@app.get("/api/nearest")
def nearest(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)):
    sql = """
    WITH p AS (
        SELECT ST_Transform(ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326), 32736) AS g
    )
    SELECT w.name,
           round(ST_Distance(w.geom_utm, p.g)::numeric, 0)::int AS dist_m,
           ST_Y(w.geom) AS lat,
           ST_X(w.geom) AS lon
    FROM water_points w, p
    WHERE w.status = 'functional'
    ORDER BY w.geom_utm <-> p.g
    LIMIT 1
    """
    row = db.query_one(sql, {"lat": lat, "lon": lon})
    if not row:
        raise HTTPException(status_code=404, detail="No functional boreholes in the database")
    return row


# Serve the front end from the same app, so one command runs the whole demo.
# Registered last so it never shadows the /api routes.
_FRONTEND = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.isdir(_FRONTEND):
    app.mount("/", StaticFiles(directory=_FRONTEND, html=True), name="frontend")
