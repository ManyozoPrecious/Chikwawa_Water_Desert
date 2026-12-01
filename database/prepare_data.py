"""Turn the raw national datasets into small Chikwawa-only files (data/processed/).

No GDAL / geopandas needed: only Python 3 + numpy.

Inputs (data/raw/):
  mwi_admin2.*, mwi_admin3.*   OCHA admin boundaries (district and TA level)
  wpdx_*.csv                   WPDx-Basic exports (any number; combined and de-duplicated)
  places_geonames_MW.txt       (optional) GeoNames Malawi dump, for village names
  places_osm.geojson           (optional) Overpass Turbo export of place nodes, for village names
  Malawi_Villages.csv          (optional) national village list (census enumeration areas), for village names
  GRID3_MWI_settlement_extents_v3_0.gpkg   (393 MB: too big for Git, keep it
                               anywhere on your computer and pass --gpkg PATH)

Outputs (data/processed/, small enough to commit to Git):
  chikwawa_boundaries.csv    district + 12 TAs (WKB hex, EPSG:4326)
  chikwawa_settlements.csv   GRID3 settlement polygons inside Chikwawa
  chikwawa_water_points.csv  WPDx points in and near Chikwawa

  chikwawa_places.csv      named places in and near the district (if place files exist)

Usage:  python database/prepare_data.py --gpkg "C:/path/GRID3_MWI_settlement_extents_v3_0.gpkg"
"""
import argparse
import csv
import glob
import json
import os
import sqlite3
import struct
from collections import Counter

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RAW = os.path.join(ROOT, "data", "raw")
OUT = os.path.join(ROOT, "data", "processed")

DISTRICT = "Chikwawa"
NEAR_MARGIN_DEG = 0.15      # keep water points up to ~15 km outside the district box

# WPDx status_clean -> our two values. Change here if your group decides differently.
STATUS_MAP = {
    "Functional": "functional",
    "Functional, needs repair": "functional",      # still gives water, flagged in notes
    "Non-Functional": "non-functional",
    "Non-Functional, dry season": "non-functional",
    "Abandoned/Decommissioned": "non-functional",
}


# ---------------------------------------------------------------- shapefile ---
def read_dbf(path):
    with open(path, "rb") as f:
        h = f.read(32)
        n = struct.unpack("<I", h[4:8])[0]
        header_len, rec_len = struct.unpack("<HH", h[8:12])
        fields = []
        while True:
            d = f.read(32)
            if d[0] == 0x0D:
                break
            fields.append((d[:11].split(b"\0")[0].decode(), d[16]))
        f.seek(header_len)
        rows = []
        for _ in range(n):
            rec = f.read(rec_len)
            pos, row = 1, {}
            for name, length in fields:
                row[name] = rec[pos:pos + length].decode("utf-8", "ignore").strip()
                pos += length
            rows.append(row)
    return rows


def read_shp_record(base, index):
    """Return (parts, points) of polygon record `index` using the .shx offsets."""
    with open(base + ".shx", "rb") as f:
        f.seek(100 + 8 * index)
        offset_words, _ = struct.unpack(">II", f.read(8))
    with open(base + ".shp", "rb") as f:
        f.seek(offset_words * 2 + 8)                       # skip record header
        shape_type = struct.unpack("<i", f.read(4))[0]
        if shape_type not in (5, 15, 25):
            raise ValueError(f"unexpected shape type {shape_type}")
        f.read(32)                                          # bbox
        n_parts, n_points = struct.unpack("<ii", f.read(8))
        parts = list(struct.unpack(f"<{n_parts}i", f.read(4 * n_parts)))
        pts = np.frombuffer(f.read(16 * n_points), dtype="<f8").reshape(-1, 2)
    return parts, pts


def rings_of(parts, pts):
    ends = parts[1:] + [len(pts)]
    return [pts[a:b] for a, b in zip(parts, ends)]


def signed_area(ring):
    x, y = ring[:, 0], ring[:, 1]
    return 0.5 * float(np.sum(x[:-1] * y[1:] - x[1:] * y[:-1]))


def multipolygon_wkb(rings):
    """Shapefile rings -> WKB MultiPolygon. Clockwise = outer ring, counter-clockwise = hole."""
    polys = []
    for ring in rings:
        if len(ring) < 4:
            continue
        if signed_area(ring) <= 0 or not polys:            # outer
            polys.append([ring])
        else:                                              # hole
            polys[-1].append(ring)
    out = bytearray(struct.pack("<BII", 1, 6, len(polys)))
    for rs in polys:
        out += struct.pack("<BII", 1, 3, len(rs))
        for r in rs:
            out += struct.pack("<I", len(r)) + np.ascontiguousarray(r, dtype="<f8").tobytes()
    return bytes(out)


def points_in_rings(px, py, rings, chunk=400):
    """Even-odd point-in-polygon for many points at once."""
    x1 = np.concatenate([r[:-1, 0] for r in rings])
    y1 = np.concatenate([r[:-1, 1] for r in rings])
    x2 = np.concatenate([r[1:, 0] for r in rings])
    y2 = np.concatenate([r[1:, 1] for r in rings])
    inside = np.zeros(len(px), dtype=bool)
    for s in range(0, len(px), chunk):
        sx = px[s:s + chunk, None]
        sy = py[s:s + chunk, None]
        straddle = (y1 > sy) != (y2 > sy)
        with np.errstate(divide="ignore", invalid="ignore"):
            xcross = (x2 - x1) * (sy - y1) / (y2 - y1) + x1
        inside[s:s + chunk] = ((straddle & (sx < xcross)).sum(axis=1) % 2) == 1
    return inside


# --------------------------------------------------------------- geopackage ---
def gpkg_wkb(blob):
    """Strip the GeoPackage header, return plain WKB."""
    flags = blob[3]
    env = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[(flags >> 1) & 7]
    return bytes(blob[8 + env:])


# ------------------------------------------------------------------- places ---
def write_places(minx, maxx, miny, maxy, margin=0.05):
    """Collect village names from GeoNames and/or OSM files, if present."""
    out_rows = []
    geonames = os.path.join(RAW, "places_geonames_MW.txt")
    if os.path.exists(geonames):
        with open(geonames, encoding="utf-8") as f:
            for line in f:
                c = line.rstrip("\n").split("\t")
                if len(c) < 15 or c[6] != "P":                 # P = populated place
                    continue
                lat, lon = float(c[4]), float(c[5])
                if minx - margin <= lon <= maxx + margin and miny - margin <= lat <= maxy + margin:
                    out_rows.append([c[1], "GeoNames", c[7], int(c[14] or 0), lat, lon])
    osm = os.path.join(RAW, "places_osm.geojson")
    if os.path.exists(osm):
        with open(osm, encoding="utf-8") as f:
            for feat in json.load(f).get("features", []):
                geom, props = feat.get("geometry") or {}, feat.get("properties") or {}
                name = props.get("name")
                if geom.get("type") != "Point" or not name:
                    continue
                lon, lat = geom["coordinates"][:2]
                if minx - margin <= lon <= maxx + margin and miny - margin <= lat <= maxy + margin:
                    out_rows.append([name, "OSM", props.get("place", ""), 0, lat, lon])
    villages = os.path.join(RAW, "Malawi_Villages.csv")
    if os.path.exists(villages):
        # Use the `longitude`/`latitude` columns: they match UTMEAST/UTMNORTH (UTM 36S, WGS84).
        # X_COORD/Y_COORD are about 2 km off, so they are NOT used.
        # Several villages share one point (the centre of their enumeration area); all are kept.
        seen, n_vil = set(), 0
        with open(villages, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                name = (r.get("NAME") or "").strip()
                if not name or r.get("UNIT") != "Vil":        # skip blank names and the 'TA' rows
                    continue
                try:
                    lat, lon = float(r["latitude"]), float(r["longitude"])
                except (TypeError, ValueError):
                    continue
                if not (minx - margin <= lon <= maxx + margin and miny - margin <= lat <= maxy + margin):
                    continue
                key = (name.lower(), round(lat, 5), round(lon, 5))
                if key in seen:
                    continue
                seen.add(key)
                out_rows.append([name, "Malawi Villages", "village", 0, lat, lon])
                n_vil += 1
        print(f"places: {n_vil} villages from Malawi_Villages.csv")
    if not out_rows:
        print("places: no data/raw/places_* or Malawi_Villages.csv found (settlements will stay unnamed)")
        return
    with open(os.path.join(OUT, "chikwawa_places.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "source", "feature_type", "population", "lat", "lon"])
        w.writerows(out_rows)
    print(f"places: {len(out_rows)} named places in/near {DISTRICT}",
          dict(Counter(r[1] for r in out_rows)))


# --------------------------------------------------------------------- main ---
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--places-only", action="store_true",
                    help="only (re)build chikwawa_places.csv; skips the big GRID3 file")
    ap.add_argument("--gpkg", default=os.path.join(RAW, "GRID3_MWI_settlement_extents_v3_0.gpkg"))
    args = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)

    # 1. Boundaries --------------------------------------------------------
    d2 = read_dbf(os.path.join(RAW, "mwi_admin2.dbf"))
    d3 = read_dbf(os.path.join(RAW, "mwi_admin3.dbf"))
    di = next(i for i, r in enumerate(d2) if r["adm2_name"] == DISTRICT)
    dist_rings = rings_of(*read_shp_record(os.path.join(RAW, "mwi_admin2"), di))
    dist_pts = np.vstack(dist_rings)
    minx, miny = dist_pts.min(axis=0)
    maxx, maxy = dist_pts.max(axis=0)
    print(f"{DISTRICT} district box: x {minx:.3f}..{maxx:.3f}  y {miny:.3f}..{maxy:.3f}")

    rows = [("MW209", DISTRICT, "district", multipolygon_wkb(dist_rings).hex())]
    for i, r in enumerate(d3):
        if r["adm2_name"] == DISTRICT:
            ta_rings = rings_of(*read_shp_record(os.path.join(RAW, "mwi_admin3"), i))
            rows.append((r["adm3_pcode"], r["adm3_name"], "ta", multipolygon_wkb(ta_rings).hex()))
    with open(os.path.join(OUT, "chikwawa_boundaries.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["pcode", "name", "level", "wkb_hex"])
        w.writerows(rows)
    print(f"boundaries: 1 district + {len(rows) - 1} TAs")

    if args.places_only:
        write_places(minx, maxx, miny, maxy)
        return

    # 2. Settlements (GRID3) ----------------------------------------------
    if not os.path.exists(args.gpkg):
        raise SystemExit(f"GRID3 geopackage not found: {args.gpkg}\nPass --gpkg PATH")
    con = sqlite3.connect(args.gpkg)
    tbl = "GRID3_MWI_Settlement_Extents_v3_0"
    rtree = f"rtree_{tbl}_Shape"
    cand = con.execute(
        f'''SELECT t.OBJECTID, t.type, t.building_count, t.mgrs_code, t.Shape,
                   r.minx, r.maxx, r.miny, r.maxy
            FROM "{tbl}" t JOIN "{rtree}" r ON r.id = t.OBJECTID
            WHERE r.maxx >= ? AND r.minx <= ? AND r.maxy >= ? AND r.miny <= ?''',
        (minx, maxx, miny, maxy)).fetchall()
    print(f"settlement candidates in district box: {len(cand)}")
    cx = np.array([(c[5] + c[6]) / 2 for c in cand])
    cy = np.array([(c[7] + c[8]) / 2 for c in cand])
    keep = points_in_rings(cx, cy, dist_rings)
    settlements = [c for c, k in zip(cand, keep) if k]
    print(f"settlements inside {DISTRICT} (by polygon centre): {len(settlements)}")
    with open(os.path.join(OUT, "chikwawa_settlements.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["grid3_id", "type", "building_count", "mgrs_code", "wkb_hex"])
        for c in settlements:
            w.writerow([c[0], c[1], c[2], c[3], gpkg_wkb(c[4]).hex()])
    print("  by type:", dict(Counter(c[1] for c in settlements)))
    print("  total buildings:", sum(c[2] or 0 for c in settlements))

    # 3. Water points (WPDx) ----------------------------------------------
    # Accepts several exports; column names may or may not start with "#".
    def field(r, name):
        v = r.get(name)
        return v if v is not None else r.get("#" + name)

    files = sorted(glob.glob(os.path.join(RAW, "wpdx_*.csv")))
    if not files:
        raise SystemExit("No data/raw/wpdx_*.csv files found")
    kept, seen, total_rows, dupes = [], set(), 0, 0
    skipped_status = Counter()
    for path in files:
        with open(path, newline="", encoding="utf-8") as f:
            rows_in = list(csv.DictReader(f))
        total_rows += len(rows_in)
        print(f"  {os.path.basename(path)}: {len(rows_in)} rows")
        for r in rows_in:
            try:
                lat, lon = float(field(r, "lat_deg")), float(field(r, "lon_deg"))
            except (TypeError, ValueError):
                continue
            if not (minx - NEAR_MARGIN_DEG <= lon <= maxx + NEAR_MARGIN_DEG
                    and miny - NEAR_MARGIN_DEG <= lat <= maxy + NEAR_MARGIN_DEG):
                continue
            status = STATUS_MAP.get(r.get("status_clean"))
            if status is None:
                skipped_status[r.get("status_clean")] += 1
                continue
            source = field(r, "source") or r.get("dataset_title") or ""
            key = (round(lat, 5), round(lon, 5), source)
            if key in seen:
                dupes += 1
                continue
            seen.add(key)
            kept.append((r, lat, lon, status, source))
    lons = np.array([k[2] for k in kept])
    lats = np.array([k[1] for k in kept])
    inside = points_in_rings(lons, lats, dist_rings) if kept else np.array([], dtype=bool)
    with open(os.path.join(OUT, "chikwawa_water_points.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "source", "status", "status_detail", "lat", "lon", "in_district"])
        for (r, lat, lon, status, source), ins in zip(kept, inside):
            name = r.get("water_tech_clean") or r.get("water_source_clean") or "Water point"
            w.writerow([name, "WPDx: " + source, status, r["status_clean"], lat, lon, int(ins)])
    print(f"WPDx rows read: {total_rows} (duplicates dropped: {dupes})")
    print(f"WPDx points in/near {DISTRICT}: {len(kept)}  (inside the district: {int(inside.sum())})")
    print("  status:", dict(Counter(k[3] for k in kept)))
    if skipped_status:
        print("  skipped (no usable status):", dict(skipped_status))


    write_places(minx, maxx, miny, maxy)


if __name__ == "__main__":
    main()
