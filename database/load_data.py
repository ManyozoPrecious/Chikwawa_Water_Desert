"""Load the processed Chikwawa data into PostGIS (and prepare it for the app).

Run once, from the project folder, after prepare_data.py has produced data/processed/:

    pip install psycopg2-binary
    export DATABASE_URL="postgresql://user:password@localhost:5432/chikwawa_water"
    python database/load_data.py

WARNING: this DROPS and recreates water_points, settlements and admin_boundaries,
so it is safe to re-run whenever the data changes.

Optional village names: run `python database/prepare_data.py --places-only` first (see README).

Optional extra boreholes: put a CSV at data/extra_water_points.csv with the header
    name,source,status,lat,lon
(status = functional or non-functional). They are added to the WPDx points.
"""
import csv
import os
import sys

import psycopg2
from psycopg2.extras import execute_values

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PROCESSED = os.path.join(ROOT, "data", "processed")
EXTRA = os.path.join(ROOT, "data", "extra_water_points.csv")
DB_DIR = os.path.join(ROOT, "database")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/chikwawa_water")

# Repaired, polygon-only, multi version of whatever WKB we load.
GEOM = "ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_SetSRID(ST_GeomFromWKB(%s), 4326)), 3))"


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def run_sql_file(cur, name):
    with open(os.path.join(DB_DIR, name), encoding="utf-8") as f:
        cur.execute(f.read())


def main():
    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()
    print("Connected. Recreating tables...")
    cur.execute("DROP TABLE IF EXISTS water_points, settlements, places, admin_boundaries CASCADE;")
    run_sql_file(cur, "schema.sql")

    # 1. Boundaries --------------------------------------------------------
    rows = read_csv(os.path.join(PROCESSED, "chikwawa_boundaries.csv"))
    execute_values(
        cur,
        "INSERT INTO admin_boundaries (pcode, name, level, geom) VALUES %s",
        [(r["pcode"], r["name"], r["level"], psycopg2.Binary(bytes.fromhex(r["wkb_hex"]))) for r in rows],
        template=f"(%s, %s, %s, {GEOM})",
    )
    print(f"  boundaries: {len(rows)}")

    # 2. Settlements: load to a temp table, then assign each to a TA -------
    rows = read_csv(os.path.join(PROCESSED, "chikwawa_settlements.csv"))
    cur.execute("""CREATE TEMP TABLE stg_settlements (
                       grid3_id INT, type TEXT, building_count INT, mgrs_code TEXT,
                       geom GEOMETRY(MultiPolygon, 4326)) ON COMMIT DROP""")
    execute_values(
        cur,
        "INSERT INTO stg_settlements (grid3_id, type, building_count, mgrs_code, geom) VALUES %s",
        [(int(r["grid3_id"]), r["type"], int(float(r["building_count"] or 0)), r["mgrs_code"],
          psycopg2.Binary(bytes.fromhex(r["wkb_hex"]))) for r in rows],
        template=f"(%s, %s, %s, %s, {GEOM})",
        page_size=200,
    )
    cur.execute("""
        INSERT INTO settlements (grid3_id, name, settlement_type, ta, building_count, geom)
        SELECT s.grid3_id, 'Unnamed ' || lower(s.type) || ' (' || s.mgrs_code || ')', s.type, b.name, s.building_count, s.geom
        FROM stg_settlements s
        JOIN admin_boundaries b
          ON b.level = 'ta' AND ST_Intersects(b.geom, ST_PointOnSurface(s.geom))""")
    print(f"  settlements: {cur.rowcount} (of {len(rows)} loaded; the rest fell outside every Chikwawa TA)")

    # 3. Water points ------------------------------------------------------
    pts = [(r["name"], r["source"], r["status"], r["status_detail"], float(r["lon"]), float(r["lat"]))
           for r in read_csv(os.path.join(PROCESSED, "chikwawa_water_points.csv"))]
    if os.path.exists(EXTRA):
        extra = read_csv(EXTRA)
        pts += [(r["name"], r.get("source") or "extra", r["status"].strip().lower(), r["status"],
                 float(r["lon"]), float(r["lat"])) for r in extra]
        print(f"  extra water points file: {len(extra)} rows")
    execute_values(
        cur,
        "INSERT INTO water_points (name, source, status, status_detail, geom) VALUES %s",
        pts,
        template="(%s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))",
    )
    cur.execute("""UPDATE water_points w SET ta = b.name
                   FROM admin_boundaries b
                   WHERE b.level = 'ta' AND ST_Intersects(b.geom, w.geom)""")
    print(f"  water points: {len(pts)}")

    # 4. Named places (optional): used to name settlements -------------------
    places_path = os.path.join(PROCESSED, "chikwawa_places.csv")
    have_places = os.path.exists(places_path)
    if have_places:
        prow = read_csv(places_path)
        execute_values(
            cur,
            "INSERT INTO places (name, source, feature_type, population, geom) VALUES %s",
            [(r["name"], r["source"], r["feature_type"], int(r["population"] or 0),
              float(r["lon"]), float(r["lat"])) for r in prow],
            template="(%s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))",
        )
        print(f"  named places: {len(prow)}")
    else:
        print("  no data/processed/chikwawa_places.csv: settlements keep their 'Unnamed' labels")

    # 5. Projected columns and indexes ------------------------------------
    print("Adding metre-based geometry columns and indexes...")
    run_sql_file(cur, "prepare_utm.sql")

    # 6. Name settlements after the nearest place ------------------------------
    #    within 1.5 km: "<place>";  1.5-5 km: "Near <place>" (so it is clear the match is loose)
    if have_places:
        cur.execute("""
            WITH n AS (
                SELECT s.id, p.name AS pname,
                       ST_Distance(ST_Centroid(s.geom_utm), p.geom_utm) AS d
                FROM settlements s
                CROSS JOIN LATERAL (
                    SELECT name, geom_utm FROM places
                    ORDER BY geom_utm <-> ST_Centroid(s.geom_utm)
                    LIMIT 1
                ) p
            ), labelled AS (
                SELECT n.id,
                       CASE WHEN n.d <= 1500 THEN n.pname ELSE 'Near ' || n.pname END AS label
                FROM n
                WHERE n.d <= 5000
            ), ranked AS (
                SELECT l.id, l.label,
                       ROW_NUMBER() OVER (PARTITION BY l.label
                                          ORDER BY s.building_count DESC NULLS LAST, l.id) AS rn
                FROM labelled l JOIN settlements s ON s.id = l.id
            )
            UPDATE settlements s
            SET name = CASE WHEN r.rn = 1 THEN r.label ELSE r.label || ' (area ' || r.rn || ')' END
            FROM ranked r
            WHERE r.id = s.id""")
        print(f"  settlements given a place name: {cur.rowcount}")
    conn.commit()

    # 5. Summary -----------------------------------------------------------
    cur.execute("SELECT status, COUNT(*), COUNT(ta) FROM water_points GROUP BY status")
    print("\nWater points by status (total, inside a Chikwawa TA):", cur.fetchall())
    cur.execute("SELECT COUNT(*) FILTER (WHERE name NOT LIKE 'Unnamed%'), COUNT(*) FROM settlements")
    print("Settlements with a place name / total:", cur.fetchone())
    cur.execute("SELECT ta, COUNT(*), SUM(building_count) FROM settlements GROUP BY ta ORDER BY ta")
    print("Settlements per TA (count, buildings):")
    for ta, n, b in cur.fetchall():
        print(f"  {ta:<20} {n:>5} {b:>8}")
    cur.close()
    conn.close()
    print("\nDone. Start the app:  cd backend && uvicorn main:app --port 8000")


if __name__ == "__main__":
    try:
        main()
    except psycopg2.OperationalError as e:
        sys.exit(f"Could not connect to the database: {e}\nSet DATABASE_URL first.")
