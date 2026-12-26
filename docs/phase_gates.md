# Phase Gates & Engineering Governance — `vic-solar-siting`

This document defines explicit phase boundaries, measurable acceptance criteria, entry/exit gates, and out-of-scope stop conditions for `vic-solar-siting`. Work progresses strictly by verified milestone gates rather than unbounded scope expansion.

---

## 1. Cross-Phase Technical Invariants

Every phase must preserve these non-negotiable engineering standards:

1. **Dual-CRS Policy**:
   - **Storage CRS**: `EPSG:7844` (GDA2020 geographic, degrees) for all `raw.*` and `processed.*` tables and GeoPackage layers.
   - **Metric CRS**: `EPSG:7855` (GDA2020 / MGA Zone 55, meters) for all area, perimeter, distance, buffer, geometric difference, and overlap area calculations.
   - **GDAL/OSR Axis Order**: Python `osgeo.osr.SpatialReference` objects must set `osr.OAMS_TRADITIONAL_GIS_ORDER` so `(lon, lat)` matches PostGIS.
2. **Automated Data Quality Gate**:
   - Releases require `overall_status = 'PASS'` with **`critical_failures == 0`** across geometry validity, SRID consistency, null/empty checks, PFI uniqueness, and dataset-appropriate topology rules.
   - `raw` anomalies that are deterministically repaired downstream (e.g., the `2` raw Vicmap `LSIO1` self-intersections) are logged as `WARN` in `raw` and strictly gated at `0` invalid geometries in `processed.*`.
3. **Repository Hygiene**:
   - Raw/processed spatial binaries (`data/`), local notes (`PROJECT_NOTES.md`), and credentials (`.env`) must remain strictly untracked across working tree and Git history.
   - Public interfaces in existing modules (`src/fetch_vicmap.py`, `sql/01_explore_planning.sql`) remain backwards-compatible.

---

## 2. Phase 1 — Greater Bendigo Planning Suitability & Data Quality Foundation

### Scope
- **In Scope**:
  - Reproducible dependency specification (`pyproject.toml`) and PostGIS container environment (`docker-compose.yml`).
  - PostGIS schema initialization (`sql/00_init_schemas.sql`) and pre-flight validated GeoPackage loader (`src/load_postgis.py`).
  - Phase 1 statutory suitability pipeline (`sql/02_suitability_phase1.sql` and offline GDAL/OGR parity engine `src/suitability.py`) screening `FZ1`/`FZ2`/`FZ3` against 13 hard-exclusion overlay schemes (`AEO`, `BAO`, `BMO`, `EAO`, `EMO`, `ESO`, `FO`, `HO`, `LSIO`, `PAO`, `SBO`, `SMO`, `VPO`), exploding contiguous polygons `>= 50.0 ha`, and tagging intersecting advisory overlays (`soft_overlay_codes`, `soft_overlay_overlap_ha`).
  - Automated 22-check DQ & topology suite (`sql/03_dq_checks.sql` and `src/run_dq.py`) persisting `qa.dq_runs`, `qa.dq_check_results`, and JSON report output (`data/processed/dq_report_phase1.json`).
  - Offline `unittest` & `pytest` acceptance suites (`tests/test_loader.py`, `tests/test_suitability.py`, `tests/test_dq.py`, `tests/test_api.py`, `tests/test_grid.py`, `tests/test_dem.py`), plus opt-in live PostGIS integration tests (`tests/test_postgis_integration.py`).
  - Typed read-only FastAPI service (`src/api.py`) and two-job GitHub Actions CI workflow (`.github/workflows/ci.yml`: `Lint & Unit Tests` + isolated `postgis/postgis:16-3.4` `PostGIS Integration`).
  - Portfolio documentation (`README.md`) and phase gate governance (`docs/phase_gates.md`).
- **Out of Scope (Stop Boundary)**:
  - DEM elevation/slope/aspect filtering (`ELVIS` / Digital Earth Australia DEM-S).
  - Electricity transmission lines and substation proximity/scoring (`Geoscience Australia` / `AEMO`).
  - DEECA native vegetation / protected areas, Vicmap Transport road buffers, Agriculture Victoria VLUIS.
  - Cloud provisioning (AWS RDS/S3/Terraform) or scheduled cloud orchestration.

### Measurable Acceptance Criteria & Completion Conditions

| Gate ID | Criterion | Verification Method | Target / Threshold |
|---|---|---|---|
| `P1-CRS` | CRS invariant across all layers | `ST_SRID(geom)` / OGR layer SRS + metric `EPSG:7855` audit | `100%` `EPSG:7844` storage; `100%` `EPSG:7855` metrics |
| `P1-SUIT` | Greater Bendigo contiguous `FZ*` `>= 50 ha` baseline | `suitability.py` / `02_suitability_phase1.sql` | `112` sites, `104,187.51 ha` (`67.72%` of `FZ*`, `±0.5%` PostGIS/GEOS boundary tolerance) |
| `P1-DQ-RAW` | Raw layer inspection & topology separation | `run_dq.py` / `03_dq_checks.sql` | `0` zone overlaps `> 1.0 m²` (`CRITICAL`); `2` raw `LSIO1` invalid geoms logged (`WARN`); `5,276` overlay overlaps profiled (`INFO`); `0` duplicate PFIs (`CRITICAL`) |
| `P1-DQ-PROC` | Processed layer invariants | `run_dq.py --strict` | `0` invalid/null/empty geoms; `MIN(area_ha) >= 50.0`; `0` candidate self-overlaps `> 1.0 m²`; `0` hard-exclusion intrusions `> 1.0 m²` |
| `P1-TESTS` | Automated test & SQL contract coverage | `python3 -m unittest discover -s tests -v` | All tests pass offline with `0` failures/errors |
| `P1-HYGIENE` | Incremental commits & repo privacy | `git log --all --full-history --name-status`, `git status` | Focused milestone commits; zero exposure of `PROJECT_NOTES.md`, `data/`, or `.env` |

### Environment Verification Distinction (Offline vs. Live PostGIS & CI)
- **Offline / Local GDAL/OGR Verification**: Executed via `pytest -ra -v tests` (and zero-venv `python3 -m unittest discover`), `src/suitability.py --mode local`, and `src/run_dq.py --mode local --strict` against `data/raw/*.gpkg` (`tests/test_postgis_integration.py` skips locally unless an isolated `*_test` `VICGIS_TEST_DSN` is explicitly provided; all active offline suites pass with `0` failures/errors).
- **Host Live PostGIS & Cloud CI Verification**: Executed end-to-end against PostgreSQL 16 + PostGIS 3.4 (`vicgis`) via `docker compose up -d`, `src/load_postgis.py`, `src/suitability.py --mode postgis`, and `src/run_dq.py --mode postgis --strict` (`overall_status = PASS`, `22` checks, `0` critical failures, `112` sites, `min_area = 50.0601 ha`, exact parity with offline GDAL/OGR outputs), plus automated GitHub Actions CI (`.github/workflows/ci.yml`) running synthetic unit/API tests and an isolated `vicgis_test` PostGIS container on every push to `main` and pull request.

---

## 3. Phase 2 — Multi-Criteria Engineering, Terrain & Grid Integration

### Entry Gate
Phase 2 begins **only after**:
1. All Phase 1 acceptance criteria (`P1-CRS` through `P1-HYGIENE`) pass, including live PostGIS `vicgis` execution (`0` critical DQ failures) and verified `origin/main` push.
2. External Phase 2 input datasets (e.g., ELVIS / Vicmap DEM, AEMO transmission/substation layers, optional transport/land-use layers) are explicitly sourced and approved for download.

### Planned Scope & Deliverables
- **Data Ingestion (P0)**:
  - Geoscience Australia / AEMO-sourced Electricity Infrastructure (`raw.grid_substations`, `raw.grid_transmission_lines`) ingested via REST API over the Greater Bendigo LGA **bounding envelope expanded by 50 km in `EPSG:7855`** into `EPSG:7844` (capturing `24` substations and `55` transmission lines; `17` substations and `31` lines lie within `50 km` of the exact LGA polygon boundary, with identical nearest-grid distances across all `112` Phase 1 candidate sites). Page caches enforce a configurable freshness TTL (`--cache-ttl-hours`, default `24h`) and atomic temp-file GeoPackage replacement.
  - Digital Earth Australia / Geoscience Australia 1-second Smoothed DEM (`DEM-S` Cloud-Optimized GeoTIFF, native `EPSG:4326`) stream-clipped via `/vsicurl/` over the Greater Bendigo LGA bounding envelope expanded by `2 km` in `EPSG:7855`, warped in a single bilinear pass to `EPSG:7855` (`30 m × 30 m`, `-tap`, `NoData = -9999`), deriving Horn percent slope (`<= 5%` preferred utility-scale solar threshold) and aspect (without `-zero_for_flat` so flat pixels stay `NoData` rather than `0°` North) in a single staged transaction (`src/fetch_dem.py`, `tests/test_dem.py`).
- **Dual-Mode Candidate Derivation & Flagship Algorithm (P0 Core)**:
  - **Technology-Specific Area Thresholds**: Utility-scale **Solar** retains `>= 50.0 ha` contiguous polygons (`processed.candidate_solar_sites`); standalone **BESS** candidates (`>= 2.0 ha`) are derived directly from the unfiltered post-exclusion `FZ*` difference geometry so substation-adjacent `2–49 ha` parcels are not dropped by Phase 1's `50 ha` filter.
  - **Flagship Algorithm (P0)**: Morphological **Effective Buildable Footprint** in `EPSG:7855` (removing narrow dendritic corridors such as `site_id=1`, `8,641 ha` with Polsby-Popper `0.0536`, vs. compact `site_id=2`, `8,349 ha` with `0.6774`) plus transparent Solar vs. BESS suitability scoring (explicitly documenting engineering assumptions, validation methodology, and the distinction between geometric proximity and actual electrical hosting capacity).
  - **Weighted MCDA & Optional Sensitivity (P0 + P2)**: Reproducible MCDA ranking (`processed.candidate_sites_scored`), Top-10 ranked Greater Bendigo sites table, optional Monte Carlo weight-sensitivity stability check (P2); least-cost transmission routing and electrical load-flow modeling remain deferred (P3).
- **Outputs & QA (P0)**:
  - Automated Phase 2 DQ checks (grid/raster CRS, nodata/bounds validation, null-distance checks, score `[0, 1]` bounds) integrated into CI.
  - Static cartographic / analytical map (`docs/`) summarizing Top-10 ranked sites.

### Exit Gate & Stop Condition
- **Exit Gate**: Top-10 scored sites table, reproducible SQL/Python scoring pipeline, Phase 2 DQ checks (`critical_failures == 0`), and static portfolio map verified with unit/integration tests.
- **Stop Condition**: Do **not** provision AWS cloud infrastructure during Phase 2.

---

## 3.5 Phase 2.5 (Optional Lightweight Extension) — Read-Only Geospatial MCP & AI Evaluation

- **Entry Gate**: Phase 2 scored schema and DQ gates are frozen and passing.
- **Scope**: Extract shared deterministic Python query functions consumed by both `src/api.py` and a thin read-only MCP adapter (`src/mcp_server.py` exposing `search_sites`, `compare_sites`, and `get_quality_report`), accompanied by a structured evaluation suite (`evals/`) verifying tool selection, numeric/unit accuracy, and refusal of unsupported claims without placing paid LLM calls inside mandatory CI.

---

## 4. Phase 3 — Cloud Infrastructure, Cloud-Native Exports & Automated Orchestration

### Entry Gate
Phase 3 begins **only after**:
1. Phase 2 scored outputs, DQ checks, and static map pass verification.
2. Any external cloud account usage, AWS resource provisioning (and associated cost estimates), and scheduled ingestion endpoints are explicitly reviewed and approved before `terraform apply`.

### Planned Scope & Deliverables
- **Infrastructure as Code**: Terraform module provisioning managed PostgreSQL/PostGIS (or single-node EC2 Docker) + object storage (`S3`) in Australian AWS regions (`ap-southeast-4` Melbourne / `ap-southeast-2` Sydney), cleanly separated from local dev credentials and guarded by AWS Budgets alerts.
- **Cloud-Native Spatial Analytics**: GeoParquet exports of `processed.*` layers alongside DuckDB spatial verification queries for serverless/columnar portfolio interoperability.
- **Extended Automation & Monitoring**: Expand existing GitHub Actions CI with Phase 2/3 checks, scheduled Vicmap VaaS refresh pipeline, and automated DQ alerting (`qa.dq_runs` failure notifications).
- **Portfolio Showcase**: Published static/cloud map artifacts and reproducible deployment guide.

### Exit Gate & Stop Condition
- **Exit Gate**: Reproducible `terraform plan` / deployment verification, automated CI checks green, end-to-end cloud/GeoParquet parity verified with `critical_failures == 0`, and zero leaked secrets or private artifacts.
- **Stop Condition**: Execution halts at the verified portfolio release boundary; ongoing paid cloud resources must be explicitly torn down or approved for retention.
