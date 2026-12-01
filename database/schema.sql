-- Chikwawa water desert database schema.
-- load_data.py runs this for you (it drops and recreates the three tables).
-- To run it by hand:  psql -d chikwawa_water -f database/schema.sql

CREATE EXTENSION IF NOT EXISTS postgis;

-- Boreholes and other water points
CREATE TABLE IF NOT EXISTS water_points (
    id             SERIAL PRIMARY KEY,
    name           TEXT,
    source         TEXT,                  -- e.g. 'WPDx: Water For People'
    status         TEXT CHECK (status IN ('functional', 'non-functional')),
    status_detail  TEXT,                  -- original wording, e.g. 'Functional, needs repair'
    ta             TEXT,                  -- Traditional Authority (NULL if outside Chikwawa)
    geom           GEOMETRY(Point, 4326)
);

-- Settlement polygons (GRID3 settlement extents)
CREATE TABLE IF NOT EXISTS settlements (
    id               SERIAL PRIMARY KEY,
    grid3_id         INT,
    name             TEXT,                -- GRID3 has no village names: "<type> <MGRS code>"
    settlement_type  TEXT,                -- Hamlet / Small Settlement Area / Built-up Area
    ta               TEXT,                -- must match the front end TA dropdown
    building_count   INT,                 -- buildings detected inside the polygon
    geom             GEOMETRY(MultiPolygon, 4326)
);

-- Named places (GeoNames / OpenStreetMap), used to give settlements village names
CREATE TABLE IF NOT EXISTS places (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL,
    source        TEXT,                   -- 'GeoNames' or 'OSM'
    feature_type  TEXT,                   -- e.g. PPL, village, hamlet
    population    INT,
    geom          GEOMETRY(Point, 4326)
);

-- District and Traditional Authority boundaries
CREATE TABLE IF NOT EXISTS admin_boundaries (
    id     SERIAL PRIMARY KEY,
    pcode  TEXT,
    name   TEXT,
    level  TEXT,                          -- 'district' or 'ta'
    geom   GEOMETRY(MultiPolygon, 4326)
);

CREATE INDEX IF NOT EXISTS places_gix ON places USING GIST (geom);
CREATE INDEX IF NOT EXISTS water_points_gix ON water_points USING GIST (geom);
CREATE INDEX IF NOT EXISTS settlements_gix ON settlements USING GIST (geom);
CREATE INDEX IF NOT EXISTS admin_boundaries_gix ON admin_boundaries USING GIST (geom);
