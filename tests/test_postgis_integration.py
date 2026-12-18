"""Isolated end-to-end PostGIS integration tests (`load_postgis` -> `suitability` -> `run_dq`)."""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from osgeo import gdal, ogr, osr

try:
    import httpx  # noqa: F401
    from fastapi.testclient import TestClient

    from src.api import create_app

    HAS_FASTAPI_DEPS = True
except ImportError:  # pragma: no cover - exercised under zero-venv unittest discovery
    HAS_FASTAPI_DEPS = False

gdal.UseExceptions()
ogr.UseExceptions()
osr.UseExceptions()

REPO_ROOT = Path(__file__).resolve().parent.parent
LOADER_SCRIPT = REPO_ROOT / "src" / "load_postgis.py"
SUITABILITY_SCRIPT = REPO_ROOT / "src" / "suitability.py"
RUN_DQ_SCRIPT = REPO_ROOT / "src" / "run_dq.py"

ENV_TEST_DSN = "VICGIS_TEST_DSN"
ENV_CI = "CI"
ENV_REQUIRE_POSTGIS = "REQUIRE_POSTGIS_INTEGRATION"
HOMEBREW_PSQL_PATH = Path("/opt/homebrew/opt/libpq/bin/psql")


def _make_srs(epsg: int) -> osr.SpatialReference:
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


_SRS_7844 = _make_srs(7844)
_SRS_7855 = _make_srs(7855)
_TX_7855_TO_7844 = osr.CoordinateTransformation(_SRS_7855, _SRS_7844)


def _rect_7844(xmin: float, ymin: float, xmax: float, ymax: float) -> ogr.Geometry:
    """Build a valid EPSG:7844 MultiPolygon from an EPSG:7855 bounding box (meters)."""
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for x, y in (
        (xmin, ymin),
        (xmax, ymin),
        (xmax, ymax),
        (xmin, ymax),
        (xmin, ymin),
    ):
        ring.AddPoint_2D(x, y)
    poly = ogr.Geometry(ogr.wkbPolygon)
    poly.AddGeometry(ring)
    mp = ogr.Geometry(ogr.wkbMultiPolygon)
    mp.AddGeometry(poly)
    mp.Transform(_TX_7855_TO_7844)
    return mp


def _bowtie_7844(xmin: float, ymin: float, xmax: float, ymax: float) -> ogr.Geometry:
    """Build a self-intersecting bowtie EPSG:7844 MultiPolygon from EPSG:7855 bounds."""
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for x, y in (
        (xmin, ymin),
        (xmax, ymax),
        (xmax, ymin),
        (xmin, ymax),
        (xmin, ymin),
    ):
        ring.AddPoint_2D(x, y)
    poly = ogr.Geometry(ogr.wkbPolygon)
    poly.AddGeometry(ring)
    mp = ogr.Geometry(ogr.wkbMultiPolygon)
    mp.AddGeometry(poly)
    mp.Transform(_TX_7855_TO_7844)
    return mp


def _is_geom_valid_quiet(geom: ogr.Geometry) -> bool:
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        return bool(geom.IsValid())
    finally:
        gdal.PopErrorHandler()


def _create_raw_gpkg(
    path: Path,
    layer_name: str,
    features: list[dict[str, Any]],
    epsg: int = 7844,
) -> Path:
    """Create a raw Vicmap-compatible GeoPackage with all 9 required attributes populated."""
    srs = _make_srs(epsg)
    driver = ogr.GetDriverByName("GPKG")
    if path.exists():
        path.unlink()

    ds = driver.CreateDataSource(str(path))
    try:
        layer = ds.CreateLayer(layer_name, srs=srs, geom_type=ogr.wkbMultiPolygon)
        field_defs = (
            ("pfi", ogr.OFTInteger),
            ("scheme_code", ogr.OFTString),
            ("lga_code", ogr.OFTString),
            ("lga", ogr.OFTString),
            ("zone_num", ogr.OFTInteger),
            ("zone_status", ogr.OFTString),
            ("zone_code", ogr.OFTString),
            ("zone_description", ogr.OFTString),
            ("gaz_begin_date", ogr.OFTDateTime),
            ("pfi_created", ogr.OFTDateTime),
            ("ufi", ogr.OFTInteger),
            ("ufi_created", ogr.OFTDateTime),
            ("Shape__Area", ogr.OFTReal),
            ("Shape__Length", ogr.OFTReal),
        )
        for name, ftype in field_defs:
            layer.CreateField(ogr.FieldDefn(name, ftype))

        defn = layer.GetLayerDefn()
        for idx, row in enumerate(features, start=1):
            feat = ogr.Feature(defn)
            feat.SetField("pfi", int(row["pfi"]))
            feat.SetField("scheme_code", str(row["scheme_code"]))
            feat.SetField("lga_code", str(row.get("lga_code", "325")))
            feat.SetField("lga", str(row.get("lga", "GREATER BENDIGO")))
            feat.SetField("zone_num", int(row.get("zone_num", idx)))
            feat.SetField("zone_status", str(row.get("zone_status", "g")))
            feat.SetField("zone_code", str(row["zone_code"]))
            feat.SetField("zone_description", str(row.get("zone_description", row["zone_code"])))
            feat.SetField("gaz_begin_date", str(row.get("gaz_begin_date", "2025-01-15T00:00:00Z")))
            feat.SetField("pfi_created", str(row.get("pfi_created", "2026-01-01T00:00:00Z")))
            feat.SetField("ufi", int(row.get("ufi", idx * 10000 + int(row["pfi"]))))
            feat.SetField("ufi_created", str(row.get("ufi_created", "2026-11-01T00:00:00Z")))
            geom = row["geom"]
            feat.SetField("Shape__Area", float(row.get("Shape__Area", geom.GetArea())))
            feat.SetField(
                "Shape__Length", float(row.get("Shape__Length", geom.Boundary().Length()))
            )
            feat.SetGeometry(geom)
            layer.CreateFeature(feat)
    finally:
        ds = None
    return path


_SIMPLE_DBNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


def _extract_dbname(dsn: str) -> str:
    """Extract a simple PostgreSQL database name from an unambiguous PostgreSQL URI."""
    stripped = dsn.strip()
    if not stripped:
        raise ValueError(f"{ENV_TEST_DSN} must not be empty.")
    if any(ch.isspace() for ch in stripped):
        raise ValueError(
            f"{ENV_TEST_DSN} must be a single PostgreSQL URI without whitespace."
        )

    parsed = urlparse(stripped)
    if parsed.scheme not in {"postgresql", "postgres"}:
        raise ValueError(
            f"{ENV_TEST_DSN} must use an unambiguous 'postgresql://' or 'postgres://' URI "
            "(conninfo and OGR 'PG:' formats are rejected to prevent libpq target ambiguity)."
        )
    if not parsed.hostname:
        raise ValueError(f"{ENV_TEST_DSN} URI must specify an explicit hostname.")
    if parsed.query or parsed.params or parsed.fragment:
        raise ValueError(
            f"{ENV_TEST_DSN} URI must not include query parameters, params, or fragments "
            "(prevents libpq overrides such as '?dbname=vicgis')."
        )

    raw_path = parsed.path
    if not raw_path.startswith("/") or raw_path.count("/") != 1:
        raise ValueError(
            f"{ENV_TEST_DSN} URI must specify a single '/<dbname>' path segment."
        )

    dbname = raw_path[1:]
    if not _SIMPLE_DBNAME_RE.fullmatch(dbname):
        raise ValueError(
            f"Unsupported database identifier {dbname!r} in {ENV_TEST_DSN}; "
            "expected a simple identifier ending in '_test' (e.g., 'vicgis_test')."
        )
    return dbname


def _validate_test_dsn(dsn: str) -> str:
    """Reject production `vicgis` and require an isolated `*_test` database name."""
    dbname = _extract_dbname(dsn)
    lowered = dbname.lower()
    if lowered == "vicgis":
        raise ValueError(
            "Refusing to run destructive PostGIS integration test against production "
            "database 'vicgis'. Point VICGIS_TEST_DSN at an isolated '*_test' database "
            "(e.g., 'vicgis_test')."
        )
    if not lowered.endswith("_test") or len(dbname) <= len("_test"):
        raise ValueError(
            f"Refusing to run PostGIS integration test against database {dbname!r}; "
            "database name must end with '_test' (e.g., 'vicgis_test')."
        )
    return dbname


def _is_truthy_env(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in {"1", "true"}


def _resolve_test_dsn(env: Mapping[str, str]) -> str | None:
    """Resolve and validate `VICGIS_TEST_DSN`, failing closed in required CI jobs."""
    dsn = env.get(ENV_TEST_DSN, "").strip()
    if not dsn:
        if _is_truthy_env(env, ENV_CI) and _is_truthy_env(env, ENV_REQUIRE_POSTGIS):
            raise RuntimeError(
                f"{ENV_TEST_DSN} is required when {ENV_CI} and {ENV_REQUIRE_POSTGIS} are set."
            )
        return None
    _validate_test_dsn(dsn)
    return dsn


def _run_pipeline_script(script: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("VICGIS_DSN", None)
    env.setdefault("PYTHONUNBUFFERED", "1")
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _find_psql_executable() -> str | None:
    on_path = shutil.which("psql")
    if on_path:
        return on_path
    if HOMEBREW_PSQL_PATH.is_file() and os.access(HOMEBREW_PSQL_PATH, os.X_OK):
        return str(HOMEBREW_PSQL_PATH)
    return None


_VERIFY_DB_STATE_SQL_PSYCOPG = """
SELECT json_build_object(
    'site_count', (SELECT COUNT(*) FROM processed.candidate_solar_sites),
    'bad_srid_count', (
        SELECT COUNT(*)
        FROM processed.candidate_solar_sites
        WHERE geom IS NULL OR ST_SRID(geom) <> 7844
    ),
    'min_area_ha', (
        SELECT MIN(area_ha)::DOUBLE PRECISION FROM processed.candidate_solar_sites
    ),
    'has_ro_soft_overlay', EXISTS (
        SELECT 1
        FROM processed.candidate_solar_sites
        WHERE 'RO' = ANY(soft_overlay_codes)
    ),
    'has_fz1_and_fz2', EXISTS (
        SELECT 1
        FROM processed.candidate_solar_sites
        WHERE 'FZ1' = ANY(source_zone_codes) AND 'FZ2' = ANY(source_zone_codes)
    ),
    'repaired_overlay_count', (
        SELECT COUNT(*)
        FROM processed.planning_overlays_clean
        WHERE was_repaired
    ),
    'dq_run_status', (
        SELECT overall_status
        FROM qa.dq_runs
        WHERE run_id = %s
    ),
    'dq_check_count', (
        SELECT COUNT(*)
        FROM qa.dq_check_results
        WHERE run_id = %s
    )
)::TEXT;
""".strip()

_VERIFY_DB_STATE_SQL_PSQL = _VERIFY_DB_STATE_SQL_PSYCOPG.replace("%s", ":'run_id'")


def _query_postgis_state(pg_dsn: str, run_id: str) -> dict[str, Any]:
    """Verify PostGIS `processed.*` and `qa.*` tables via `psycopg`, falling back to `psql`."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        raise ValueError(f"Unexpected run_id format: {run_id!r}")

    try:
        psycopg = importlib.import_module("psycopg")
    except ImportError:
        psycopg = None

    raw_json: str | None = None
    if psycopg is not None:
        with psycopg.connect(pg_dsn) as conn:
            row = conn.execute(_VERIFY_DB_STATE_SQL_PSYCOPG, (run_id, run_id)).fetchone()
            if row is not None:
                raw_json = row[0]
    else:
        psql_bin = _find_psql_executable()
        if psql_bin is None:
            raise RuntimeError(
                "Neither Python package `psycopg` nor CLI `psql` is available to verify "
                "PostGIS database state."
            )
        proc = subprocess.run(
            [
                psql_bin,
                pg_dsn,
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                f"run_id={run_id}",
                "-At",
            ],
            input=_VERIFY_DB_STATE_SQL_PSQL,
            check=True,
            capture_output=True,
            text=True,
        )
        raw_json = proc.stdout.strip()

    if not raw_json:
        raise AssertionError("PostGIS state verification query returned no rows.")
    return json.loads(raw_json) if isinstance(raw_json, str) else raw_json


def _get_check(
    checks: list[dict[str, Any]],
    dataset: str,
    check_name: str,
) -> dict[str, Any]:
    matches = [
        chk
        for chk in checks
        if chk.get("dataset") == dataset and chk.get("check_name") == check_name
    ]
    if not matches:
        available = [(chk.get("dataset"), chk.get("check_name")) for chk in checks]
        raise AssertionError(
            f"Missing DQ check ({dataset!r}, {check_name!r}); available: {available}"
        )
    return matches[0]


class TestPostgisSafetyGate(unittest.TestCase):
    def test_rejects_production_vicgis_dsn(self) -> None:
        for dsn in (
            "postgresql://gis:gis@localhost:5432/vicgis",
            "postgres://gis:gis@127.0.0.1:5432/VICGIS",
            "host=localhost port=5432 dbname=vicgis user=gis",
        ):
            with self.subTest(dsn=dsn):
                with self.assertRaises(ValueError):
                    _validate_test_dsn(dsn)

    def test_rejects_non_test_suffix_dsn(self) -> None:
        for dsn in (
            "postgresql://gis:gis@localhost:5432/postgres",
            "postgresql://gis:gis@localhost:5432/vicgis_prod",
            "postgresql://gis:gis@localhost:5432/_test",
        ):
            with self.subTest(dsn=dsn):
                with self.assertRaises(ValueError):
                    _validate_test_dsn(dsn)

    def test_rejects_ambiguous_or_overridden_dsns(self) -> None:
        for dsn in (
            "postgresql://gis:gis@localhost:5432/vicgis_test?dbname=vicgis",
            "postgresql://localhost/vicgis_test?dbname=vicgis",
            "postgresql://gis:gis@localhost:5432/vicgis_test?dbname=vicgis_test&dbname=vicgis",
            "postgresql://gis:gis@localhost:5432/vicgis_test?sslmode=disable",
            "postgresql://gis:gis@localhost:5432/vicgis_test#frag",
            "postgresql://gis:gis@localhost:5432/vicgis_test/extra",
            "postgresql://gis:gis@localhost:5432/vicgis%5Ftest",
            "host=localhost port=5432 dbname=vicgis_test dbname=vicgis user=gis",
            "PG:dbname=vicgis_test host=localhost",
        ):
            with self.subTest(dsn=dsn):
                with self.assertRaises(ValueError):
                    _validate_test_dsn(dsn)

    def test_accepts_isolated_test_dsn(self) -> None:
        self.assertEqual(
            _validate_test_dsn("postgresql://gis:gis@localhost:5432/vicgis_test"),
            "vicgis_test",
        )
        self.assertEqual(
            _validate_test_dsn("postgres://gis:gis@127.0.0.1:5432/solar_ci_test"),
            "solar_ci_test",
        )

    def test_missing_dsn_behavior_in_local_vs_required_ci(self) -> None:
        self.assertIsNone(_resolve_test_dsn({}))
        self.assertIsNone(_resolve_test_dsn({ENV_CI: "true"}))
        with self.assertRaises(RuntimeError):
            _resolve_test_dsn({ENV_CI: "true", ENV_REQUIRE_POSTGIS: "true"})
        with self.assertRaises(RuntimeError):
            _resolve_test_dsn({ENV_CI: "1", ENV_REQUIRE_POSTGIS: "1"})


class TestPostgisEndToEndIntegration(unittest.TestCase):
    pg_dsn: str

    def setUp(self) -> None:
        try:
            resolved = _resolve_test_dsn(os.environ)
        except (RuntimeError, ValueError) as exc:
            self.fail(str(exc))

        if resolved is None:
            self.skipTest(
                f"{ENV_TEST_DSN} is not set; skipping isolated live PostGIS integration test."
            )
        self.pg_dsn = resolved

    def test_full_postgis_pipeline_and_dq_governance(self) -> None:
        bowtie = _bowtie_7844(250100, 5930100, 250500, 5930600)
        self.assertFalse(
            _is_geom_valid_quiet(bowtie),
            "Synthetic LSIO1 bowtie input must start OGC-invalid",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg = _create_raw_gpkg(
                tmp / "synthetic_zones.gpkg",
                "planning_zones",
                [
                    {
                        "pfi": 1001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "zone_description": "FARMING ZONE - SCHEDULE 1",
                        "geom": _rect_7844(250000, 5930000, 250600, 5931000),  # 60 ha
                    },
                    {
                        "pfi": 1002,
                        "scheme_code": "ZN",
                        "zone_code": "FZ2",
                        "zone_description": "FARMING ZONE - SCHEDULE 2",
                        "geom": _rect_7844(250600, 5930000, 251200, 5931000),  # 60 ha adjacent
                    },
                    {
                        "pfi": 1003,
                        "scheme_code": "ZN",
                        "zone_code": "RCZ1",
                        "zone_description": "RURAL CONSERVATION ZONE",
                        "geom": _rect_7844(251200, 5930000, 252000, 5931000),  # 80 ha excluded
                    },
                ],
            )
            overlays_gpkg = _create_raw_gpkg(
                tmp / "synthetic_overlays.gpkg",
                "planning_overlays",
                [
                    {
                        "pfi": 9001,
                        "scheme_code": "LSIO",
                        "zone_code": "LSIO1",
                        "zone_description": "LAND SUBJECT TO INUNDATION OVERLAY",
                        "geom": bowtie,  # ~10 ha hard-exclusion bowtie overlapping FZ1
                    },
                    {
                        "pfi": 9002,
                        "scheme_code": "RO",
                        "zone_code": "RO",
                        "zone_description": "RESTRUCTURE OVERLAY",
                        "geom": _rect_7844(250700, 5930200, 251100, 5930800),  # 24 ha soft overlay
                    },
                ],
            )
            dq_json_path = tmp / "dq_report_postgis_test.json"

            # 1. Load raw GeoPackages (also applies sql/00_init_schemas.sql)
            load_res = _run_pipeline_script(
                LOADER_SCRIPT,
                [
                    "--zones-gpkg",
                    str(zones_gpkg),
                    "--overlays-gpkg",
                    str(overlays_gpkg),
                    "--pg-dsn",
                    self.pg_dsn,
                ],
            )
            self.assertEqual(
                load_res.returncode,
                0,
                f"load_postgis.py failed:\nSTDOUT:\n{load_res.stdout}\nSTDERR:\n{load_res.stderr}",
            )

            # 2. Execute PostGIS suitability SQL
            suit_res = _run_pipeline_script(
                SUITABILITY_SCRIPT,
                [
                    "--mode",
                    "postgis",
                    "--pg-dsn",
                    self.pg_dsn,
                ],
            )
            self.assertEqual(
                suit_res.returncode,
                0,
                f"suitability.py --mode postgis failed:\n"
                f"STDOUT:\n{suit_res.stdout}\nSTDERR:\n{suit_res.stderr}",
            )

            # 3. Execute PostGIS DQ suite in --strict mode into a temporary JSON path
            dq_res = _run_pipeline_script(
                RUN_DQ_SCRIPT,
                [
                    "--mode",
                    "postgis",
                    "--strict",
                    "--pg-dsn",
                    self.pg_dsn,
                    "--out-json",
                    str(dq_json_path),
                ],
            )
            self.assertEqual(
                dq_res.returncode,
                0,
                f"run_dq.py --mode postgis --strict failed:\n"
                f"STDOUT:\n{dq_res.stdout}\nSTDERR:\n{dq_res.stderr}",
            )
            self.assertTrue(dq_json_path.is_file(), f"Missing emitted DQ JSON at {dq_json_path}")

            # 4. Verify emitted DQ JSON report
            report = json.loads(dq_json_path.read_text(encoding="utf-8"))
            self.assertEqual(report["overall_status"], "PASS")
            self.assertEqual(int(report["critical_failures"]), 0)
            self.assertEqual(int(report["warnings"]), 1)
            self.assertEqual(report["target_env"], "postgis")

            checks = report["checks"]
            self.assertEqual(len(checks), 22)

            raw_ov_val = _get_check(checks, "raw.planning_overlays", "geometry_validity")
            self.assertEqual(raw_ov_val["severity"], "WARN")
            self.assertEqual(raw_ov_val["status"], "WARN")
            self.assertEqual(str(raw_ov_val["metric_value"]), "1")

            hard_excl_chk = _get_check(
                checks, "processed.candidate_solar_sites", "hard_exclusion_zero_intrusion"
            )
            self.assertEqual(hard_excl_chk["severity"], "CRITICAL")
            self.assertEqual(hard_excl_chk["status"], "PASS")

            # 5. Verify live PostGIS database state in processed.* and qa.*
            run_id = str(report["run_id"])
            db_state = _query_postgis_state(self.pg_dsn, run_id)
            self.assertEqual(int(db_state["site_count"]), 1)
            self.assertEqual(int(db_state["bad_srid_count"]), 0)
            self.assertIsNotNone(db_state["min_area_ha"])
            self.assertAlmostEqual(float(db_state["min_area_ha"]), 110.0, delta=0.5)
            self.assertTrue(db_state["has_ro_soft_overlay"])
            self.assertTrue(db_state["has_fz1_and_fz2"])
            self.assertEqual(int(db_state["repaired_overlay_count"]), 1)
            self.assertEqual(db_state["dq_run_status"], "PASS")
            self.assertEqual(int(db_state["dq_check_count"]), 22)

            # 6. Verify FastAPI /dq/latest serves the generated PostGIS DQ JSON cleanly
            if HAS_FASTAPI_DEPS:
                api_app = create_app(
                    sites_gpkg=tmp / "unused_sites.gpkg",
                    dq_json=dq_json_path,
                )
                with TestClient(api_app) as client:
                    api_resp = client.get("/dq/latest")
                    self.assertEqual(api_resp.status_code, 200)
                    api_body = api_resp.json()
                    self.assertEqual(api_body["run_id"], run_id)
                    self.assertEqual(api_body["target_env"], "postgis")
                    self.assertEqual(api_body["overall_status"], "PASS")
                    self.assertEqual(api_body["critical_failures"], 0)
                    self.assertEqual(api_body["warnings"], 1)
                    self.assertEqual(api_body["total_checks"], 22)
                    self.assertEqual(api_body["returned_checks"], 22)

                    warn_resp = client.get("/dq/latest", params={"status": "WARN"})
                    self.assertEqual(warn_resp.status_code, 200)
                    warn_body = warn_resp.json()
                    self.assertEqual(warn_body["returned_checks"], 1)
                    self.assertEqual(
                        warn_body["checks"][0]["dataset"], "raw.planning_overlays"
                    )
                    self.assertEqual(
                        warn_body["checks"][0]["check_name"], "geometry_validity"
                    )


if __name__ == "__main__":
    unittest.main()
