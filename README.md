# `vic-solar-siting` — Greater Bendigo Utility-Scale Solar Siting & Geospatial Data Quality Pipeline

[![CI](https://github.com/bombtheworld/vic-solar-siting/actions/workflows/ci.yml/badge.svg)](https://github.com/bombtheworld/vic-solar-siting/actions/workflows/ci.yml)

A reproducible **PostGIS + Python (GDAL/OGR)** spatial engineering pipeline that evaluates Greater Bendigo's statutory planning controls (`Vicmap Planning`) to identify contiguous utility-scale solar candidate sites (`>= 50 ha`) under strict Coordinate Reference System (CRS) and automated Data Quality (DQ) governance.

---

## Executive Finding (Phase 1 — Greater Bendigo)

Applying Victoria's statutory planning zones and 13 hard-exclusion overlays across the **City of Greater Bendigo** (`300,161.28 ha` / `3,001.61 km²` mapped across `1,725` planning zone polygons):

- **Base Farming Zone (`FZ1`, `FZ2`, `FZ3`)**: `88` polygons totaling **`153,846.60 ha`** (`1,538.47 km²`, `51.25%` of the LGA). *Rural Conservation Zone (`RCZ1–4`, `31,920.35 ha`) is intentionally excluded because its statutory purpose under the Victoria Planning Provisions is environmental conservation rather than agricultural or utility development.*
- **Qualifying Contiguous Candidate Sites (`>= 50.0 ha`)**: **`112` sites** totaling **`104,187.51 ha` (`1,041.88 km²`)**, retaining **`67.72%`** of Farming Zone land after dissolving schedule boundaries and subtracting all statutory hard exclusions.
- **Site Size Distribution**: Largest contiguous site is **`8,641.41 ha`** (`site_id=1`, `FZ1`); smallest qualifying site is **`50.06 ha`** (`site_id=112`, `FZ1`).
- **Advisory / Soft Overlay Tagging**: **`21` of `112` candidate sites** intersect non-exclusion advisory overlays (`RO`, `SCO`, `DPO`, `DDO`, `DCPO`) covering `4,162.83 ha` of net unioned area, while **`0` sites** intrude into any hard-exclusion overlay (`> 1.0 m²` threshold).

### Top 5 Candidate Sites (Phase 1 Statutory Screening)

| `site_id` | Source Zones | Area (ha) | Perimeter (m) | Compactness (Polsby-Popper) | Soft Overlays | Soft Overlap (ha) | Centroid (Lon, Lat) |
|---:|---|---:|---:|---:|---|---:|---|
| 1 | `FZ1` | 8,641.4133 | 142,339.07 | 0.0536 | `RO` | 665.4031 | `144.465947, -36.570645` |
| 2 | `FZ1` | 8,348.7965 | 39,353.09 | 0.6774 | `SCO` | 671.4927 | `144.583189, -36.436154` |
| 3 | `FZ1` | 6,526.2439 | 61,045.80 | 0.2201 | `DPO` | 2.9665 | `144.546452, -36.537014` |
| 4 | `FZ1` | 6,189.0294 | 56,736.13 | 0.2416 | `—` | 0.0000 | `144.497683, -36.447502` |
| 5 | `FZ1` | 6,127.4055 | 113,753.76 | 0.0595 | `RO` | 61.1516 | `144.259911, -36.546902` |

> **Engineering Note**: Site #1 has low Polsby-Popper compactness (`0.0536`) due to dendritic waterway/road exclusion corridors cutting through a large contiguous Farming Zone parcel, whereas Site #2 (`0.6774`) is highly compact. Compactness and effective packable footprint are tracked explicitly for downstream Phase 2 engineering scoring.

---

## Architecture & Pipeline

The pipeline supports both **PostgreSQL 16 + PostGIS 3.4** (`vicgis`) execution and **offline GDAL/OGR local GeoPackage** parity execution (`--mode local`):

```text
Vicmap Planning VaaS REST API (ArcGIS FeatureServer)
  └─ src/fetch_vicmap.py        Paginated EsriJSON fetch (retries/backoff) -> ogr2ogr EPSG:7844 GPKG
       │
       ├──► PostGIS Path (--mode postgis)
       │      ├─ sql/00_init_schemas.sql + src/load_postgis.py
       │      │    Pre-flight validate GPKGs -> init raw/processed/qa -> ogr2ogr GIST load into raw.*
       │      ├─ sql/02_suitability_phase1.sql (or src/suitability.py --mode postgis)
       │      │    Repair geometries -> dissolve FZ* -> subtract 13 hard overlays in EPSG:7855
       │      │    -> explode >= 50 ha polygons -> reproject EPSG:7844 -> processed.candidate_solar_sites
       │      └─ sql/03_dq_checks.sql (or src/run_dq.py --mode postgis --strict)
       │           Run 22 spatial/attribute/topology checks -> qa.dq_runs + qa.dq_check_results + JSON
       │
       └──► Offline GDAL/OGR Parity Path (--mode local)
              ├─ src/suitability.py --mode local
              │    Writes 3 EPSG:7844 layers to data/processed/bendigo_phase1_outputs.gpkg
              └─ src/run_dq.py --mode local --strict
                   Validates raw + processed layers -> data/processed/dq_report_phase1.json
```

### Statutory Overlay Classification

- **13 Hard-Exclusion Overlay Schemes (`is_hard_exclusion = TRUE`)**:
  `AEO` (Airport Environs), `BAO` (Buffer Area), `BMO` (Bushfire Management), `EAO` (Environmental Audit), `EMO` (Erosion Management), `ESO` (Environmental Significance), `FO` (Floodway), `HO` (Heritage), `LSIO` (Land Subject to Inundation), `PAO` (Public Acquisition), `SBO` (Special Building), `SMO` (Salinity Management), `VPO` (Vegetation Protection).
- **Advisory / Soft Overlays (`is_hard_exclusion = FALSE`)**:
  `RO` (Restructure), `SCO` (Specific Controls), `DPO` (Development Plan), `DDO` (Design and Development), `DCPO`, `SLO`, `NCO`, `PO`. Intersecting soft overlays are preserved as site attributes (`soft_overlay_codes`, net unioned `soft_overlay_overlap_ha`) rather than subtracted.

---

## Coordinate Reference System (CRS) Standard

All spatial tables, GeoPackages, SQL queries, and Python GDAL/OGR transforms enforce Victoria's GDA2020 dual-CRS invariant:

1. **Storage CRS — `EPSG:7844` (GDA2020 geographic, degrees)**:
   All `raw.*` and `processed.*` geometries are persisted and indexed in `EPSG:7844`.
2. **Metric CRS — `EPSG:7855` (GDA2020 / MGA Zone 55, meters)**:
   Every `ST_Area`, `ST_Perimeter`, `ST_Distance`, `ST_Buffer`, `ST_Difference`, and pairwise overlap threshold (`> 1.0 m²`) transforms geometries into `EPSG:7855` prior to computation.
3. **GDAL 3+ Axis-Order Safeguard (`OAMS_TRADITIONAL_GIS_ORDER`)**:
   Python `osgeo.osr.SpatialReference` instances explicitly call `SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)` on both `EPSG:7844` and `EPSG:7855` so `(lon, lat)` axis ordering matches PostGIS and prevents swapped-coordinate geometry corruption.

---

## Automated Geospatial Data Quality (`sql/03_dq_checks.sql` & `src/run_dq.py`)

`run_dq.py` executes **22 automated checks** across all 5 datasets (`raw.planning_zones`, `raw.planning_overlays`, `processed.planning_zones_clean`, `processed.planning_overlays_clean`, `processed.candidate_solar_sites`) and fails fast on any `CRITICAL` violation (`--strict`):

- **Real Raw Defect Detection & Repair**:
  Raw Vicmap `planning_overlays` contains **`2` invalid `LSIO1` geometries** (`pfi=4251283` and `pfi=4251807`, `Ring Self-intersection`). The DQ suite flags raw overlay invalidity as `WARN`, `suitability` repairs them via `ST_MakeValid` / `MakeValid` (`was_repaired = TRUE`), and `processed.planning_overlays_clean` enforces **`0` invalid geometries** (`CRITICAL`).
- **Dataset-Appropriate Topology Rules**:
  - `raw.planning_zones` enforces a strict **planar partition** (`CRITICAL`: `0` pairwise interior overlaps `> 1.0 m²`).
  - `raw.planning_overlays` legitimately stacks multiple statutory controls over the same parcel; the DQ suite records **`5,276` overlapping pairs (`70,837.69 ha` pairwise sum)** as `INFO` without false-positive failure while still enforcing **`0` duplicate PFIs** (`CRITICAL`).
- **Post-Suitability Geometric Invariants (`CRITICAL`)**:
  - `100%` `EPSG:7844` SRID consistency and `0` null/empty/invalid geometries across all `processed.*` layers.
  - `MIN(area_ha) >= 50.0` (`50.0601 ha` observed).
  - `0` candidate-to-candidate overlaps `> 1.0 m²`.
  - `0` hard-exclusion overlay intrusions `> 1.0 m²`.

Latest verified run (`data/processed/dq_report_phase1.json`): **`overall_status = "PASS"`**, `critical_failures = 0`, `warnings = 1` (the `2` expected raw `LSIO1` geometries).

---

## Repository Structure

```text
vic-solar-siting/
├── .github/workflows/ci.yml      # Two-job GitHub Actions CI (Lint/Unit + live PostGIS)
├── docker-compose.yml            # PostgreSQL 16 + PostGIS 3.4 container (db: vicgis)
├── pyproject.toml                # Package metadata, psycopg/FastAPI deps, pytest/ruff config
├── docs/
│   └── phase_gates.md            # Phase 1–3 governance, acceptance criteria & stop gates
├── sql/
│   ├── 00_init_schemas.sql       # Extension, raw/processed/qa schemas, processed & QA tables
│   ├── 01_explore_planning.sql   # Exploratory profiling queries for raw.planning_zones
│   ├── 02_suitability_phase1.sql # PostGIS Phase 1 cleaning, subtraction & candidate generation
│   └── 03_dq_checks.sql          # PostGIS 22-check DQ suite populating qa.dq_runs/results
├── src/
│   ├── fetch_vicmap.py           # Paginated Vicmap VaaS API downloader + ogr2ogr merge
│   ├── fetch_grid.py             # GA Electricity Infrastructure REST ingestion + PostGIS load
│   ├── fetch_dem.py              # DEA 1s DEM-S COG clip + EPSG:7855 slope/aspect derivation
│   ├── load_postgis.py           # Pre-flight GPKG validator, schema init & ogr2ogr loader
│   ├── suitability.py            # Offline GDAL/OGR parity engine & PostGIS SQL runner
│   ├── run_dq.py                 # Automated DQ runner (local GPKG & PostGIS) + JSON report
│   └── api.py                    # Read-only FastAPI service (/health, /sites, /dq/latest)
└── tests/
    ├── test_loader.py            # CLI/DSN/SQL contract & pre-flight validation tests
    ├── test_suitability.py       # Synthetic edge-case & Bendigo E2E suitability tests
    ├── test_dq.py                # Synthetic failure-injection & Bendigo DQ tests
    ├── test_api.py               # FastAPI contract, CRS-guard & failure-mode tests
    ├── test_grid.py              # GA grid ingestion, TTL cache, atomic merge & parity tests
    ├── test_dem.py               # Analytical slope/aspect, COG clip cache & Bendigo DEM tests
    └── test_postgis_integration.py # Opt-in isolated (*_test) live PostGIS integration suite
```

---

## Reproducible Setup & Commands

### Prerequisites

- **Python `>= 3.11`** with GDAL/OGR bindings (`osgeo.gdal`, `osgeo.ogr`, `osgeo.osr`), `numpy` (bundled with GDAL Python packages), and CLI tools (`ogr2ogr`, `ogrinfo`, `gdal_translate`, `gdalwarp`, `gdaldem`, `psql`):
  ```bash
  # macOS (Homebrew)
  brew install gdal libpq spatialite-tools
  ```
- **Docker** (for live PostGIS execution) and optional `psycopg[binary]>=3.2` (`pip install -e ".[dev]"`).

### 1. Run Offline GDAL/OGR Pipeline (No Database Required)

```bash
# Optional: refresh raw Vicmap GeoPackages from Victoria's VaaS API
python3 src/fetch_vicmap.py --lga "%BENDIGO%" --merge

# Derive cleaned layers + 112 candidate sites -> data/processed/bendigo_phase1_outputs.gpkg
python3 src/suitability.py --mode local

# Run all 22 automated DQ checks -> data/processed/dq_report_phase1.json
python3 src/run_dq.py --mode local --strict
```

### 2. Run Full PostgreSQL 16 + PostGIS 3.4 Pipeline

```bash
# Start PostGIS container (db=vicgis, user=gis, password=gis, port=5432)
docker compose up -d

# Validate GeoPackages, initialize schemas/tables, and load raw.* layers
python3 src/load_postgis.py --dry-run   # preview pre-flight & ogr2ogr commands
python3 src/load_postgis.py

# Execute Phase 1 suitability in PostGIS
python3 src/suitability.py --mode postgis

# Execute Phase 1 DQ suite in PostGIS and export JSON report
python3 src/run_dq.py --mode postgis --strict

# Phase 2 (Task 2.1): ingest GA Substations & Transmission Lines (envelope + 50 km in EPSG:7855)
python3 src/fetch_grid.py --load-postgis

# Phase 2 (Task 2.2): stream-clip DEA 1s DEM-S COG (envelope + 2 km) & derive EPSG:7855 30 m slope/aspect
python3 src/fetch_dem.py
```

*(Override the default connection string `postgresql://gis:gis@localhost:5432/vicgis` via `--pg-dsn` or `VICGIS_DSN`.)*

### 3. Run Automated Test Suite

```bash
# Full suite (with FastAPI & pytest installed in .venv)
pytest -ra -v tests

# Zero-venv standard library compatibility run
python3 -m unittest discover -s tests -v
```

All unit, API contract, and ingestion tests (`tests/test_loader.py`, `tests/test_suitability.py`, `tests/test_dq.py`, `tests/test_api.py`, `tests/test_grid.py`, `tests/test_dem.py`) run cleanly offline against synthetic fixtures and, when present locally, verify Greater Bendigo real-data parity; `tests/test_postgis_integration.py` runs when an isolated `*_test` `VICGIS_TEST_DSN` is provided (and automatically in GitHub Actions CI).

### 4. Read-Only FastAPI Service & CI Quality Gate

```bash
# Serve Phase 1 candidate sites and latest DQ report (read-only)
uvicorn src.api:app --reload
```

- **Endpoints**: `GET /health` (CRS & artifact readiness), `GET /sites` (area, compactness, and soft-overlay filtering with pagination), `GET /sites/{site_id}`, and `GET /dq/latest` (filterable by `status` and `severity`), with interactive OpenAPI docs at `/docs`.
- **CI Quality Gate (`.github/workflows/ci.yml`)**: Runs Ruff baseline checks, full synthetic and API `pytest` suites (`tests/`), and an isolated PostgreSQL 16 + PostGIS 3.4 (`vicgis_test`) integration test (`tests/test_postgis_integration.py`) verifying `load_postgis.py` → `suitability.py --mode postgis` → `run_dq.py --mode postgis --strict`.

---

## Phased Roadmap

Project execution is governed by explicit milestone gates documented in [`docs/phase_gates.md`](docs/phase_gates.md):

- **Phase 1 (Complete; Offline, Live PostGIS & CI Verified)** — *Greater Bendigo Planning Suitability, API & CI Foundation*: Reproducible Vicmap ingestion, CRS-enforced PostGIS/GDAL suitability screening (`112` sites / `104,187.51 ha`), 22-check automated DQ governance (`0` critical failures), typed read-only FastAPI service, and two-job GitHub Actions CI.
- **Phase 2 (In Progress)** — *Multi-Criteria Engineering, Terrain & Grid Integration*:
  - **Complete**:
    - Task 2.0–2.1: Geoscience Australia grid ingestion (`src/fetch_grid.py`: `24` substations + `55` transmission lines over the `EPSG:7855` +50 km bounding envelope, loaded into `raw.grid_*`).
    - Task 2.2: Digital Earth Australia 1s `DEM-S` COG stream-clipping (`src/fetch_dem.py`, envelope +2 km -> `EPSG:7855` `30 m` DEM, Horn percent slope, and Southern-Hemisphere aspect without `-zero_for_flat`; Greater Bendigo baseline: `100.0–744.26 m`, `80.64%` `<= 5%` slope, `53.36%` flat or north-facing).
  - **Next (P0 Core)**: Dual-mode Solar (`>= 50 ha`) vs. standalone BESS (`>= 2 ha`) candidate pools, Effective Buildable Footprint algorithm, weighted MCDA ranking + sensitivity analysis, Phase 2 DQ checks, and Top-10 analytical map.
- **Phase 2.5 (Planned Optional Extension)** — *Read-Only Geospatial MCP & AI Evaluation*: Shared deterministic query module exposed to both FastAPI and a thin read-only MCP adapter (`search_sites`, `compare_sites`, `get_quality_report`) backed by a structured offline eval suite (`evals/`).
- **Phase 3 (Planned)** — *Cloud Infrastructure, Cloud-Native Exports & Orchestration*: Terraform-provisioned PostgreSQL/PostGIS and S3 in Australian AWS regions (`ap-southeast-4` / `ap-southeast-2`), GeoParquet/DuckDB analytical exports, and scheduled VaaS refresh with DQ alerting.
