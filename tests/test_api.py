"""Automated FastAPI contract, filtering, CRS-guard, failure-mode, and Bendigo parity tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from osgeo import ogr, osr

try:
    import httpx  # noqa: F401
    from fastapi.testclient import TestClient

    from src.api import (
        DEFAULT_DQ_JSON,
        DEFAULT_SITES_GPKG,
        ENV_DQ_JSON,
        ENV_SITES_GPKG,
        LAYER_CANDIDATE_SITES,
        app,
        create_app,
    )

    HAS_FASTAPI_DEPS = True
except ImportError:  # pragma: no cover - exercised under zero-venv unittest discovery
    HAS_FASTAPI_DEPS = False
    _REPO_ROOT = Path(__file__).resolve().parent.parent
    DEFAULT_SITES_GPKG = _REPO_ROOT / "data" / "processed" / "bendigo_phase1_outputs.gpkg"
    DEFAULT_DQ_JSON = _REPO_ROOT / "data" / "processed" / "dq_report_phase1.json"

ogr.UseExceptions()
osr.UseExceptions()

CANDIDATE_LAYER = "candidate_solar_sites"
SKIP_REASON = "fastapi/httpx not installed in this Python interpreter"
REAL_BENDIGO_SKIP_REASON = "FastAPI dependencies or real Bendigo processed artifacts not present"

CUSTOM_NON_EPSG_WKT = (
    'PROJCS["Custom_Vic_Albers",'
    'GEOGCS["Custom_Geog",'
    'DATUM["Custom_Datum",SPHEROID["Custom_Ellipsoid",6378137.0,298.257222101]],'
    'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],'
    'PROJECTION["Albers_Conic_Equal_Area"],'
    'PARAMETER["false_easting",0.0],'
    'PARAMETER["false_northing",0.0],'
    'PARAMETER["longitude_of_center",145.0],'
    'PARAMETER["standard_parallel_1",-36.0],'
    'PARAMETER["standard_parallel_2",-38.0],'
    'PARAMETER["latitude_of_center",-37.0],'
    'UNIT["Meter",1.0]]'
)

DEFAULT_SYNTHETIC_ROWS: list[dict[str, Any]] = [
    {
        "site_id": 10,
        "source_zone_pfis": "1001,1002",
        "source_zone_codes": "FZ1,FZ2",
        "lga": "GREATER BENDIGO",
        "area_ha": 120.0,
        "perimeter_m": 4400.0,
        "compactness_pp": 0.78,
        "soft_overlay_codes": "RO",
        "soft_overlay_overlap_ha": 12.5,
        "centroid_lon": 144.30,
        "centroid_lat": -36.70,
        "created_at": "2026-12-14T00:00:00Z",
    },
    {
        "site_id": 3,
        "source_zone_pfis": "1003",
        "source_zone_codes": "FZ1",
        "lga": "GREATER BENDIGO",
        "area_ha": 120.0,
        "perimeter_m": 4500.0,
        "compactness_pp": 0.74,
        "soft_overlay_codes": "",
        "soft_overlay_overlap_ha": 0.0,
        "centroid_lon": 144.35,
        "centroid_lat": -36.72,
        "created_at": "2026-12-14T00:00:00Z",
    },
]

SYNTHETIC_SUITE_ROWS: list[dict[str, Any]] = [
    {
        "site_id": 101,
        "source_zone_pfis": "4001",
        "source_zone_codes": "FZ1",
        "lga": "GREATER BENDIGO",
        "area_ha": 850.5,
        "perimeter_m": 17500.0,
        "compactness_pp": 0.35,
        "soft_overlay_codes": "RO",
        "soft_overlay_overlap_ha": 45.25,
        "centroid_lon": 144.22,
        "centroid_lat": -36.68,
        "created_at": "2026-12-15T00:00:00Z",
    },
    {
        "site_id": 102,
        "source_zone_pfis": "4002,4003",
        "source_zone_codes": "FZ1,FZ2",
        "lga": "GREATER BENDIGO",
        "area_ha": 420.0,
        "perimeter_m": 8560.0,
        "compactness_pp": 0.72,
        "soft_overlay_codes": "DDO,RO",
        "soft_overlay_overlap_ha": 80.0,
        "centroid_lon": 144.28,
        "centroid_lat": -36.69,
        "created_at": "2026-12-15T00:00:00Z",
    },
    {
        "site_id": 105,
        "source_zone_pfis": "4004",
        "source_zone_codes": "FZ1",
        "lga": "GREATER BENDIGO",
        "area_ha": 250.0,
        "perimeter_m": 7175.0,
        "compactness_pp": 0.61,
        "soft_overlay_codes": "",
        "soft_overlay_overlap_ha": 0.0,
        "centroid_lon": 144.32,
        "centroid_lat": -36.71,
        "created_at": "2026-12-15T00:00:00Z",
    },
    {
        "site_id": 103,
        "source_zone_pfis": "4005,4006",
        "source_zone_codes": "FZ2,FZ3",
        "lga": "GREATER BENDIGO",
        "area_ha": 250.0,
        "perimeter_m": 7555.0,
        "compactness_pp": 0.55,
        "soft_overlay_codes": "",
        "soft_overlay_overlap_ha": 0.0,
        "centroid_lon": 144.36,
        "centroid_lat": -36.73,
        "created_at": "2026-12-15T00:00:00Z",
    },
    {
        "site_id": 104,
        "source_zone_pfis": "4007",
        "source_zone_codes": "FZ1",
        "lga": "GREATER BENDIGO",
        "area_ha": 140.25,
        "perimeter_m": 6480.0,
        "compactness_pp": 0.42,
        "soft_overlay_codes": "SCO",
        "soft_overlay_overlap_ha": 15.0,
        "centroid_lon": 144.40,
        "centroid_lat": -36.75,
        "created_at": "2026-12-15T00:00:00Z",
    },
    {
        "site_id": 106,
        "source_zone_pfis": "4008",
        "source_zone_codes": "FZ1",
        "lga": "GREATER BENDIGO",
        "area_ha": 62.5,
        "perimeter_m": 3115.0,
        "compactness_pp": 0.81,
        "soft_overlay_codes": "",
        "soft_overlay_overlap_ha": 0.0,
        "centroid_lon": 144.44,
        "centroid_lat": -36.77,
        "created_at": "2026-12-15T00:00:00Z",
    },
]

SYNTHETIC_DQ_REPORT: dict[str, Any] = {
    "run_id": "dq_20261215T000000Z_abc123",
    "run_ts": "2026-12-15T00:00:00Z",
    "target_env": "local_gpkg",
    "overall_status": "PASS",
    "critical_failures": 0,
    "warnings": 1,
    "checks": [
        {
            "dataset": "raw.planning_zones",
            "check_name": "srid_consistency",
            "severity": "CRITICAL",
            "status": "PASS",
            "metric_value": "3/3 (100.00%)",
            "threshold": "100% rows ST_SRID = 7844 (non-empty)",
            "details": "Layer SRS=EPSG:7844; rows with non-7844 or NULL geom SRID: 0",
        },
        {
            "dataset": "raw.planning_zones",
            "check_name": "freshness_provenance",
            "severity": "INFO",
            "status": "INFO",
            "metric_value": (
                "gaz_begin=[2025-01-15, 2025-01-15], max_ufi_created=2026-11-01T00:00:00Z"
            ),
            "threshold": "Informational",
            "details": "Total rows: 3; max_pfi_created=2026-01-01T00:00:00Z",
        },
        {
            "dataset": "raw.planning_overlays",
            "check_name": "geometry_validity",
            "severity": "WARN",
            "status": "WARN",
            "metric_value": "1",
            "threshold": "0 invalid geometries (WARN; repaired in processed)",
            "details": "Invalid raw overlay PFIs (repaired downstream): 9001 (LSIO1)",
        },
        {
            "dataset": "raw.planning_overlays",
            "check_name": "gaz_begin_date_completeness",
            "severity": "WARN",
            "status": "PASS",
            "metric_value": "0.00% (0/2)",
            "threshold": "Null rate <= 60.00%",
            "details": "NULL gaz_begin_date count: 0 of 2",
        },
        {
            "dataset": "raw.planning_overlays",
            "check_name": "multilayer_overlap_profile",
            "severity": "INFO",
            "status": "INFO",
            "metric_value": "1 pairs (2.50 ha)",
            "threshold": "Informational (multi-layer overlay overlap expected)",
            "details": "Legitimate pairwise overlay intersections > 1.0 m2 in EPSG:7855.",
        },
        {
            "dataset": "processed.candidate_solar_sites",
            "check_name": "hard_exclusion_zero_intrusion",
            "severity": "CRITICAL",
            "status": "PASS",
            "metric_value": "0 intrusions (0.00 m2)",
            "threshold": "0 intersections > 1.0 m2 in EPSG:7855",
            "details": "0 hard-exclusion overlay intrusions > 1.0 m2.",
        },
    ],
}


def _create_synthetic_sites_gpkg(
    path: Path,
    *,
    epsg: int | None = 7844,
    custom_wkt: str | None = None,
    layer_name: str = CANDIDATE_LAYER,
    rows: list[dict[str, Any]] | None = None,
    omit_fields: set[str] | None = None,
) -> Path:
    """Create a synthetic candidate solar sites GeoPackage with controlled CRS and schema."""
    srs: osr.SpatialReference | None = None
    if custom_wkt is not None:
        srs = osr.SpatialReference()
        srs.ImportFromWkt(custom_wkt)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    elif epsg is not None:
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    driver = ogr.GetDriverByName("GPKG")
    if path.exists():
        path.unlink()

    ds = driver.CreateDataSource(str(path))
    layer = None
    feat = None
    try:
        layer = ds.CreateLayer(layer_name, srs=srs, geom_type=ogr.wkbPolygon)
        excluded = omit_fields or set()
        field_specs = [
            (name, field_type)
            for name, field_type in [
                ("site_id", ogr.OFTInteger),
                ("source_zone_pfis", ogr.OFTString),
                ("source_zone_codes", ogr.OFTString),
                ("lga", ogr.OFTString),
                ("area_ha", ogr.OFTReal),
                ("perimeter_m", ogr.OFTReal),
                ("compactness_pp", ogr.OFTReal),
                ("soft_overlay_codes", ogr.OFTString),
                ("soft_overlay_overlap_ha", ogr.OFTReal),
                ("centroid_lon", ogr.OFTReal),
                ("centroid_lat", ogr.OFTReal),
                ("created_at", ogr.OFTString),
            ]
            if name not in excluded
        ]
        for name, field_type in field_specs:
            layer.CreateField(ogr.FieldDefn(name, field_type))

        feature_rows = DEFAULT_SYNTHETIC_ROWS if rows is None else rows
        for idx, row in enumerate(feature_rows):
            feat = ogr.Feature(layer.GetLayerDefn())
            for name, _ in field_specs:
                feat.SetField(name, row[name])
            offset = idx * 0.02
            wkt = (
                f"POLYGON (({144.2 + offset} -36.8, {144.21 + offset} -36.8, "
                f"{144.21 + offset} -36.79, {144.2 + offset} -36.79, {144.2 + offset} -36.8))"
            )
            feat.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
            layer.CreateFeature(feat)
            feat = None
    finally:
        feat = None
        layer = None
        ds = None
    return path


def _create_synthetic_dq_json(path: Path, payload: dict[str, Any] | None = None) -> Path:
    """Write a schema-valid synthetic DQ JSON report to disk."""
    data = SYNTHETIC_DQ_REPORT if payload is None else payload
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


class _SyntheticClientMixin:
    """Shared TestClient lifecycle bound to temporary synthetic Phase 1 artifacts."""

    _tmp_dir: tempfile.TemporaryDirectory[str]
    sites_gpkg: Path
    dq_json: Path
    client: TestClient

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()  # type: ignore[misc]
        cls._tmp_dir = tempfile.TemporaryDirectory()
        tmp_path = Path(cls._tmp_dir.name)
        cls.sites_gpkg = _create_synthetic_sites_gpkg(
            tmp_path / "synthetic_sites.gpkg",
            epsg=7844,
            rows=SYNTHETIC_SUITE_ROWS,
        )
        cls.dq_json = _create_synthetic_dq_json(tmp_path / "synthetic_dq.json")
        test_app = create_app(sites_gpkg=cls.sites_gpkg, dq_json=cls.dq_json)
        cls.client = TestClient(test_app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)
        cls._tmp_dir.cleanup()
        super().tearDownClass()  # type: ignore[misc]


@unittest.skipUnless(HAS_FASTAPI_DEPS, SKIP_REASON)
class TestHealthEndpoint(_SyntheticClientMixin, unittest.TestCase):
    def test_health_with_valid_synthetic_artifacts(self) -> None:
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {
                "status": "ok",
                "service": "vic-solar-siting-api",
                "crs_storage": "EPSG:7844",
                "crs_metric": "EPSG:7855",
                "sites_data_available": True,
                "dq_report_available": True,
            },
        )

    def test_health_with_missing_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            missing_app = create_app(
                sites_gpkg=tmp_path / "missing_sites.gpkg",
                dq_json=tmp_path / "missing_dq.json",
            )
            with TestClient(missing_app) as client:
                resp = client.get("/health")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["service"], "vic-solar-siting-api")
        self.assertEqual(body["crs_storage"], "EPSG:7844")
        self.assertEqual(body["crs_metric"], "EPSG:7855")
        self.assertFalse(body["sites_data_available"])
        self.assertFalse(body["dq_report_available"])

    def test_health_flags_wrong_crs_and_corrupt_dq_as_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            bad_gpkg = _create_synthetic_sites_gpkg(tmp_path / "bad_4326.gpkg", epsg=4326)
            corrupt_dq = tmp_path / "corrupt_dq.json"
            corrupt_dq.write_text("{invalid json", encoding="utf-8")

            broken_app = create_app(sites_gpkg=bad_gpkg, dq_json=corrupt_dq)
            with TestClient(broken_app) as client:
                resp = client.get("/health")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertFalse(body["sites_data_available"])
        self.assertFalse(body["dq_report_available"])


@unittest.skipUnless(HAS_FASTAPI_DEPS, SKIP_REASON)
class TestSitesEndpoints(_SyntheticClientMixin, unittest.TestCase):
    def test_list_sites_default_ordering_and_contract(self) -> None:
        resp = self.client.get("/sites")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()

        self.assertEqual(body["total_matching"], 6)
        self.assertEqual(body["returned"], 6)
        self.assertEqual(body["limit"], 20)
        self.assertEqual(body["offset"], 0)
        self.assertEqual(body["crs_storage"], "EPSG:7844")
        self.assertEqual(body["crs_metric"], "EPSG:7855")
        self.assertEqual(len(body["sites"]), 6)

        areas = [site["area_ha"] for site in body["sites"]]
        self.assertEqual(areas, sorted(areas, reverse=True))

        # 250.0 ha tie between site_id=105 and site_id=103 must resolve to 103 before 105.
        site_ids = [site["site_id"] for site in body["sites"]]
        self.assertEqual(site_ids, [101, 102, 103, 105, 104, 106])

        first = body["sites"][0]
        self.assertEqual(first["site_id"], 101)
        self.assertAlmostEqual(first["area_ha"], 850.5)
        self.assertAlmostEqual(first["compactness_pp"], 0.35)
        self.assertEqual(first["lga"], "GREATER BENDIGO")

    def test_list_sites_filter_soft_overlay_true_and_false(self) -> None:
        with_overlay = self.client.get("/sites", params={"has_soft_overlay": "true", "limit": 200})
        self.assertEqual(with_overlay.status_code, 200)
        body_true = with_overlay.json()
        self.assertEqual(body_true["total_matching"], 3)
        self.assertEqual(body_true["returned"], 3)
        self.assertEqual([site["site_id"] for site in body_true["sites"]], [101, 102, 104])
        self.assertTrue(all(site["has_soft_overlay"] is True for site in body_true["sites"]))
        self.assertTrue(all(len(site["soft_overlay_codes"]) > 0 for site in body_true["sites"]))

        without_overlay = self.client.get(
            "/sites", params={"has_soft_overlay": "false", "limit": 200}
        )
        self.assertEqual(without_overlay.status_code, 200)
        body_false = without_overlay.json()
        self.assertEqual(body_false["total_matching"], 3)
        self.assertEqual(body_false["returned"], 3)
        self.assertEqual([site["site_id"] for site in body_false["sites"]], [103, 105, 106])
        self.assertTrue(all(site["has_soft_overlay"] is False for site in body_false["sites"]))
        self.assertTrue(all(site["soft_overlay_codes"] == [] for site in body_false["sites"]))
        self.assertEqual(body_true["total_matching"] + body_false["total_matching"], 6)

    def test_list_sites_area_and_compactness_filters(self) -> None:
        resp_area = self.client.get(
            "/sites", params={"min_area_ha": 100.0, "max_area_ha": 500.0, "limit": 200}
        )
        self.assertEqual(resp_area.status_code, 200)
        body_area = resp_area.json()
        self.assertEqual(body_area["total_matching"], 4)
        self.assertEqual(body_area["returned"], 4)
        self.assertEqual([site["site_id"] for site in body_area["sites"]], [102, 103, 105, 104])
        self.assertTrue(
            all(100.0 <= site["area_ha"] <= 500.0 for site in body_area["sites"])
        )

        resp_compact = self.client.get(
            "/sites", params={"min_compactness": 0.5, "limit": 200}
        )
        self.assertEqual(resp_compact.status_code, 200)
        body_compact = resp_compact.json()
        self.assertEqual(body_compact["total_matching"], 4)
        self.assertEqual([site["site_id"] for site in body_compact["sites"]], [102, 103, 105, 106])
        self.assertTrue(all(site["compactness_pp"] >= 0.5 for site in body_compact["sites"]))

    def test_list_sites_pagination(self) -> None:
        combined = self.client.get("/sites", params={"limit": 4, "offset": 0}).json()
        page_1 = self.client.get("/sites", params={"limit": 2, "offset": 0}).json()
        page_2 = self.client.get("/sites", params={"limit": 2, "offset": 2}).json()

        self.assertEqual(page_1["returned"], 2)
        self.assertEqual(page_2["returned"], 2)
        self.assertEqual(page_1["sites"] + page_2["sites"], combined["sites"])

        tail = self.client.get("/sites", params={"limit": 3, "offset": 4}).json()
        self.assertEqual(tail["total_matching"], 6)
        self.assertEqual(tail["returned"], 2)
        self.assertEqual([site["site_id"] for site in tail["sites"]], [104, 106])

        past_end = self.client.get("/sites", params={"limit": 5, "offset": 10}).json()
        self.assertEqual(past_end["total_matching"], 6)
        self.assertEqual(past_end["returned"], 0)
        self.assertEqual(past_end["sites"], [])

    def test_list_sites_deterministic_tie_break_by_site_id_asc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            tie_gpkg = _create_synthetic_sites_gpkg(tmp_path / "tie_break.gpkg", epsg=7844)
            tie_dq = _create_synthetic_dq_json(tmp_path / "tie_dq.json")
            tie_app = create_app(sites_gpkg=tie_gpkg, dq_json=tie_dq)
            with TestClient(tie_app) as client:
                resp = client.get("/sites")

        self.assertEqual(resp.status_code, 200)
        ids = [site["site_id"] for site in resp.json()["sites"]]
        self.assertEqual(ids, [3, 10])

    def test_list_sites_invalid_query_params_return_422(self) -> None:
        invalid_cases: list[dict[str, Any]] = [
            {"min_area_ha": -1},
            {"min_area_ha": 500, "max_area_ha": 100},
            {"max_area_ha": 10},
            {"limit": 0},
            {"limit": 201},
            {"offset": -1},
            {"min_compactness": 1.5},
            {"min_compactness": -0.1},
            {"min_area_ha": "nan"},
            {"min_area_ha": "inf"},
            {"min_area_ha": "-inf"},
            {"max_area_ha": "nan"},
            {"max_area_ha": "inf"},
            {"max_area_ha": "-inf"},
            {"min_compactness": "nan"},
            {"min_compactness": "inf"},
            {"min_compactness": "-inf"},
        ]
        for params in invalid_cases:
            with self.subTest(params=params):
                resp = self.client.get("/sites", params=params)
                self.assertEqual(resp.status_code, 422)

    def test_get_site_by_id_happy_paths(self) -> None:
        resp_101 = self.client.get("/sites/101")
        self.assertEqual(resp_101.status_code, 200)
        site_101 = resp_101.json()
        self.assertEqual(site_101["site_id"], 101)
        self.assertEqual(site_101["source_zone_pfis"], [4001])
        self.assertEqual(site_101["source_zone_codes"], ["FZ1"])
        self.assertTrue(site_101["has_soft_overlay"])
        self.assertEqual(site_101["soft_overlay_codes"], ["RO"])

        resp_102 = self.client.get("/sites/102")
        self.assertEqual(resp_102.status_code, 200)
        site_102 = resp_102.json()
        self.assertIsInstance(site_102["source_zone_pfis"], list)
        self.assertTrue(all(isinstance(pfi, int) for pfi in site_102["source_zone_pfis"]))
        self.assertEqual(site_102["source_zone_pfis"], [4002, 4003])
        self.assertEqual(site_102["source_zone_codes"], ["FZ1", "FZ2"])
        self.assertTrue(site_102["has_soft_overlay"])
        self.assertEqual(site_102["soft_overlay_codes"], ["DDO", "RO"])

        resp_103 = self.client.get("/sites/103")
        self.assertEqual(resp_103.status_code, 200)
        site_103 = resp_103.json()
        self.assertEqual(site_103["source_zone_pfis"], [4005, 4006])
        self.assertEqual(site_103["source_zone_codes"], ["FZ2", "FZ3"])
        self.assertFalse(site_103["has_soft_overlay"])
        self.assertEqual(site_103["soft_overlay_codes"], [])

    def test_get_site_not_found_returns_404(self) -> None:
        resp = self.client.get("/sites/999999")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("999999", resp.json()["detail"])

    def test_get_site_invalid_path_param_returns_422(self) -> None:
        for raw_id in ("0", "-5", "abc"):
            with self.subTest(raw_id=raw_id):
                resp = self.client.get(f"/sites/{raw_id}")
                self.assertEqual(resp.status_code, 422)


@unittest.skipUnless(HAS_FASTAPI_DEPS, SKIP_REASON)
class TestDqLatestEndpoint(_SyntheticClientMixin, unittest.TestCase):
    def test_dq_latest_summary_and_checks(self) -> None:
        resp = self.client.get("/dq/latest")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()

        self.assertEqual(body["run_id"], SYNTHETIC_DQ_REPORT["run_id"])
        self.assertEqual(body["overall_status"], "PASS")
        self.assertEqual(body["critical_failures"], 0)
        self.assertEqual(body["warnings"], 1)
        self.assertEqual(body["total_checks"], 6)
        self.assertEqual(body["returned_checks"], 6)
        self.assertEqual(len(body["checks"]), 6)

    def test_dq_latest_filter_status_warn(self) -> None:
        resp = self.client.get("/dq/latest", params={"status": "WARN"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()

        self.assertEqual(body["overall_status"], "PASS")
        self.assertEqual(body["total_checks"], 6)
        self.assertEqual(body["returned_checks"], 1)
        self.assertEqual(len(body["checks"]), 1)
        warn_check = body["checks"][0]
        self.assertEqual(warn_check["dataset"], "raw.planning_overlays")
        self.assertEqual(warn_check["check_name"], "geometry_validity")
        self.assertEqual(warn_check["status"], "WARN")
        self.assertEqual(warn_check["severity"], "WARN")

    def test_dq_latest_filter_severity_critical(self) -> None:
        resp = self.client.get("/dq/latest", params={"severity": "CRITICAL"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()

        self.assertEqual(body["returned_checks"], 2)
        self.assertEqual(len(body["checks"]), 2)
        self.assertTrue(all(chk["severity"] == "CRITICAL" for chk in body["checks"]))

    def test_dq_latest_filter_severity_warn_and_status_info(self) -> None:
        warn_sev = self.client.get("/dq/latest", params={"severity": "WARN"}).json()
        self.assertEqual(warn_sev["returned_checks"], 2)
        self.assertEqual({chk["status"] for chk in warn_sev["checks"]}, {"PASS", "WARN"})

        info_resp = self.client.get("/dq/latest", params={"status": "INFO"}).json()
        self.assertEqual(info_resp["returned_checks"], 2)
        self.assertTrue(all(chk["severity"] == "INFO" for chk in info_resp["checks"]))

    def test_dq_latest_combined_filter_empty_result(self) -> None:
        resp = self.client.get("/dq/latest", params={"status": "FAIL", "severity": "CRITICAL"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["total_checks"], 6)
        self.assertEqual(body["returned_checks"], 0)
        self.assertEqual(body["checks"], [])

    def test_dq_latest_invalid_enum_returns_422(self) -> None:
        for params in ({"status": "UNKNOWN"}, {"severity": "HIGH"}):
            with self.subTest(params=params):
                resp = self.client.get("/dq/latest", params=params)
                self.assertEqual(resp.status_code, 422)


@unittest.skipUnless(HAS_FASTAPI_DEPS, SKIP_REASON)
class TestFailureModesAndCrsGuard(unittest.TestCase):
    _tmp_dir: tempfile.TemporaryDirectory[str]
    valid_sites_gpkg: Path
    valid_dq_json: Path

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._tmp_dir = tempfile.TemporaryDirectory()
        tmp_path = Path(cls._tmp_dir.name)
        cls.valid_sites_gpkg = _create_synthetic_sites_gpkg(
            tmp_path / "valid_sites.gpkg", epsg=7844
        )
        cls.valid_dq_json = _create_synthetic_dq_json(tmp_path / "valid_dq.json")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp_dir.cleanup()
        super().tearDownClass()

    def test_missing_gpkg_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing_app = create_app(
                sites_gpkg=Path(tmp_dir) / "does_not_exist.gpkg",
                dq_json=self.valid_dq_json,
            )
            with TestClient(missing_app) as client:
                for endpoint in ("/sites", "/sites/1"):
                    with self.subTest(endpoint=endpoint):
                        resp = client.get(endpoint)
                        self.assertEqual(resp.status_code, 503)
                        self.assertNotIn("Traceback", resp.text)

    def test_corrupt_gpkg_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            corrupt_gpkg = Path(tmp_dir) / "corrupt.gpkg"
            corrupt_gpkg.write_text("this is not a geopackage", encoding="utf-8")

            corrupt_app = create_app(sites_gpkg=corrupt_gpkg, dq_json=self.valid_dq_json)
            with TestClient(corrupt_app) as client:
                resp = client.get("/sites")
                self.assertEqual(resp.status_code, 503)
                self.assertNotIn("Traceback", resp.text)

    def test_missing_expected_layer_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            wrong_layer_gpkg = _create_synthetic_sites_gpkg(
                Path(tmp_dir) / "wrong_layer.gpkg",
                epsg=7844,
                layer_name="other_layer",
            )
            wrong_layer_app = create_app(
                sites_gpkg=wrong_layer_gpkg, dq_json=self.valid_dq_json
            )
            with TestClient(wrong_layer_app) as client:
                resp = client.get("/sites")
                self.assertEqual(resp.status_code, 503)
                self.assertIn(LAYER_CANDIDATE_SITES, resp.json()["detail"])

    def test_wrong_crs_4326_gpkg_rejected_with_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_crs_gpkg = _create_synthetic_sites_gpkg(
                Path(tmp_dir) / "wrong_4326.gpkg", epsg=4326
            )
            bad_crs_app = create_app(sites_gpkg=bad_crs_gpkg, dq_json=self.valid_dq_json)
            with TestClient(bad_crs_app) as client:
                for endpoint in ("/sites", "/sites/10"):
                    with self.subTest(endpoint=endpoint):
                        resp = client.get(endpoint)
                        self.assertEqual(resp.status_code, 503)
                        detail = resp.json()["detail"]
                        self.assertIn("4326", detail)
                        self.assertIn("7844", detail)
                        self.assertNotIn("Traceback", resp.text)

    def test_missing_srs_gpkg_rejected_with_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            no_srs_gpkg = _create_synthetic_sites_gpkg(Path(tmp_dir) / "no_srs.gpkg", epsg=None)
            no_srs_app = create_app(sites_gpkg=no_srs_gpkg, dq_json=self.valid_dq_json)
            with TestClient(no_srs_app) as client:
                self.assertFalse(client.get("/health").json()["sites_data_available"])
                for endpoint in ("/sites", "/sites/10"):
                    with self.subTest(endpoint=endpoint):
                        resp = client.get(endpoint)
                        self.assertEqual(resp.status_code, 503)
                        self.assertIn("7844", resp.json()["detail"])
                        self.assertNotIn("Traceback", resp.text)

    def test_custom_non_epsg_wkt_crs_rejected_with_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            custom_crs_gpkg = _create_synthetic_sites_gpkg(
                Path(tmp_dir) / "custom_crs.gpkg",
                epsg=None,
                custom_wkt=CUSTOM_NON_EPSG_WKT,
            )
            custom_app = create_app(sites_gpkg=custom_crs_gpkg, dq_json=self.valid_dq_json)
            with TestClient(custom_app) as client:
                self.assertFalse(client.get("/health").json()["sites_data_available"])
                for endpoint in ("/sites", "/sites/10"):
                    with self.subTest(endpoint=endpoint):
                        resp = client.get(endpoint)
                        self.assertEqual(resp.status_code, 503)
                        detail = resp.json()["detail"]
                        self.assertIn("UNKNOWN", detail)
                        self.assertIn("7844", detail)
                        self.assertNotIn("Traceback", resp.text)

    def test_missing_required_attribute_column_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing_col_gpkg = _create_synthetic_sites_gpkg(
                Path(tmp_dir) / "missing_col.gpkg",
                epsg=7844,
                omit_fields={"compactness_pp"},
            )
            missing_col_app = create_app(
                sites_gpkg=missing_col_gpkg, dq_json=self.valid_dq_json
            )
            with TestClient(missing_col_app) as client:
                self.assertFalse(client.get("/health").json()["sites_data_available"])
                resp = client.get("/sites")
                self.assertEqual(resp.status_code, 503)
                self.assertIn("compactness_pp", resp.json()["detail"])
                self.assertNotIn("Traceback", resp.text)

    def test_non_finite_area_ha_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            for label, bad_val in (("inf", float("inf")), ("nan", float("nan"))):
                with self.subTest(area_ha=label):
                    bad_row = dict(DEFAULT_SYNTHETIC_ROWS[0])
                    bad_row["area_ha"] = bad_val
                    bad_gpkg = _create_synthetic_sites_gpkg(
                        Path(tmp_dir) / f"{label}_area.gpkg",
                        epsg=7844,
                        rows=[bad_row],
                    )
                    bad_app = create_app(sites_gpkg=bad_gpkg, dq_json=self.valid_dq_json)
                    with TestClient(bad_app) as client:
                        resp = client.get("/sites")
                        self.assertEqual(resp.status_code, 503)
                        self.assertNotIn("Traceback", resp.text)

    def test_malformed_pfi_value_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_row = dict(DEFAULT_SYNTHETIC_ROWS[0])
            bad_row["source_zone_pfis"] = "not_an_integer"
            bad_attr_gpkg = _create_synthetic_sites_gpkg(
                Path(tmp_dir) / "bad_attr.gpkg", epsg=7844, rows=[bad_row]
            )
            bad_attr_app = create_app(sites_gpkg=bad_attr_gpkg, dq_json=self.valid_dq_json)
            with TestClient(bad_attr_app) as client:
                resp = client.get("/sites")
                self.assertEqual(resp.status_code, 503)
                self.assertNotIn("Traceback", resp.text)

    def test_missing_dq_json_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing_dq_app = create_app(
                sites_gpkg=self.valid_sites_gpkg,
                dq_json=Path(tmp_dir) / "missing_dq.json",
            )
            with TestClient(missing_dq_app) as client:
                resp = client.get("/dq/latest")
                self.assertEqual(resp.status_code, 503)
                self.assertNotIn("Traceback", resp.text)

    def test_corrupt_dq_json_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            corrupt_dq = Path(tmp_dir) / "corrupt.json"
            corrupt_dq.write_text("{bad json", encoding="utf-8")

            corrupt_app = create_app(sites_gpkg=self.valid_sites_gpkg, dq_json=corrupt_dq)
            with TestClient(corrupt_app) as client:
                resp = client.get("/dq/latest")
                self.assertEqual(resp.status_code, 503)
                self.assertNotIn("Traceback", resp.text)

    def test_schema_invalid_dq_json_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            invalid_dq = Path(tmp_dir) / "invalid_schema.json"
            invalid_dq.write_text(
                json.dumps({"run_id": "bad_run", "overall_status": "MAYBE"}),
                encoding="utf-8",
            )

            invalid_app = create_app(sites_gpkg=self.valid_sites_gpkg, dq_json=invalid_dq)
            with TestClient(invalid_app) as client:
                resp = client.get("/dq/latest")
                self.assertEqual(resp.status_code, 503)
                self.assertNotIn("Traceback", resp.text)


@unittest.skipUnless(HAS_FASTAPI_DEPS, SKIP_REASON)
class TestAppFactoryAndOpenApiContract(unittest.TestCase):
    def test_env_vars_used_when_factory_args_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            custom_gpkg = _create_synthetic_sites_gpkg(tmp_path / "env_sites.gpkg", epsg=7844)
            missing_dq = tmp_path / "env_missing_dq.json"

            with mock.patch.dict(
                os.environ,
                {
                    ENV_SITES_GPKG: str(custom_gpkg),
                    ENV_DQ_JSON: str(missing_dq),
                },
            ):
                env_app = create_app()

            with TestClient(env_app) as client:
                health = client.get("/health").json()
                self.assertTrue(health["sites_data_available"])
                self.assertFalse(health["dq_report_available"])

                sites = client.get("/sites").json()
                self.assertEqual(sites["total_matching"], 2)

    def test_default_module_app_and_openapi_contract(self) -> None:
        with TestClient(app) as client:
            resp = client.get("/openapi.json")
            self.assertEqual(resp.status_code, 200)
            schema = resp.json()

        paths = schema["paths"]
        expected_paths = {"/health", "/sites", "/sites/{site_id}", "/dq/latest"}
        self.assertTrue(expected_paths.issubset(paths.keys()))
        for path_key in expected_paths:
            self.assertIn("get", paths[path_key])


@unittest.skipUnless(
    HAS_FASTAPI_DEPS and DEFAULT_SITES_GPKG.is_file() and DEFAULT_DQ_JSON.is_file(),
    REAL_BENDIGO_SKIP_REASON,
)
class TestApiRealBendigoParity(unittest.TestCase):
    client: TestClient

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        test_app = create_app(sites_gpkg=DEFAULT_SITES_GPKG, dq_json=DEFAULT_DQ_JSON)
        cls.client = TestClient(test_app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)
        super().tearDownClass()

    def test_real_bendigo_health_artifacts_available(self) -> None:
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["sites_data_available"])
        self.assertTrue(body["dq_report_available"])

    def test_real_bendigo_sites_count_soft_overlay_split_and_details(self) -> None:
        resp = self.client.get("/sites")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["total_matching"], 112)
        self.assertEqual(body["returned"], 20)
        areas = [site["area_ha"] for site in body["sites"]]
        self.assertEqual(areas, sorted(areas, reverse=True))
        first = body["sites"][0]
        self.assertEqual(first["site_id"], 1)
        self.assertGreater(first["area_ha"], 8600.0)
        self.assertLess(first["compactness_pp"], 0.06)
        self.assertEqual(first["lga"], "GREATER BENDIGO")

        with_overlay = self.client.get(
            "/sites", params={"has_soft_overlay": "true", "limit": 200}
        ).json()
        without_overlay = self.client.get(
            "/sites", params={"has_soft_overlay": "false", "limit": 200}
        ).json()
        self.assertEqual(with_overlay["total_matching"], 21)
        self.assertEqual(without_overlay["total_matching"], 91)
        self.assertEqual(
            with_overlay["total_matching"] + without_overlay["total_matching"], 112
        )

        site_1 = self.client.get("/sites/1").json()
        self.assertEqual(site_1["source_zone_pfis"], [4265670])
        self.assertEqual(site_1["source_zone_codes"], ["FZ1"])
        self.assertTrue(site_1["has_soft_overlay"])
        self.assertEqual(site_1["soft_overlay_codes"], ["RO"])

        site_13 = self.client.get("/sites/13").json()
        self.assertEqual(site_13["source_zone_pfis"], [1800563, 4265665])
        self.assertEqual(site_13["source_zone_codes"], ["FZ1", "FZ2"])
        self.assertFalse(site_13["has_soft_overlay"])
        self.assertEqual(site_13["soft_overlay_codes"], [])

    def test_real_bendigo_dq_latest_22_checks_and_warn(self) -> None:
        resp = self.client.get("/dq/latest")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["overall_status"], "PASS")
        self.assertEqual(body["critical_failures"], 0)
        self.assertEqual(body["warnings"], 1)
        self.assertEqual(body["total_checks"], 22)
        self.assertEqual(body["returned_checks"], 22)

        warn_resp = self.client.get("/dq/latest", params={"status": "WARN"}).json()
        self.assertEqual(warn_resp["returned_checks"], 1)
        self.assertEqual(warn_resp["checks"][0]["dataset"], "raw.planning_overlays")
        self.assertEqual(warn_resp["checks"][0]["check_name"], "geometry_validity")


if __name__ == "__main__":
    unittest.main()
