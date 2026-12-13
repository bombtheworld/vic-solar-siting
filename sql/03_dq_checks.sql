-- Phase 1 Automated Data Quality & Governance Checks for vic-solar-siting.
-- Target platform: PostgreSQL 16 + PostGIS 3.4
-- CRS invariant:
--   - Storage CRS: EPSG:7844 (GDA2020 geographic)
--   - Metric CRS:  EPSG:7855 (GDA2020 / MGA Zone 55)
--
-- Idempotency:
--   Each execution generates a fresh run_id, inserts a run header in qa.dq_runs,
--   records all check rows in qa.dq_check_results, and updates the run summary
--   within a single transaction.

BEGIN;

CREATE TEMP TABLE _dq_run_ctx (
    run_id TEXT NOT NULL
) ON COMMIT DROP;

INSERT INTO _dq_run_ctx (run_id)
VALUES (
    'dq_' || TO_CHAR(CLOCK_TIMESTAMP() AT TIME ZONE 'UTC', 'YYYYMMDD"T"HH24MISS"Z"')
    || '_' || SUBSTRING(MD5(RANDOM()::TEXT || CLOCK_TIMESTAMP()::TEXT) FROM 1 FOR 6)
);

INSERT INTO qa.dq_runs (
    run_id,
    target_env,
    overall_status,
    critical_failures,
    warnings
)
SELECT
    run_id,
    'postgis',
    'PENDING',
    0,
    0
FROM _dq_run_ctx;

-- ============================================================================
-- 1. raw.planning_zones
-- ============================================================================

-- 1a. srid_consistency (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND ST_SRID(geom) = 7844) AS ok_srid_rows
    FROM raw.planning_zones
)
SELECT
    ctx.run_id,
    'raw.planning_zones',
    'srid_consistency',
    'CRITICAL',
    CASE
        WHEN s.total_rows > 0 AND s.ok_srid_rows = s.total_rows THEN 'PASS'
        ELSE 'FAIL'
    END,
    CASE
        WHEN s.total_rows = 0 THEN '0/0 (0.00%)'
        ELSE s.ok_srid_rows::TEXT || '/' || s.total_rows::TEXT || ' ('
             || ROUND(100.0 * s.ok_srid_rows / NULLIF(s.total_rows, 0), 2)::TEXT || '%)'
    END,
    '100% rows ST_SRID = 7844 (non-empty)',
    CASE
        WHEN s.total_rows = 0 THEN 'Dataset is empty (0 rows).'
        ELSE 'Rows with non-7844 or NULL SRID: ' || (s.total_rows - s.ok_srid_rows)::TEXT
    END
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 1b. null_or_empty_geom (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE geom IS NULL OR ST_IsEmpty(geom)) AS null_or_empty_rows
    FROM raw.planning_zones
)
SELECT
    ctx.run_id,
    'raw.planning_zones',
    'null_or_empty_geom',
    'CRITICAL',
    CASE WHEN s.null_or_empty_rows = 0 THEN 'PASS' ELSE 'FAIL' END,
    s.null_or_empty_rows::TEXT,
    '0 rows',
    'Checked ' || s.total_rows::TEXT || ' rows for NULL or empty geometries.'
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 1c. geometry_validity (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom) AND NOT ST_IsValid(geom)) AS invalid_count,
        STRING_AGG(pfi::TEXT, ', ' ORDER BY pfi)
            FILTER (WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom) AND NOT ST_IsValid(geom)) AS invalid_pfis
    FROM raw.planning_zones
)
SELECT
    ctx.run_id,
    'raw.planning_zones',
    'geometry_validity',
    'CRITICAL',
    CASE WHEN s.invalid_count = 0 THEN 'PASS' ELSE 'FAIL' END,
    s.invalid_count::TEXT,
    '0 invalid geometries',
    CASE
        WHEN s.invalid_count = 0 THEN 'All non-empty geometries are OGC-valid.'
        ELSE 'Invalid PFIs: ' || COALESCE(s.invalid_pfis, 'unknown')
    END
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 1d. required_attribute_completeness (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (
            WHERE pfi IS NULL
               OR ufi IS NULL
               OR scheme_code IS NULL OR BTRIM(scheme_code) = ''
               OR lga IS NULL OR BTRIM(lga) = ''
               OR zone_code IS NULL OR BTRIM(zone_code) = ''
               OR zone_description IS NULL OR BTRIM(zone_description) = ''
               OR zone_status IS NULL OR BTRIM(zone_status) = ''
               OR pfi_created IS NULL
               OR ufi_created IS NULL
        ) AS incomplete_rows,
        COUNT(*) FILTER (WHERE pfi IS NULL) AS null_pfi,
        COUNT(*) FILTER (WHERE ufi IS NULL) AS null_ufi,
        COUNT(*) FILTER (WHERE scheme_code IS NULL OR BTRIM(scheme_code) = '') AS null_scheme_code,
        COUNT(*) FILTER (WHERE lga IS NULL OR BTRIM(lga) = '') AS null_lga,
        COUNT(*) FILTER (WHERE zone_code IS NULL OR BTRIM(zone_code) = '') AS null_zone_code,
        COUNT(*) FILTER (WHERE zone_description IS NULL OR BTRIM(zone_description) = '') AS null_zone_description,
        COUNT(*) FILTER (WHERE zone_status IS NULL OR BTRIM(zone_status) = '') AS null_zone_status,
        COUNT(*) FILTER (WHERE pfi_created IS NULL) AS null_pfi_created,
        COUNT(*) FILTER (WHERE ufi_created IS NULL) AS null_ufi_created
    FROM raw.planning_zones
)
SELECT
    ctx.run_id,
    'raw.planning_zones',
    'required_attribute_completeness',
    'CRITICAL',
    CASE WHEN s.total_rows > 0 AND s.incomplete_rows = 0 THEN 'PASS' ELSE 'FAIL' END,
    CASE
        WHEN s.total_rows = 0 THEN '0/0 rows (empty)'
        ELSE ROUND(100.0 * s.incomplete_rows / NULLIF(s.total_rows, 0), 2)::TEXT
             || '% incomplete (' || s.incomplete_rows::TEXT || '/' || s.total_rows::TEXT || ')'
    END,
    '0% null/blank across 9 required attributes',
    'Null/blank counts: pfi=' || s.null_pfi
    || ', ufi=' || s.null_ufi
    || ', scheme_code=' || s.null_scheme_code
    || ', lga=' || s.null_lga
    || ', zone_code=' || s.null_zone_code
    || ', zone_description=' || s.null_zone_description
    || ', zone_status=' || s.null_zone_status
    || ', pfi_created=' || s.null_pfi_created
    || ', ufi_created=' || s.null_ufi_created
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 1e. gaz_begin_date_completeness (WARN)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE gaz_begin_date IS NULL) AS null_rows
    FROM raw.planning_zones
)
SELECT
    ctx.run_id,
    'raw.planning_zones',
    'gaz_begin_date_completeness',
    'WARN',
    CASE
        WHEN s.total_rows = 0 THEN 'PASS'
        WHEN (100.0 * s.null_rows / NULLIF(s.total_rows, 0)) <= 60.0 THEN 'PASS'
        ELSE 'WARN'
    END,
    CASE
        WHEN s.total_rows = 0 THEN '0.00% (0/0)'
        ELSE ROUND(100.0 * s.null_rows / NULLIF(s.total_rows, 0), 2)::TEXT
             || '% (' || s.null_rows::TEXT || '/' || s.total_rows::TEXT || ')'
    END,
    'Null rate <= 60.00%',
    'NULL gaz_begin_date count: ' || s.null_rows::TEXT || ' of ' || s.total_rows::TEXT
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 1f. unique_pfi_integrity (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(DISTINCT pfi) AS distinct_pfis,
        COUNT(*) FILTER (WHERE pfi IS NULL) AS null_pfis
    FROM raw.planning_zones
),
dups AS (
    SELECT STRING_AGG(pfi::TEXT, ', ' ORDER BY pfi) AS dup_list
    FROM (
        SELECT pfi
        FROM raw.planning_zones
        WHERE pfi IS NOT NULL
        GROUP BY pfi
        HAVING COUNT(*) > 1
        ORDER BY pfi
        LIMIT 20
    ) AS d
)
SELECT
    ctx.run_id,
    'raw.planning_zones',
    'unique_pfi_integrity',
    'CRITICAL',
    CASE
        WHEN s.total_rows = s.distinct_pfis AND s.null_pfis = 0 THEN 'PASS'
        ELSE 'FAIL'
    END,
    s.distinct_pfis::TEXT || '/' || s.total_rows::TEXT || ' distinct PFIs',
    'COUNT(*) = COUNT(DISTINCT pfi) and 0 NULL PFIs',
    CASE
        WHEN s.total_rows = s.distinct_pfis AND s.null_pfis = 0
            THEN 'All PFIs are unique and non-null.'
        ELSE 'NULL PFIs=' || s.null_pfis::TEXT || '; duplicate PFIs: ' || COALESCE(dups.dup_list, 'none')
    END
FROM stats AS s
CROSS JOIN dups
CROSS JOIN _dq_run_ctx AS ctx;

-- 1g. freshness_provenance (INFO)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        MIN(gaz_begin_date) AS min_gaz,
        MAX(gaz_begin_date) AS max_gaz,
        MAX(pfi_created) AS max_pfi_created,
        MAX(ufi_created) AS max_ufi_created
    FROM raw.planning_zones
)
SELECT
    ctx.run_id,
    'raw.planning_zones',
    'freshness_provenance',
    'INFO',
    'INFO',
    'gaz_begin=[' || COALESCE(TO_CHAR(s.min_gaz AT TIME ZONE 'UTC', 'YYYY-MM-DD'), 'N/A')
    || ', ' || COALESCE(TO_CHAR(s.max_gaz AT TIME ZONE 'UTC', 'YYYY-MM-DD'), 'N/A')
    || '], max_ufi_created='
    || COALESCE(TO_CHAR(s.max_ufi_created AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'), 'N/A'),
    'Informational',
    'Total rows: ' || s.total_rows::TEXT
    || '; max_pfi_created='
    || COALESCE(TO_CHAR(s.max_pfi_created AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'), 'N/A')
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 1h. planar_partition_no_overlap (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH clean_zones AS (
    SELECT
        id,
        pfi,
        geom AS geom_7844,
        ST_Transform(
            ST_CollectionExtract(
                CASE WHEN ST_IsValid(geom) THEN geom ELSE ST_MakeValid(geom) END,
                3
            ),
            7855
        ) AS geom_7855_raw
    FROM raw.planning_zones
    WHERE geom IS NOT NULL
      AND NOT ST_IsEmpty(geom)
),
valid_7855 AS (
    SELECT
        id,
        pfi,
        geom_7844,
        CASE
            WHEN ST_IsValid(geom_7855_raw) THEN geom_7855_raw
            ELSE ST_CollectionExtract(ST_MakeValid(geom_7855_raw), 3)
        END AS geom_7855
    FROM clean_zones
    WHERE geom_7855_raw IS NOT NULL
      AND NOT ST_IsEmpty(geom_7855_raw)
),
zone_overlaps AS (
    SELECT
        a.pfi AS pfi_a,
        b.pfi AS pfi_b,
        ST_Area(ST_Intersection(a.geom_7855, b.geom_7855)) AS overlap_m2
    FROM valid_7855 AS a
    JOIN valid_7855 AS b
      ON a.id < b.id
     AND a.geom_7844 && b.geom_7844
     AND ST_Intersects(a.geom_7855, b.geom_7855)
    WHERE ST_Area(ST_Intersection(a.geom_7855, b.geom_7855)) > 1.0
),
stats AS (
    SELECT
        COUNT(*) AS overlap_pairs,
        COALESCE(SUM(overlap_m2), 0.0) AS total_overlap_m2
    FROM zone_overlaps
),
sample_pairs AS (
    SELECT STRING_AGG(pair_txt, ', ') AS sample_text
    FROM (
        SELECT pfi_a::TEXT || '<->' || pfi_b::TEXT || ' ('
               || ROUND(overlap_m2::NUMERIC, 2)::TEXT || ' m2)' AS pair_txt
        FROM zone_overlaps
        ORDER BY overlap_m2 DESC
        LIMIT 10
    ) AS top_pairs
)
SELECT
    ctx.run_id,
    'raw.planning_zones',
    'planar_partition_no_overlap',
    'CRITICAL',
    CASE WHEN s.overlap_pairs = 0 THEN 'PASS' ELSE 'FAIL' END,
    s.overlap_pairs::TEXT || ' pairs ('
    || ROUND(s.total_overlap_m2::NUMERIC, 2)::TEXT || ' m2)',
    '0 pairwise overlaps > 1.0 m2 in EPSG:7855',
    CASE
        WHEN s.overlap_pairs = 0 THEN 'Clean planar partition: 0 pairwise interior overlaps > 1.0 m2.'
        ELSE 'Sample overlapping PFI pairs: ' || COALESCE(sp.sample_text, '')
    END
FROM stats AS s
CROSS JOIN sample_pairs AS sp
CROSS JOIN _dq_run_ctx AS ctx;

-- ============================================================================
-- 2. raw.planning_overlays
-- ============================================================================

-- 2a. srid_consistency (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND ST_SRID(geom) = 7844) AS ok_srid_rows
    FROM raw.planning_overlays
)
SELECT
    ctx.run_id,
    'raw.planning_overlays',
    'srid_consistency',
    'CRITICAL',
    CASE
        WHEN s.total_rows = 0 THEN 'PASS'
        WHEN s.ok_srid_rows = s.total_rows THEN 'PASS'
        ELSE 'FAIL'
    END,
    CASE
        WHEN s.total_rows = 0 THEN '0/0 (empty)'
        ELSE s.ok_srid_rows::TEXT || '/' || s.total_rows::TEXT || ' ('
             || ROUND(100.0 * s.ok_srid_rows / NULLIF(s.total_rows, 0), 2)::TEXT || '%)'
    END,
    '100% rows ST_SRID = 7844',
    'Rows with non-7844 or NULL SRID: ' || (s.total_rows - s.ok_srid_rows)::TEXT
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 2b. null_or_empty_geom (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE geom IS NULL OR ST_IsEmpty(geom)) AS null_or_empty_rows
    FROM raw.planning_overlays
)
SELECT
    ctx.run_id,
    'raw.planning_overlays',
    'null_or_empty_geom',
    'CRITICAL',
    CASE WHEN s.null_or_empty_rows = 0 THEN 'PASS' ELSE 'FAIL' END,
    s.null_or_empty_rows::TEXT,
    '0 rows',
    'Checked ' || s.total_rows::TEXT || ' rows for NULL or empty geometries.'
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 2c. geometry_validity (WARN)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom) AND NOT ST_IsValid(geom)) AS invalid_count,
        STRING_AGG(pfi::TEXT || ' (' || COALESCE(zone_code, '') || ')', ', ' ORDER BY pfi)
            FILTER (WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom) AND NOT ST_IsValid(geom)) AS invalid_pfis
    FROM raw.planning_overlays
)
SELECT
    ctx.run_id,
    'raw.planning_overlays',
    'geometry_validity',
    'WARN',
    CASE WHEN s.invalid_count = 0 THEN 'PASS' ELSE 'WARN' END,
    s.invalid_count::TEXT,
    '0 invalid geometries (WARN; repaired in processed)',
    CASE
        WHEN s.invalid_count = 0 THEN 'All non-empty geometries are OGC-valid.'
        ELSE 'Invalid raw overlay PFIs (repaired downstream): ' || COALESCE(s.invalid_pfis, 'unknown')
    END
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 2d. required_attribute_completeness (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (
            WHERE pfi IS NULL
               OR ufi IS NULL
               OR scheme_code IS NULL OR BTRIM(scheme_code) = ''
               OR lga IS NULL OR BTRIM(lga) = ''
               OR zone_code IS NULL OR BTRIM(zone_code) = ''
               OR zone_description IS NULL OR BTRIM(zone_description) = ''
               OR zone_status IS NULL OR BTRIM(zone_status) = ''
               OR pfi_created IS NULL
               OR ufi_created IS NULL
        ) AS incomplete_rows,
        COUNT(*) FILTER (WHERE pfi IS NULL) AS null_pfi,
        COUNT(*) FILTER (WHERE ufi IS NULL) AS null_ufi,
        COUNT(*) FILTER (WHERE scheme_code IS NULL OR BTRIM(scheme_code) = '') AS null_scheme_code,
        COUNT(*) FILTER (WHERE lga IS NULL OR BTRIM(lga) = '') AS null_lga,
        COUNT(*) FILTER (WHERE zone_code IS NULL OR BTRIM(zone_code) = '') AS null_zone_code,
        COUNT(*) FILTER (WHERE zone_description IS NULL OR BTRIM(zone_description) = '') AS null_zone_description,
        COUNT(*) FILTER (WHERE zone_status IS NULL OR BTRIM(zone_status) = '') AS null_zone_status,
        COUNT(*) FILTER (WHERE pfi_created IS NULL) AS null_pfi_created,
        COUNT(*) FILTER (WHERE ufi_created IS NULL) AS null_ufi_created
    FROM raw.planning_overlays
)
SELECT
    ctx.run_id,
    'raw.planning_overlays',
    'required_attribute_completeness',
    'CRITICAL',
    CASE WHEN s.incomplete_rows = 0 THEN 'PASS' ELSE 'FAIL' END,
    CASE
        WHEN s.total_rows = 0 THEN '0.00% incomplete (0/0)'
        ELSE ROUND(100.0 * s.incomplete_rows / NULLIF(s.total_rows, 0), 2)::TEXT
             || '% incomplete (' || s.incomplete_rows::TEXT || '/' || s.total_rows::TEXT || ')'
    END,
    '0% null/blank across 9 required attributes',
    'Null/blank counts: pfi=' || s.null_pfi
    || ', ufi=' || s.null_ufi
    || ', scheme_code=' || s.null_scheme_code
    || ', lga=' || s.null_lga
    || ', zone_code=' || s.null_zone_code
    || ', zone_description=' || s.null_zone_description
    || ', zone_status=' || s.null_zone_status
    || ', pfi_created=' || s.null_pfi_created
    || ', ufi_created=' || s.null_ufi_created
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 2e. gaz_begin_date_completeness (WARN)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE gaz_begin_date IS NULL) AS null_rows
    FROM raw.planning_overlays
)
SELECT
    ctx.run_id,
    'raw.planning_overlays',
    'gaz_begin_date_completeness',
    'WARN',
    CASE
        WHEN s.total_rows = 0 THEN 'PASS'
        WHEN (100.0 * s.null_rows / NULLIF(s.total_rows, 0)) <= 60.0 THEN 'PASS'
        ELSE 'WARN'
    END,
    CASE
        WHEN s.total_rows = 0 THEN '0.00% (0/0)'
        ELSE ROUND(100.0 * s.null_rows / NULLIF(s.total_rows, 0), 2)::TEXT
             || '% (' || s.null_rows::TEXT || '/' || s.total_rows::TEXT || ')'
    END,
    'Null rate <= 60.00%',
    'NULL gaz_begin_date count: ' || s.null_rows::TEXT || ' of ' || s.total_rows::TEXT
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 2f. unique_pfi_integrity (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(DISTINCT pfi) AS distinct_pfis,
        COUNT(*) FILTER (WHERE pfi IS NULL) AS null_pfis
    FROM raw.planning_overlays
),
dups AS (
    SELECT STRING_AGG(pfi::TEXT, ', ' ORDER BY pfi) AS dup_list
    FROM (
        SELECT pfi
        FROM raw.planning_overlays
        WHERE pfi IS NOT NULL
        GROUP BY pfi
        HAVING COUNT(*) > 1
        ORDER BY pfi
        LIMIT 20
    ) AS d
)
SELECT
    ctx.run_id,
    'raw.planning_overlays',
    'unique_pfi_integrity',
    'CRITICAL',
    CASE
        WHEN s.total_rows = s.distinct_pfis AND s.null_pfis = 0 THEN 'PASS'
        ELSE 'FAIL'
    END,
    s.distinct_pfis::TEXT || '/' || s.total_rows::TEXT || ' distinct PFIs',
    'COUNT(*) = COUNT(DISTINCT pfi) and 0 NULL PFIs',
    CASE
        WHEN s.total_rows = s.distinct_pfis AND s.null_pfis = 0
            THEN 'All PFIs are unique and non-null.'
        ELSE 'NULL PFIs=' || s.null_pfis::TEXT || '; duplicate PFIs: ' || COALESCE(dups.dup_list, 'none')
    END
FROM stats AS s
CROSS JOIN dups
CROSS JOIN _dq_run_ctx AS ctx;

-- 2g. freshness_provenance (INFO)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        MIN(gaz_begin_date) AS min_gaz,
        MAX(gaz_begin_date) AS max_gaz,
        MAX(pfi_created) AS max_pfi_created,
        MAX(ufi_created) AS max_ufi_created
    FROM raw.planning_overlays
)
SELECT
    ctx.run_id,
    'raw.planning_overlays',
    'freshness_provenance',
    'INFO',
    'INFO',
    'gaz_begin=[' || COALESCE(TO_CHAR(s.min_gaz AT TIME ZONE 'UTC', 'YYYY-MM-DD'), 'N/A')
    || ', ' || COALESCE(TO_CHAR(s.max_gaz AT TIME ZONE 'UTC', 'YYYY-MM-DD'), 'N/A')
    || '], max_ufi_created='
    || COALESCE(TO_CHAR(s.max_ufi_created AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'), 'N/A'),
    'Informational',
    'Total rows: ' || s.total_rows::TEXT
    || '; max_pfi_created='
    || COALESCE(TO_CHAR(s.max_pfi_created AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'), 'N/A')
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 2h. multilayer_overlap_profile (INFO)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH clean_overlays AS (
    SELECT
        id,
        pfi,
        geom AS geom_7844,
        ST_Transform(
            ST_CollectionExtract(
                CASE WHEN ST_IsValid(geom) THEN geom ELSE ST_MakeValid(geom) END,
                3
            ),
            7855
        ) AS geom_7855_raw
    FROM raw.planning_overlays
    WHERE geom IS NOT NULL
      AND NOT ST_IsEmpty(geom)
),
valid_7855 AS (
    SELECT
        id,
        pfi,
        geom_7844,
        CASE
            WHEN ST_IsValid(geom_7855_raw) THEN geom_7855_raw
            ELSE ST_CollectionExtract(ST_MakeValid(geom_7855_raw), 3)
        END AS geom_7855
    FROM clean_overlays
    WHERE geom_7855_raw IS NOT NULL
      AND NOT ST_IsEmpty(geom_7855_raw)
),
overlay_overlaps AS (
    SELECT
        ST_Area(ST_Intersection(a.geom_7855, b.geom_7855)) AS overlap_m2
    FROM valid_7855 AS a
    JOIN valid_7855 AS b
      ON a.id < b.id
     AND a.geom_7844 && b.geom_7844
     AND ST_Intersects(a.geom_7855, b.geom_7855)
    WHERE ST_Area(ST_Intersection(a.geom_7855, b.geom_7855)) > 1.0
),
stats AS (
    SELECT
        COUNT(*) AS overlap_pairs,
        COALESCE(SUM(overlap_m2), 0.0) AS total_overlap_m2
    FROM overlay_overlaps
)
SELECT
    ctx.run_id,
    'raw.planning_overlays',
    'multilayer_overlap_profile',
    'INFO',
    'INFO',
    s.overlap_pairs::TEXT || ' pairs ('
    || ROUND((s.total_overlap_m2 / 10000.0)::NUMERIC, 2)::TEXT || ' ha)',
    'Informational (multi-layer overlay overlap expected)',
    'Legitimate pairwise overlay intersections > 1.0 m2 in EPSG:7855 (repaired raw geometries prior to intersection).'
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- ============================================================================
-- 3. processed.planning_zones_clean
-- ============================================================================

INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE geom IS NULL OR ST_IsEmpty(geom)) AS null_or_empty_count,
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom) AND NOT ST_IsValid(geom)) AS invalid_count,
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND ST_SRID(geom) <> 7844) AS bad_srid_count
    FROM processed.planning_zones_clean
)
SELECT
    ctx.run_id,
    'processed.planning_zones_clean',
    'processed_validity_and_srid',
    'CRITICAL',
    CASE
        WHEN s.total_rows > 0
         AND s.null_or_empty_count = 0
         AND s.invalid_count = 0
         AND s.bad_srid_count = 0
            THEN 'PASS'
        ELSE 'FAIL'
    END,
    s.total_rows::TEXT || ' rows (invalid=' || s.invalid_count::TEXT
    || ', null_empty=' || s.null_or_empty_count::TEXT
    || ', bad_srid=' || s.bad_srid_count::TEXT || ')',
    '0 invalid/null/empty geoms; 100% EPSG:7844; non-empty',
    'Checked processed.planning_zones_clean geometry validity and EPSG:7844 SRID.'
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- ============================================================================
-- 4. processed.planning_overlays_clean
-- ============================================================================

INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE geom IS NULL OR ST_IsEmpty(geom)) AS null_or_empty_count,
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom) AND NOT ST_IsValid(geom)) AS invalid_count,
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND ST_SRID(geom) <> 7844) AS bad_srid_count
    FROM processed.planning_overlays_clean
)
SELECT
    ctx.run_id,
    'processed.planning_overlays_clean',
    'processed_validity_and_srid',
    'CRITICAL',
    CASE
        WHEN s.null_or_empty_count = 0
         AND s.invalid_count = 0
         AND s.bad_srid_count = 0
            THEN 'PASS'
        ELSE 'FAIL'
    END,
    s.total_rows::TEXT || ' rows (invalid=' || s.invalid_count::TEXT
    || ', null_empty=' || s.null_or_empty_count::TEXT
    || ', bad_srid=' || s.bad_srid_count::TEXT || ')',
    '0 invalid/null/empty geoms; 100% EPSG:7844',
    'Checked processed.planning_overlays_clean geometry validity and EPSG:7844 SRID.'
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- ============================================================================
-- 5. processed.candidate_solar_sites
-- ============================================================================

-- 5a. processed_validity_and_srid (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (WHERE geom IS NULL OR ST_IsEmpty(geom)) AS null_or_empty_count,
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom) AND NOT ST_IsValid(geom)) AS invalid_count,
        COUNT(*) FILTER (WHERE geom IS NOT NULL AND ST_SRID(geom) <> 7844) AS bad_srid_count
    FROM processed.candidate_solar_sites
)
SELECT
    ctx.run_id,
    'processed.candidate_solar_sites',
    'processed_validity_and_srid',
    'CRITICAL',
    CASE
        WHEN s.total_rows > 0
         AND s.null_or_empty_count = 0
         AND s.invalid_count = 0
         AND s.bad_srid_count = 0
            THEN 'PASS'
        ELSE 'FAIL'
    END,
    s.total_rows::TEXT || ' rows (invalid=' || s.invalid_count::TEXT
    || ', null_empty=' || s.null_or_empty_count::TEXT
    || ', bad_srid=' || s.bad_srid_count::TEXT || ')',
    '0 invalid/null/empty geoms; 100% EPSG:7844; non-empty',
    'Checked processed.candidate_solar_sites geometry validity and EPSG:7844 SRID.'
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 5b. min_area_threshold (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH stats AS (
    SELECT
        COUNT(*) AS total_rows,
        MIN(area_ha) AS min_attr_ha,
        MIN(
            CASE
                WHEN geom IS NOT NULL AND NOT ST_IsEmpty(geom)
                    THEN ST_Area(ST_Transform(geom, 7855)) / 10000.0
                ELSE NULL
            END
        ) AS min_geom_ha,
        COUNT(*) FILTER (
            WHERE area_ha < 50.0
               OR geom IS NULL
               OR ST_IsEmpty(geom)
               OR (ST_Area(ST_Transform(geom, 7855)) / 10000.0) < 50.0
        ) AS below_threshold_count
    FROM processed.candidate_solar_sites
)
SELECT
    ctx.run_id,
    'processed.candidate_solar_sites',
    'min_area_threshold',
    'CRITICAL',
    CASE
        WHEN s.total_rows > 0
         AND s.min_attr_ha >= 50.0
         AND s.min_geom_ha >= 50.0
         AND s.below_threshold_count = 0
            THEN 'PASS'
        ELSE 'FAIL'
    END,
    CASE
        WHEN s.total_rows = 0 THEN '0 sites (min N/A)'
        ELSE ROUND(LEAST(s.min_attr_ha, s.min_geom_ha)::NUMERIC, 4)::TEXT || ' ha'
    END,
    'MIN(area_ha) >= 50.0 (EPSG:7855)',
    CASE
        WHEN s.total_rows = 0 THEN 'candidate_solar_sites is empty (0 rows).'
        ELSE 'Sites=' || s.total_rows::TEXT
             || '; min_attr_ha=' || ROUND(s.min_attr_ha::NUMERIC, 4)::TEXT
             || '; min_geom_ha=' || ROUND(s.min_geom_ha::NUMERIC, 4)::TEXT
             || '; sites_below_50ha=' || s.below_threshold_count::TEXT
    END
FROM stats AS s
CROSS JOIN _dq_run_ctx AS ctx;

-- 5c. no_candidate_self_overlap (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH sites_7855 AS (
    SELECT
        site_id,
        geom AS geom_7844,
        ST_Transform(geom, 7855) AS geom_7855
    FROM processed.candidate_solar_sites
    WHERE geom IS NOT NULL
      AND NOT ST_IsEmpty(geom)
      AND ST_IsValid(geom)
),
candidate_overlaps AS (
    SELECT
        a.site_id AS site_a,
        b.site_id AS site_b,
        ST_Area(ST_Intersection(a.geom_7855, b.geom_7855)) AS overlap_m2
    FROM sites_7855 AS a
    JOIN sites_7855 AS b
      ON a.site_id < b.site_id
     AND a.geom_7844 && b.geom_7844
     AND ST_Intersects(a.geom_7855, b.geom_7855)
    WHERE ST_Area(ST_Intersection(a.geom_7855, b.geom_7855)) > 1.0
),
stats AS (
    SELECT
        COUNT(*) AS overlap_pairs,
        COALESCE(SUM(overlap_m2), 0.0) AS total_overlap_m2
    FROM candidate_overlaps
),
sample_pairs AS (
    SELECT STRING_AGG(pair_txt, ', ') AS sample_text
    FROM (
        SELECT site_a::TEXT || '<->' || site_b::TEXT || ' ('
               || ROUND(overlap_m2::NUMERIC, 2)::TEXT || ' m2)' AS pair_txt
        FROM candidate_overlaps
        ORDER BY overlap_m2 DESC
        LIMIT 10
    ) AS top_pairs
)
SELECT
    ctx.run_id,
    'processed.candidate_solar_sites',
    'no_candidate_self_overlap',
    'CRITICAL',
    CASE WHEN s.overlap_pairs = 0 THEN 'PASS' ELSE 'FAIL' END,
    s.overlap_pairs::TEXT || ' pairs ('
    || ROUND(s.total_overlap_m2::NUMERIC, 2)::TEXT || ' m2)',
    '0 pairwise overlaps > 1.0 m2 in EPSG:7855',
    CASE
        WHEN s.overlap_pairs = 0 THEN '0 candidate-to-candidate overlaps > 1.0 m2.'
        ELSE 'Overlapping site pairs: ' || COALESCE(sp.sample_text, '')
    END
FROM stats AS s
CROSS JOIN sample_pairs AS sp
CROSS JOIN _dq_run_ctx AS ctx;

-- 5d. hard_exclusion_zero_intrusion (CRITICAL)
INSERT INTO qa.dq_check_results (
    run_id, dataset, check_name, severity, status, metric_value, threshold, details
)
WITH sites_7855 AS (
    SELECT
        site_id,
        geom AS geom_7844,
        ST_Transform(geom, 7855) AS geom_7855
    FROM processed.candidate_solar_sites
    WHERE geom IS NOT NULL
      AND NOT ST_IsEmpty(geom)
      AND ST_IsValid(geom)
),
hard_excl_7855 AS (
    SELECT
        id,
        pfi,
        scheme_code,
        geom AS geom_7844,
        ST_Transform(geom, 7855) AS geom_7855
    FROM processed.planning_overlays_clean
    WHERE is_hard_exclusion
      AND geom IS NOT NULL
      AND NOT ST_IsEmpty(geom)
      AND ST_IsValid(geom)
),
intrusions AS (
    SELECT
        s.site_id,
        o.pfi AS overlay_pfi,
        o.scheme_code,
        ST_Area(ST_Intersection(s.geom_7855, o.geom_7855)) AS overlap_m2
    FROM sites_7855 AS s
    JOIN hard_excl_7855 AS o
      ON s.geom_7844 && o.geom_7844
     AND ST_Intersects(s.geom_7855, o.geom_7855)
    WHERE ST_Area(ST_Intersection(s.geom_7855, o.geom_7855)) > 1.0
),
stats AS (
    SELECT
        COUNT(*) AS intrusion_pairs,
        COALESCE(SUM(overlap_m2), 0.0) AS total_overlap_m2
    FROM intrusions
),
sample_intrusions AS (
    SELECT STRING_AGG(msg, ', ') AS sample_text
    FROM (
        SELECT 'site=' || site_id::TEXT
               || '/ov_pfi=' || overlay_pfi::TEXT
               || '(' || COALESCE(scheme_code, '') || ' '
               || ROUND(overlap_m2::NUMERIC, 2)::TEXT || ' m2)' AS msg
        FROM intrusions
        ORDER BY overlap_m2 DESC
        LIMIT 10
    ) AS top_i
)
SELECT
    ctx.run_id,
    'processed.candidate_solar_sites',
    'hard_exclusion_zero_intrusion',
    'CRITICAL',
    CASE WHEN s.intrusion_pairs = 0 THEN 'PASS' ELSE 'FAIL' END,
    s.intrusion_pairs::TEXT || ' intrusions ('
    || ROUND(s.total_overlap_m2::NUMERIC, 2)::TEXT || ' m2)',
    '0 intersections > 1.0 m2 in EPSG:7855',
    CASE
        WHEN s.intrusion_pairs = 0 THEN '0 hard-exclusion overlay intrusions > 1.0 m2.'
        ELSE 'Sample intrusions: ' || COALESCE(si.sample_text, '')
    END
FROM stats AS s
CROSS JOIN sample_intrusions AS si
CROSS JOIN _dq_run_ctx AS ctx;

-- ============================================================================
-- 6. Finalize qa.dq_runs summary
-- ============================================================================

UPDATE qa.dq_runs AS r
SET
    critical_failures = agg.critical_failures,
    warnings = agg.warnings,
    overall_status = CASE WHEN agg.critical_failures = 0 THEN 'PASS' ELSE 'FAIL' END
FROM (
    SELECT
        run_id,
        COUNT(*) FILTER (WHERE severity = 'CRITICAL' AND status = 'FAIL')::INTEGER AS critical_failures,
        COUNT(*) FILTER (WHERE status = 'WARN')::INTEGER AS warnings
    FROM qa.dq_check_results
    WHERE run_id = (SELECT run_id FROM _dq_run_ctx)
    GROUP BY run_id
) AS agg
WHERE r.run_id = agg.run_id;

COMMIT;
