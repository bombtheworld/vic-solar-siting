-- Initialize PostGIS extension, schemas, and processed/QA tables for vic-solar-siting.
-- Target platform: PostgreSQL 16 + PostGIS 3.4
-- CRS invariant:
--   - Storage CRS: EPSG:7844 (GDA2020 geographic)
--   - Metric CRS:  EPSG:7855 (GDA2020 / MGA Zone 55)
--
-- Note: raw.* tables are intentionally NOT created here; they are created and
-- GIST-indexed directly by `ogr2ogr -overwrite` during GeoPackage ingestion.

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS processed;
CREATE SCHEMA IF NOT EXISTS qa;

CREATE TABLE IF NOT EXISTS processed.planning_zones_clean (
    id INTEGER PRIMARY KEY,
    pfi INTEGER NOT NULL,
    scheme_code TEXT,
    lga TEXT,
    zone_code TEXT NOT NULL,
    zone_description TEXT,
    gaz_begin_date TIMESTAMPTZ,
    ufi_created TIMESTAMPTZ,
    was_repaired BOOLEAN NOT NULL,
    area_ha NUMERIC(12, 4) NOT NULL,
    geom geometry(MultiPolygon, 7844) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_planning_zones_clean_geom
    ON processed.planning_zones_clean USING GIST (geom);

CREATE INDEX IF NOT EXISTS idx_planning_zones_clean_zone_code
    ON processed.planning_zones_clean (zone_code);

CREATE TABLE IF NOT EXISTS processed.planning_overlays_clean (
    id INTEGER PRIMARY KEY,
    pfi INTEGER NOT NULL,
    scheme_code TEXT,
    lga TEXT,
    zone_code TEXT NOT NULL,
    zone_description TEXT,
    gaz_begin_date TIMESTAMPTZ,
    ufi_created TIMESTAMPTZ,
    was_repaired BOOLEAN NOT NULL,
    is_hard_exclusion BOOLEAN NOT NULL,
    area_ha NUMERIC(12, 4) NOT NULL,
    geom geometry(MultiPolygon, 7844) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_planning_overlays_clean_geom
    ON processed.planning_overlays_clean USING GIST (geom);

CREATE INDEX IF NOT EXISTS idx_planning_overlays_clean_hard_excl
    ON processed.planning_overlays_clean (is_hard_exclusion);

CREATE TABLE IF NOT EXISTS processed.candidate_solar_sites (
    site_id SERIAL PRIMARY KEY,
    source_zone_pfis INTEGER[] NOT NULL,
    source_zone_codes TEXT[] NOT NULL,
    lga TEXT NOT NULL,
    area_ha NUMERIC(12, 4) NOT NULL,
    perimeter_m NUMERIC(12, 2) NOT NULL,
    compactness_pp NUMERIC(6, 4) NOT NULL,
    soft_overlay_codes TEXT[] NOT NULL DEFAULT '{}'::TEXT[],
    soft_overlay_overlap_ha NUMERIC(12, 4) NOT NULL DEFAULT 0,
    centroid_lon NUMERIC(10, 6) NOT NULL,
    centroid_lat NUMERIC(10, 6) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    geom geometry(Polygon, 7844) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_candidate_solar_sites_geom
    ON processed.candidate_solar_sites USING GIST (geom);

CREATE TABLE IF NOT EXISTS qa.dq_runs (
    run_id TEXT PRIMARY KEY,
    run_ts TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    target_env TEXT NOT NULL,
    overall_status TEXT NOT NULL,
    critical_failures INTEGER NOT NULL,
    warnings INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS qa.dq_check_results (
    check_id SERIAL PRIMARY KEY,
    run_id TEXT REFERENCES qa.dq_runs(run_id),
    dataset TEXT NOT NULL,
    check_name TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL,
    metric_value TEXT NOT NULL,
    threshold TEXT NOT NULL,
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_dq_check_results_run_id
    ON qa.dq_check_results (run_id);
