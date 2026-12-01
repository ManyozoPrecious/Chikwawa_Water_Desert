-- Adds projected (metre-based) copies of the geometries. load_data.py runs this for you.
-- Chikwawa (about 34.7E, between 34.2E and 35.1E) is in UTM zone 36S, EPSG:32736, so buffers and distances are in metres.

ALTER TABLE water_points ADD COLUMN IF NOT EXISTS geom_utm geometry(Point, 32736);
UPDATE water_points SET geom_utm = ST_Transform(geom, 32736);
CREATE INDEX IF NOT EXISTS water_points_utm_gix ON water_points USING GIST (geom_utm);
CREATE INDEX IF NOT EXISTS water_points_status_idx ON water_points (status);

ALTER TABLE settlements ADD COLUMN IF NOT EXISTS geom_utm geometry(MultiPolygon, 32736);
UPDATE settlements
SET geom_utm = ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Transform(geom, 32736)), 3));
CREATE INDEX IF NOT EXISTS settlements_utm_gix ON settlements USING GIST (geom_utm);
CREATE INDEX IF NOT EXISTS settlements_ta_idx ON settlements (ta);

ALTER TABLE places ADD COLUMN IF NOT EXISTS geom_utm geometry(Point, 32736);
UPDATE places SET geom_utm = ST_Transform(geom, 32736);
CREATE INDEX IF NOT EXISTS places_utm_gix ON places USING GIST (geom_utm);

ANALYZE places;
ANALYZE water_points;
ANALYZE settlements;
