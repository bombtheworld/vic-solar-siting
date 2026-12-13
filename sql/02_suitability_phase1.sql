-- Phase 1 Greater Bendigo solar siting suitability pipeline.
-- Target platform: PostgreSQL 16 + PostGIS 3.4
-- CRS invariant:
--   - Storage CRS: EPSG:7844 (GDA2020 geographic)
--   - Metric CRS:  EPSG:7855 (GDA2020 / MGA Zone 55)
--
-- Idempotency:
--   Truncates processed.* tables with RESTART IDENTITY inside a single transaction
--   before repopulating planning_zones_clean, planning_overlays_clean, and
--   candidate_solar_sites.

BEGIN;

TRUNCATE TABLE
    processed.planning_zones_clean,
    processed.planning_overlays_clean,
    processed.candidate_solar_sites
RESTART IDENTITY;

-- 1. Clean and validate raw planning zones (EPSG:7844 storage, EPSG:7855 area).
WITH repaired_zones AS (
    SELECT
        id,
        pfi::INTEGER AS pfi,
        scheme_code,
        lga,
        zone_code,
        zone_description,
        gaz_begin_date::TIMESTAMPTZ AS gaz_begin_date,
        ufi_created::TIMESTAMPTZ AS ufi_created,
        (NOT ST_IsValid(geom)) AS was_repaired,
        ST_SetSRID(
            ST_Multi(
                ST_CollectionExtract(
                    CASE
                        WHEN ST_IsValid(geom) THEN geom
                        ELSE ST_MakeValid(geom)
                    END,
                    3
                )
            ),
            7844
        ) AS clean_geom
    FROM raw.planning_zones
    WHERE geom IS NOT NULL
)
INSERT INTO processed.planning_zones_clean (
    id,
    pfi,
    scheme_code,
    lga,
    zone_code,
    zone_description,
    gaz_begin_date,
    ufi_created,
    was_repaired,
    area_ha,
    geom
)
SELECT
    id,
    pfi,
    scheme_code,
    lga,
    zone_code,
    zone_description,
    gaz_begin_date,
    ufi_created,
    was_repaired,
    ROUND((ST_Area(ST_Transform(clean_geom, 7855)) / 10000.0)::NUMERIC, 4) AS area_ha,
    clean_geom::geometry(MultiPolygon, 7844) AS geom
FROM repaired_zones
WHERE clean_geom IS NOT NULL
  AND NOT ST_IsEmpty(clean_geom)
  AND ST_Area(ST_Transform(clean_geom, 7855)) > 0;

-- 2. Clean, validate, and classify raw planning overlays (hard vs soft exclusions).
WITH repaired_overlays AS (
    SELECT
        id,
        pfi::INTEGER AS pfi,
        scheme_code,
        lga,
        zone_code,
        zone_description,
        gaz_begin_date::TIMESTAMPTZ AS gaz_begin_date,
        ufi_created::TIMESTAMPTZ AS ufi_created,
        (NOT ST_IsValid(geom)) AS was_repaired,
        (
            COALESCE(scheme_code, '') IN (
                'AEO', 'BAO', 'BMO', 'EAO', 'EMO', 'ESO',
                'FO', 'HO', 'LSIO', 'PAO', 'SBO', 'SMO', 'VPO'
            )
        ) AS is_hard_exclusion,
        ST_SetSRID(
            ST_Multi(
                ST_CollectionExtract(
                    CASE
                        WHEN ST_IsValid(geom) THEN geom
                        ELSE ST_MakeValid(geom)
                    END,
                    3
                )
            ),
            7844
        ) AS clean_geom
    FROM raw.planning_overlays
    WHERE geom IS NOT NULL
)
INSERT INTO processed.planning_overlays_clean (
    id,
    pfi,
    scheme_code,
    lga,
    zone_code,
    zone_description,
    gaz_begin_date,
    ufi_created,
    was_repaired,
    is_hard_exclusion,
    area_ha,
    geom
)
SELECT
    id,
    pfi,
    scheme_code,
    lga,
    zone_code,
    zone_description,
    gaz_begin_date,
    ufi_created,
    was_repaired,
    is_hard_exclusion,
    ROUND((ST_Area(ST_Transform(clean_geom, 7855)) / 10000.0)::NUMERIC, 4) AS area_ha,
    clean_geom::geometry(MultiPolygon, 7844) AS geom
FROM repaired_overlays
WHERE clean_geom IS NOT NULL
  AND NOT ST_IsEmpty(clean_geom)
  AND ST_Area(ST_Transform(clean_geom, 7855)) > 0;

-- 3. Derive contiguous >= 50 ha candidate solar sites from Farming Zones (FZ1/FZ2/FZ3).
WITH fz_zones AS (
    SELECT
        pfi,
        zone_code,
        lga,
        geom AS geom_7844,
        ST_Transform(geom, 7855) AS geom_7855
    FROM processed.planning_zones_clean
    WHERE zone_code IN ('FZ1', 'FZ2', 'FZ3')
),
fz_dissolved AS (
    SELECT ST_Union(geom_7855) AS geom_7855
    FROM fz_zones
),
hard_excl_union AS (
    SELECT ST_Union(ST_Transform(geom, 7855)) AS geom_7855
    FROM processed.planning_overlays_clean
    WHERE is_hard_exclusion
),
net_fz_7855 AS (
    SELECT
        CASE
            WHEN excl.geom_7855 IS NULL OR ST_IsEmpty(excl.geom_7855)
                THEN fz.geom_7855
            ELSE ST_Difference(fz.geom_7855, excl.geom_7855)
        END AS geom_7855
    FROM fz_dissolved AS fz
    CROSS JOIN hard_excl_union AS excl
    WHERE fz.geom_7855 IS NOT NULL
      AND NOT ST_IsEmpty(fz.geom_7855)
),
exploded_50ha AS (
    SELECT
        dumped.geom AS geom_7855
    FROM net_fz_7855
    CROSS JOIN LATERAL ST_Dump(ST_CollectionExtract(geom_7855, 3)) AS dumped
    WHERE dumped.geom IS NOT NULL
      AND NOT ST_IsEmpty(dumped.geom)
      AND (ST_Area(dumped.geom) / 10000.0) >= 50.0
),
reprojected_7844 AS (
    SELECT
        ST_SetSRID(ST_Transform(geom_7855, 7844), 7844) AS raw_7844
    FROM exploded_50ha
),
validated_sites AS (
    SELECT
        dumped.geom::geometry(Polygon, 7844) AS geom_7844,
        ST_Transform(dumped.geom, 7855) AS geom_7855
    FROM reprojected_7844
    CROSS JOIN LATERAL ST_Dump(
        ST_CollectionExtract(
            CASE
                WHEN ST_IsValid(raw_7844) THEN raw_7844
                ELSE ST_MakeValid(raw_7844)
            END,
            3
        )
    ) AS dumped
    WHERE dumped.geom IS NOT NULL
      AND NOT ST_IsEmpty(dumped.geom)
      AND ST_IsValid(dumped.geom)
      AND (ST_Area(ST_Transform(dumped.geom, 7855)) / 10000.0) >= 50.0
),
site_metrics AS (
    SELECT
        geom_7844,
        geom_7855,
        ROUND((ST_Area(geom_7855) / 10000.0)::NUMERIC, 4) AS area_ha,
        ROUND(ST_Perimeter(geom_7855)::NUMERIC, 2) AS perimeter_m,
        ROUND(
            LEAST(
                1.0,
                COALESCE(
                    (4.0 * pi() * ST_Area(geom_7855)) / NULLIF(POWER(ST_Perimeter(geom_7855), 2), 0),
                    0
                )
            )::NUMERIC,
            4
        ) AS compactness_pp,
        ROUND(ST_X(ST_Centroid(geom_7844))::NUMERIC, 6) AS centroid_lon,
        ROUND(ST_Y(ST_Centroid(geom_7844))::NUMERIC, 6) AS centroid_lat
    FROM validated_sites
),
soft_overlays AS (
    SELECT
        scheme_code,
        geom AS geom_7844,
        ST_Transform(geom, 7855) AS geom_7855
    FROM processed.planning_overlays_clean
    WHERE NOT is_hard_exclusion
)
INSERT INTO processed.candidate_solar_sites (
    source_zone_pfis,
    source_zone_codes,
    lga,
    area_ha,
    perimeter_m,
    compactness_pp,
    soft_overlay_codes,
    soft_overlay_overlap_ha,
    centroid_lon,
    centroid_lat,
    geom
)
SELECT
    COALESCE(zone_prov.source_zone_pfis, '{}'::INTEGER[]) AS source_zone_pfis,
    COALESCE(zone_prov.source_zone_codes, '{}'::TEXT[]) AS source_zone_codes,
    COALESCE(zone_prov.lga, 'UNKNOWN') AS lga,
    s.area_ha,
    s.perimeter_m,
    s.compactness_pp,
    soft_prov.soft_overlay_codes,
    soft_prov.soft_overlay_overlap_ha,
    s.centroid_lon,
    s.centroid_lat,
    s.geom_7844 AS geom
FROM site_metrics AS s
LEFT JOIN LATERAL (
    SELECT
        ARRAY_AGG(DISTINCT z.pfi ORDER BY z.pfi) AS source_zone_pfis,
        ARRAY_AGG(DISTINCT z.zone_code ORDER BY z.zone_code) AS source_zone_codes,
        COALESCE(STRING_AGG(DISTINCT z.lga, ', ' ORDER BY z.lga), 'UNKNOWN') AS lga
    FROM fz_zones AS z
    WHERE ST_Intersects(s.geom_7844, z.geom_7844)
      AND ST_Area(ST_Intersection(s.geom_7855, z.geom_7855)) > 0
) AS zone_prov ON TRUE
LEFT JOIN LATERAL (
    SELECT
        COALESCE(
            ARRAY_AGG(DISTINCT o.scheme_code ORDER BY o.scheme_code)
                FILTER (WHERE o.scheme_code IS NOT NULL),
            '{}'::TEXT[]
        ) AS soft_overlay_codes,
        CASE
            WHEN COUNT(*) = 0 THEN 0.0000::NUMERIC(12, 4)
            ELSE LEAST(
                s.area_ha,
                ROUND(
                    (ST_Area(
                        ST_Intersection(s.geom_7855, ST_Union(o.geom_7855))
                    ) / 10000.0)::NUMERIC,
                    4
                )
            )
        END AS soft_overlay_overlap_ha
    FROM soft_overlays AS o
    WHERE ST_Intersects(s.geom_7844, o.geom_7844)
      AND ST_Area(ST_Intersection(s.geom_7855, o.geom_7855)) > 0
) AS soft_prov ON TRUE
ORDER BY s.area_ha DESC, s.centroid_lon ASC, s.centroid_lat ASC;

COMMIT;
