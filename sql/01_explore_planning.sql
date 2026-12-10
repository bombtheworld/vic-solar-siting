-- Initial exploration and quality verification for Greater Bendigo planning zones
-- Storage CRS: EPSG:7844 (GDA2020 geographic)
-- Metric calculation CRS: EPSG:7855 (GDA2020 / MGA Zone 55)

-- 1. Quick sample
SELECT id, scheme_code, lga, zone_code, zone_description, gaz_begin_date
FROM raw.planning_zones
LIMIT 10;

-- 2. Verify row count and SRID consistency
SELECT
    COUNT(*) AS total_rows,
    COUNT(DISTINCT ST_SRID(geom)) AS distinct_srids,
    MIN(ST_SRID(geom)) AS srid
FROM raw.planning_zones;

-- 3. Area breakdown by planning zone (km2, sorted largest first)
SELECT
    zone_code,
    MIN(zone_description) AS zone_description,
    COUNT(*) AS polygon_count,
    ROUND((SUM(ST_Area(ST_Transform(geom, 7855))) / 1e6)::numeric, 2) AS area_km2
FROM raw.planning_zones
GROUP BY zone_code
ORDER BY area_km2 DESC;

-- 4. Geometry validity and null attribute checks
SELECT
    COUNT(*) FILTER (WHERE geom IS NULL) AS null_geom_count,
    COUNT(*) FILTER (WHERE NOT ST_IsValid(geom)) AS invalid_geom_count,
    COUNT(*) FILTER (WHERE zone_code IS NULL OR TRIM(zone_code) = '') AS null_zone_code_count
FROM raw.planning_zones;

-- 5. Data currency check (most recent gazettal / update dates)
SELECT
    MIN(gaz_begin_date) AS earliest_gaz_date,
    MAX(gaz_begin_date) AS latest_gaz_date,
    MAX(ufi_created) AS latest_ufi_created
FROM raw.planning_zones;
