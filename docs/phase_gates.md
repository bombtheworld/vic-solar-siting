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
  - Offline `unittest` acceptance suites (`tests/test_loader.py`, `tests/test_suitability.py`, `tests/test_dq.py`).
  - Portfolio documentation (`README.md`) and phase gate governance (`docs/phase_gates.md`).
- **Out of Scope (Stop Boundary)**:
  - DEM elevation/slope/aspect filtering (`ELVIS` / Vicmap Elevation).
  - AEMO transmission lines, terminal stations, and zone substation proximity/capacity scoring.
  - DEECA native vegetation / protected areas, Vicmap Transport road buffers, Agriculture Victoria VLUIS.
  - Cloud provisioning (AWS RDS/S3/Terraform), CI/CD pipelines, or web map tile servers.

### Measurable Acceptance Criteria & Completion Conditions

| Gate ID | Criterion | Verification Method | Target / Threshold |
|---|---|---|---|
| `P1-CRS` | CRS invariant across all layers | `ST_SRID(geom)` / OGR layer SRS + metric `EPSG:7855` audit | `100%` `EPSG:7844` storage; `100%` `EPSG:7855` metrics |
| `P1-SUIT` | Greater Bendigo contiguous `FZ*` `>= 50 ha` baseline | `suitability.py` / `02_suitability_phase1.sql` | `112` sites, `104,187.51 ha` (`67.72%` of `FZ*`, `±0.5%` PostGIS/GEOS boundary tolerance) |
| `P1-DQ-RAW` | Raw layer inspection & topology separation | `run_dq.py` / `03_dq_checks.sql` | `0` zone overlaps `> 1.0 m²` (`CRITICAL`); `2` raw `LSIO1` invalid geoms logged (`WARN`); `5,276` overlay overlaps profiled (`INFO`); `0` duplicate PFIs (`CRITICAL`) |
| `P1-DQ-PROC` | Processed layer invariants | `run_dq.py --strict` | `0` invalid/null/empty geoms; `MIN(area_ha) >= 50.0`; `0` candidate self-overlaps `> 1.0 m²`; `0` hard-exclusion intrusions `> 1.0 m²` |
| `P1-TESTS` | Automated test & SQL contract coverage | `python3 -m unittest discover -s tests -v` | All tests pass offline with `0` failures/errors |
| `P1-HYGIENE` | Incremental commits & repo privacy | `git log --all --full-history --name-status`, `git status` | Focused milestone commits; zero exposure of `PROJECT_NOTES.md`, `data/`, or `.env` |

### Environment Verification Distinction (Offline vs. Live PostGIS)
- **Offline / Local GDAL/OGR Verification**: Executed inside the build environment using `tests/test_*.py`, `src/suitability.py --mode local`, and `src/run_dq.py --mode local --strict` against `data/raw/*.gpkg`.
- **Host Live PostGIS & Remote Push Gate**: Running `docker compose up -d`, `src/load_postgis.py`, `src/suitability.py --mode postgis`, `src/run_dq.py --mode postgis --strict` against `vicgis`, and `git push origin main` requires host Docker/TCP/network access. Any criterion requiring live PostGIS execution remains explicitly tracked as **pending host verification** until executed on the host database (never assumed or simulated).

---

## 3. Phase 2 — Multi-Criteria Engineering, Terrain & Grid Integration

### Entry Gate
Phase 2 begins **only after**:
1. All Phase 1 acceptance criteria (`P1-CRS` through `P1-HYGIENE`) pass, including live PostGIS `vicgis` execution (`0` critical DQ failures) and verified `origin/main` push.
2. External Phase 2 input datasets (e.g., ELVIS / Vicmap DEM, AEMO transmission/substation layers, optional transport/land-use layers) are explicitly sourced and approved for download.

### Planned Scope & Deliverables
- **Data Ingestion**:
  - Terrain elevation / slope raster ingestion (1 m–10 m DEM) with zonal slope statistics (`<= 5%` preferred utility-scale solar threshold) and terrain-derived buildable masks.
  - AEMO transmission lines, zone/terminal substations, and Vicmap Transport road network ingestion into `raw.*` (`EPSG:7844`).
- **Engineering & Analytical Scoring (`processed.candidate_sites_scored`)**:
  - `EPSG:7855` distance metrics to nearest substation, transmission corridor, and sealed road access.
  - Weighted Multi-Criteria Decision Analysis (MCDA) scoring and Top-10 ranked Greater Bendigo candidate sites table.
  - Optional advanced siting module (selected at Phase 2 kickoff): e.g., morphological effective packable MW footprint (accounting for array setbacks/fragmented corridors such as `site_id=1`), constraint-aware least-cost grid connection routing, or Monte Carlo MCDA weight-sensitivity stability analysis.
- **Outputs & QA**:
  - Automated Phase 2 DQ checks (raster CRS/nodata/bounds validation, network connectivity/null-distance checks, score normalization `[0, 1]` bounds).
  - Static cartographic / analytical visual outputs (`docs/` or `notebooks/`) summarizing Top-10 ranked sites.

### Exit Gate & Stop Condition
- **Exit Gate**: Top-10 scored sites table, reproducible SQL/Python scoring pipeline, Phase 2 DQ checks (`critical_failures == 0`), and static portfolio map verified with unit/integration tests.
- **Stop Condition**: Do **not** provision cloud infrastructure, automated CI/CD runners, or live web services during Phase 2.

---

## 4. Phase 3 — Cloud Infrastructure, Cloud-Native Exports & Automated Orchestration

### Entry Gate
Phase 3 begins **only after**:
1. Phase 2 scored outputs, DQ checks, and static map pass verification.
2. Any external cloud account usage, AWS resource provisioning (and associated cost estimates), and scheduled ingestion endpoints are explicitly reviewed and approved before `terraform apply`.

### Planned Scope & Deliverables
- **Infrastructure as Code**: Terraform module provisioning managed PostgreSQL/PostGIS + object storage (`S3`) cleanly separated from local dev credentials.
- **Cloud-Native Spatial Analytics**: GeoParquet exports of `processed.*` layers alongside DuckDB spatial verification queries for serverless/columnar portfolio interoperability.
- **Automation & Monitoring**: CI/CD test + SQL/ruff lint workflow, scheduled Vicmap VaaS refresh pipeline, and automated DQ alerting (`qa.dq_runs` failure notifications).
- **Portfolio Showcase**: Published static/cloud map artifacts and reproducible deployment guide.

### Exit Gate & Stop Condition
- **Exit Gate**: Reproducible `terraform plan` / deployment verification, automated CI checks green, end-to-end cloud/GeoParquet parity verified with `critical_failures == 0`, and zero leaked secrets or private artifacts.
- **Stop Condition**: Execution halts at the verified portfolio release boundary; ongoing paid cloud resources must be explicitly torn down or approved for retention.
