"""Unit, contract, and local parity tests for GA Electricity Infrastructure ingestion."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from osgeo import ogr, osr

from src.fetch_grid import (
    DEFAULT_BENDIGO_EXTENT_7844,
    DEFAULT_RAW_DIR,
    DEFAULT_ZONES_GPKG,
    LAYERS,
    OUT_SR,
    buffer_extent_7844,
    build_ogr2ogr_postgis_command,
    compute_buffered_bbox_7844,
    dsn_to_libpq_dsn,
    dsn_to_ogr_pg_string,
    fetch_grid_layer_pages,
    mask_dsn,
    merge_pages_to_gpkg,
    parse_bbox,
    redact_command,
    validate_grid_gpkg,
)

ogr.UseExceptions()
osr.UseExceptions()

REPO_ROOT = Path(__file__).resolve().parent.parent
FETCH_GRID_SCRIPT = REPO_ROOT / "src" / "fetch_grid.py"
REAL_SUBS_GPKG = DEFAULT_RAW_DIR / "bendigo_grid_substations.gpkg"
REAL_LINES_GPKG = DEFAULT_RAW_DIR / "bendigo_grid_transmission_lines.gpkg"


def _make_srs(epsg: int) -> osr.SpatialReference:
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _create_synthetic_zones_gpkg(path: Path, epsg: int = OUT_SR) -> Path:
    driver = ogr.GetDriverByName("GPKG")
    if path.exists():
        path.unlink()
    ds = driver.CreateDataSource(str(path))
    layer = None
    try:
        layer = ds.CreateLayer("planning_zones", srs=_make_srs(epsg), geom_type=ogr.wkbMultiPolygon)
        layer.CreateField(ogr.FieldDefn("pfi", ogr.OFTInteger))
        feat = ogr.Feature(layer.GetLayerDefn())
        feat.SetField("pfi", 1)
        geom = ogr.CreateGeometryFromWkt(
            "MULTIPOLYGON (((144.20 -36.80, 144.30 -36.80, 144.30 -36.70, "
            "144.20 -36.70, 144.20 -36.80)))"
        )
        feat.SetGeometry(geom)
        layer.CreateFeature(feat)
    finally:
        layer = None
        ds = None
    return path


def _substation_esrijson_page(objectids: list[int], voltage_kv: int = 220) -> dict:
    return {
        "displayFieldName": "feature_name",
        "geometryType": "esriGeometryPoint",
        "spatialReference": {"wkid": 7844, "latestWkid": 7844},
        "fields": [
            {"name": "objectid", "type": "esriFieldTypeOID", "alias": "OBJECTID"},
            {"name": "feature_name", "type": "esriFieldTypeString", "alias": "Name", "length": 80},
            {"name": "status", "type": "esriFieldTypeString", "alias": "Status", "length": 40},
            {"name": "voltage_kv", "type": "esriFieldTypeSmallInteger", "alias": "Voltage kV"},
            {"name": "state", "type": "esriFieldTypeString", "alias": "State", "length": 10},
        ],
        "features": [
            {
                "attributes": {
                    "objectid": oid,
                    "feature_name": f"Substation_{oid}",
                    "status": "Operational",
                    "voltage_kv": voltage_kv,
                    "state": "VIC",
                },
                "geometry": {"x": 144.25 + 0.01 * idx, "y": -36.78 + 0.01 * idx},
            }
            for idx, oid in enumerate(objectids)
        ],
    }


def _line_esrijson_page(objectids: list[int]) -> dict:
    return {
        "displayFieldName": "feature_name",
        "geometryType": "esriGeometryPolyline",
        "spatialReference": {"wkid": 7844, "latestWkid": 7844},
        "fields": [
            {"name": "objectid", "type": "esriFieldTypeOID", "alias": "OBJECTID"},
            {"name": "feature_name", "type": "esriFieldTypeString", "alias": "Name", "length": 80},
            {"name": "status", "type": "esriFieldTypeString", "alias": "Status", "length": 40},
            {"name": "capacity_kv", "type": "esriFieldTypeSmallInteger", "alias": "Capacity kV"},
            {"name": "state", "type": "esriFieldTypeString", "alias": "State", "length": 10},
        ],
        "features": [
            {
                "attributes": {
                    "objectid": oid,
                    "feature_name": f"Line_{oid}",
                    "status": "Operational",
                    "capacity_kv": 220,
                    "state": "VIC",
                },
                "geometry": {
                    "paths": [
                        [
                            [144.20 + 0.01 * idx, -36.78],
                            [144.35 + 0.01 * idx, -36.72],
                        ]
                    ]
                },
            }
            for idx, oid in enumerate(objectids)
        ],
    }


class _FakeUrlopenResp:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeUrlopenResp:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestBboxAndHelpers(unittest.TestCase):
    def test_parse_bbox_valid_and_invalid(self) -> None:
        self.assertEqual(
            parse_bbox("143.4, -37.5, 145.5, -35.85"),
            (143.4, -37.5, 145.5, -35.85),
        )
        for bad in (
            "143.4,-37.5,145.5",
            "145.5,-37.5,143.4,-35.85",
            "143.4,-35.85,145.5,-37.5",
            "143.4,-95.0,145.5,-35.85",
            "143.4,-37.5,nan,-35.85",
            "143.4,-37.5,inf,-35.85",
            "abc,-37.5,145.5,-35.85",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_bbox(bad)

    def test_compute_buffered_bbox_7844_expands_metrically_and_guards_crs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_7844 = _create_synthetic_zones_gpkg(tmp / "zones_7844.gpkg", epsg=7844)
            bbox = compute_buffered_bbox_7844(zones_7844, buffer_km=50.0, metric_srid=7855)
            min_lon, min_lat, max_lon, max_lat = bbox
            self.assertLess(min_lon, 143.70)
            self.assertGreater(min_lon, 143.55)
            self.assertGreater(max_lon, 144.80)
            self.assertLess(max_lon, 144.95)
            self.assertLess(min_lat, -37.20)
            self.assertGreater(min_lat, -37.35)
            self.assertGreater(max_lat, -36.30)
            self.assertLess(max_lat, -36.15)

            zones_4326 = _create_synthetic_zones_gpkg(tmp / "zones_4326.gpkg", epsg=4326)
            with self.assertRaises(ValueError):
                compute_buffered_bbox_7844(zones_4326, buffer_km=50.0)

            with self.assertRaises(ValueError):
                compute_buffered_bbox_7844(zones_7844, buffer_km=-1.0)

            # Reject geographic CRSs (e.g., EPSG:7844 / EPSG:4326) as --metric-srid.
            for bad_srid in (7844, 4326):
                with self.subTest(bad_srid=bad_srid):
                    with self.assertRaises(ValueError):
                        compute_buffered_bbox_7844(zones_7844, buffer_km=50.0, metric_srid=bad_srid)
                    with self.assertRaises(ValueError):
                        buffer_extent_7844(
                            DEFAULT_BENDIGO_EXTENT_7844, buffer_km=50.0, metric_srid=bad_srid
                        )


class TestPaginationRetriesAndMerge(unittest.TestCase):
    def test_paginated_fetch_retries_caches_and_isolates_query_keys(self) -> None:
        spec = LAYERS["grid_substations"]
        bbox_a = (143.5, -37.4, 145.4, -35.9)
        bbox_b = (144.0, -37.0, 145.0, -36.0)
        calls: list[str] = []
        fail_once = {"triggered": False}

        def fake_urlopen(req: object, timeout: int = 90) -> _FakeUrlopenResp:
            url = getattr(req, "full_url", str(req))
            calls.append(url)
            if "returnCountOnly=true" in url:
                return _FakeUrlopenResp({"count": 3 if "143.500000" in url else 1})
            if "143.500000" in url and "resultOffset=0" in url:
                if not fail_once["triggered"]:
                    fail_once["triggered"] = True
                    raise urllib.error.HTTPError(
                        url, 503, "Service Unavailable", hdrs=None, fp=io.BytesIO(b"")
                    )
                return _FakeUrlopenResp(_substation_esrijson_page([10, 20]))
            if "143.500000" in url and "resultOffset=2" in url:
                return _FakeUrlopenResp(_substation_esrijson_page([30]))
            if "144.000000" in url and "resultOffset=0" in url:
                return _FakeUrlopenResp(_substation_esrijson_page([99]))
            raise AssertionError(f"Unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmpdir:
            pages_dir = Path(tmpdir) / "pages"
            with (
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
                mock.patch("time.sleep", return_value=None),
            ):
                res_a = fetch_grid_layer_pages(
                    spec=spec,
                    bbox=bbox_a,
                    out_dir=pages_dir,
                    region_slug="testreg",
                    page_size=2,
                    max_retries=3,
                )
                self.assertEqual(res_a.feature_count, 3)
                self.assertEqual(len(res_a.page_paths), 2)
                self.assertEqual(len(calls), 4)
                self.assertTrue(any("orderByFields=OBJECTID+ASC" in u for u in calls))
                self.assertTrue(any("outSR=7844" in u for u in calls))

                # Second run with identical query hits cache (count call only).
                calls.clear()
                res_cached = fetch_grid_layer_pages(
                    spec=spec,
                    bbox=bbox_a,
                    out_dir=pages_dir,
                    region_slug="testreg",
                    page_size=2,
                )
                self.assertEqual(res_cached.feature_count, 3)
                self.assertEqual(len(calls), 1)

                # Different bbox produces a distinct cache key and does NOT reuse bbox_a's pages.
                calls.clear()
                res_b = fetch_grid_layer_pages(
                    spec=spec,
                    bbox=bbox_b,
                    out_dir=pages_dir,
                    region_slug="testreg",
                    page_size=2,
                )
                self.assertEqual(res_b.feature_count, 1)
                self.assertNotEqual(res_a.query_hash, res_b.query_hash)
                self.assertEqual(len(res_b.page_paths), 1)
                self.assertEqual(len(calls), 2)

                # Plant a stale trailing page under bbox_a's hash; --force removes it.
                stale = pages_dir / f"testreg_grid_substations_{res_a.query_hash}_page_009.esrijson"
                stale.write_text(json.dumps(_substation_esrijson_page([999])), encoding="utf-8")
                res_forced = fetch_grid_layer_pages(
                    spec=spec,
                    bbox=bbox_a,
                    out_dir=pages_dir,
                    region_slug="testreg",
                    page_size=2,
                    force=True,
                )
                self.assertEqual(res_forced.feature_count, 3)
                self.assertFalse(stale.exists())

            # Merging res_b.page_paths merges ONLY bbox_b's 1 feature (never bbox_a's cached files).
            out_gpkg_b = Path(tmpdir) / "testreg_b.gpkg"
            merge_pages_to_gpkg(spec=spec, pages=res_b.page_paths, out_gpkg=out_gpkg_b)
            summary_b = validate_grid_gpkg(out_gpkg_b, spec)
            self.assertEqual(summary_b.feature_count, 1)

            # Merging res_a.page_paths merges all 3 features cleanly.
            out_gpkg_a = Path(tmpdir) / "testreg_a.gpkg"
            merge_pages_to_gpkg(spec=spec, pages=res_a.page_paths, out_gpkg=out_gpkg_a)
            summary_a = validate_grid_gpkg(out_gpkg_a, spec)
            self.assertEqual(summary_a.srid, 7844)
            self.assertEqual(summary_a.feature_count, 3)
            self.assertEqual(summary_a.null_or_empty_geom_count, 0)
            self.assertEqual(summary_a.invalid_geom_count, 0)
            self.assertEqual(summary_a.voltage_counts, {"220": 3})
            self.assertEqual(summary_a.status_counts, {"Operational": 3})

    def test_rejects_premature_empty_page_and_duplicate_objectids(self) -> None:
        spec = LAYERS["grid_substations"]
        bbox = (143.5, -37.4, 145.4, -35.9)

        def fake_premature_empty(req: object, timeout: int = 90) -> _FakeUrlopenResp:
            url = getattr(req, "full_url", str(req))
            if "returnCountOnly=true" in url:
                return _FakeUrlopenResp({"count": 3})
            if "resultOffset=0" in url:
                return _FakeUrlopenResp(_substation_esrijson_page([10, 20]))
            return _FakeUrlopenResp({"features": []})

        def fake_duplicate_oid(req: object, timeout: int = 90) -> _FakeUrlopenResp:
            url = getattr(req, "full_url", str(req))
            if "returnCountOnly=true" in url:
                return _FakeUrlopenResp({"count": 3})
            if "resultOffset=0" in url:
                return _FakeUrlopenResp(_substation_esrijson_page([10, 20]))
            return _FakeUrlopenResp(_substation_esrijson_page([20]))

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch("urllib.request.urlopen", side_effect=fake_premature_empty):
                with self.assertRaisesRegex(RuntimeError, "Incomplete download"):
                    fetch_grid_layer_pages(
                        spec=spec, bbox=bbox, out_dir=Path(tmpdir) / "p1", page_size=2
                    )

            with mock.patch("urllib.request.urlopen", side_effect=fake_duplicate_oid):
                with self.assertRaisesRegex(RuntimeError, "Duplicate OBJECTID 20"):
                    fetch_grid_layer_pages(
                        spec=spec, bbox=bbox, out_dir=Path(tmpdir) / "p2", page_size=2
                    )

    def test_merge_and_validate_transmission_lines_esrijson(self) -> None:
        spec = LAYERS["grid_transmission_lines"]
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            page = tmp / "syn_lines_page_000.esrijson"
            page.write_text(json.dumps(_line_esrijson_page([101, 102])), encoding="utf-8")
            out_gpkg = tmp / "syn_grid_transmission_lines.gpkg"
            merge_pages_to_gpkg(spec=spec, pages=[page], out_gpkg=out_gpkg)
            summary = validate_grid_gpkg(out_gpkg, spec)
            self.assertEqual(summary.srid, 7844)
            self.assertEqual(summary.feature_count, 2)
            self.assertEqual(summary.null_or_empty_geom_count, 0)
            self.assertEqual(summary.invalid_geom_count, 0)
            self.assertEqual(summary.voltage_field, "capacity_kv")
            self.assertEqual(summary.voltage_counts, {"220": 2})

    def test_merge_preserves_existing_gpkg_when_conversion_or_validation_fails(self) -> None:
        spec = LAYERS["grid_substations"]
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            good_page = tmp / "good_page_000.esrijson"
            good_page.write_text(json.dumps(_substation_esrijson_page([1, 2])), encoding="utf-8")
            out_gpkg = tmp / "bendigo_grid_substations.gpkg"

            # First create a valid existing GeoPackage and capture its exact bytes.
            merge_pages_to_gpkg(spec=spec, pages=[good_page], out_gpkg=out_gpkg)
            original_bytes = out_gpkg.read_bytes()

            # Simulate an ogr2ogr failure using a corrupt page file.
            corrupt_page = tmp / "corrupt_page_000.esrijson"
            corrupt_page.write_text("{not valid esrijson", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                merge_pages_to_gpkg(spec=spec, pages=[corrupt_page], out_gpkg=out_gpkg)

            self.assertTrue(out_gpkg.is_file())
            self.assertEqual(out_gpkg.read_bytes(), original_bytes)

            # Simulate a post-merge validation failure (null geometry) and verify preservation.
            null_geom_payload = _substation_esrijson_page([99])
            null_geom_payload["features"][0]["geometry"] = None
            null_geom_page = tmp / "null_geom_page_000.esrijson"
            null_geom_page.write_text(json.dumps(null_geom_payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                merge_pages_to_gpkg(spec=spec, pages=[null_geom_page], out_gpkg=out_gpkg)

            # Original GeoPackage must still exist untouched, with no leftover temp dirs/files.
            self.assertTrue(out_gpkg.is_file())
            self.assertEqual(out_gpkg.read_bytes(), original_bytes)
            leftovers = [p.name for p in tmp.iterdir() if ".tmp." in p.name]
            self.assertEqual(leftovers, [])

    def test_cache_ttl_expiration_and_zero_ttl_refresh_same_count_updates(self) -> None:
        spec = LAYERS["grid_substations"]
        bbox = (143.5, -37.4, 145.4, -35.9)
        state = {"voltage": 66}
        calls: list[str] = []

        def fake_urlopen(req: object, timeout: int = 90) -> _FakeUrlopenResp:
            url = getattr(req, "full_url", str(req))
            calls.append(url)
            if "returnCountOnly=true" in url:
                return _FakeUrlopenResp({"count": 3})
            if "resultOffset=0" in url:
                return _FakeUrlopenResp(
                    _substation_esrijson_page([10, 20], voltage_kv=state["voltage"])
                )
            return _FakeUrlopenResp(_substation_esrijson_page([30], voltage_kv=state["voltage"]))

        with tempfile.TemporaryDirectory() as tmpdir:
            pages_dir = Path(tmpdir) / "pages"
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res_initial = fetch_grid_layer_pages(
                    spec=spec, bbox=bbox, out_dir=pages_dir, page_size=2, cache_ttl_hours=24.0
                )
                self.assertEqual(len(res_initial.page_paths), 2)
                self.assertEqual(len(calls), 3)
                self.assertEqual(
                    json.loads(res_initial.page_paths[0].read_text(encoding="utf-8"))["features"][
                        0
                    ]["attributes"]["voltage_kv"],
                    66,
                )

                # Simulate upstream edit with identical total count (3) and only page 1 expired:
                # whole snapshot must refresh so page 0 and page 1 never mix snapshots.
                state["voltage"] = 220
                expired_ts = time.time() - 25 * 3600
                os.utime(res_initial.page_paths[1], (expired_ts, expired_ts))

                calls.clear()
                res_refreshed = fetch_grid_layer_pages(
                    spec=spec, bbox=bbox, out_dir=pages_dir, page_size=2, cache_ttl_hours=24.0
                )
                self.assertEqual(len(calls), 3)
                for p in res_refreshed.page_paths:
                    self.assertEqual(
                        json.loads(p.read_text(encoding="utf-8"))["features"][0]["attributes"][
                            "voltage_kv"
                        ],
                        220,
                    )

                # Explicit --cache-ttl-hours 0 always bypasses fresh cache even seconds later.
                state["voltage"] = 330
                calls.clear()
                res_zero_ttl = fetch_grid_layer_pages(
                    spec=spec, bbox=bbox, out_dir=pages_dir, page_size=2, cache_ttl_hours=0.0
                )
                self.assertEqual(len(calls), 3)
                self.assertEqual(
                    json.loads(res_zero_ttl.page_paths[0].read_text(encoding="utf-8"))[
                        "features"
                    ][0]["attributes"]["voltage_kv"],
                    330,
                )

                with self.assertRaises(ValueError):
                    fetch_grid_layer_pages(
                        spec=spec, bbox=bbox, out_dir=pages_dir, page_size=2, cache_ttl_hours=-1.0
                    )

    def test_interrupted_multipage_refresh_never_leaves_mixed_snapshot(self) -> None:
        spec = LAYERS["grid_substations"]
        bbox = (143.5, -37.4, 145.4, -35.9)
        state = {"voltage": 66, "fail_page_1": False}

        def fake_urlopen(req: object, timeout: int = 90) -> _FakeUrlopenResp:
            url = getattr(req, "full_url", str(req))
            if "returnCountOnly=true" in url:
                return _FakeUrlopenResp({"count": 3})
            if "resultOffset=0" in url:
                return _FakeUrlopenResp(
                    _substation_esrijson_page([10, 20], voltage_kv=state["voltage"])
                )
            if state["fail_page_1"]:
                raise urllib.error.URLError("simulated mid-refresh network drop")
            return _FakeUrlopenResp(_substation_esrijson_page([30], voltage_kv=state["voltage"]))

        with tempfile.TemporaryDirectory() as tmpdir:
            pages_dir = Path(tmpdir) / "pages"
            with (
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
                mock.patch("time.sleep", return_value=None),
            ):
                # 1. Initial coherent snapshot (all 66 kV).
                res_init = fetch_grid_layer_pages(
                    spec=spec, bbox=bbox, out_dir=pages_dir, page_size=2, max_retries=1
                )
                self.assertEqual(len(res_init.page_paths), 2)

                # 2. Start a forced refresh with updated attributes (220 kV), but fail on page 1.
                state["voltage"] = 220
                state["fail_page_1"] = True
                with self.assertRaises(urllib.error.URLError):
                    fetch_grid_layer_pages(
                        spec=spec,
                        bbox=bbox,
                        out_dir=pages_dir,
                        page_size=2,
                        max_retries=1,
                        force=True,
                    )

                # 3. Subsequent normal run must see the coherent unmixed 66 kV snapshot
                #    (never new page 0 + old page 1) and zero leftover staging directories.
                leftovers = [
                    p.name for p in pages_dir.iterdir() if p.name.startswith(".") or "tmp" in p.name
                ]
                self.assertEqual(leftovers, [])
                res_after_fail = fetch_grid_layer_pages(
                    spec=spec, bbox=bbox, out_dir=pages_dir, page_size=2, max_retries=1
                )
                voltages = [
                    json.loads(p.read_text(encoding="utf-8"))["features"][0]["attributes"][
                        "voltage_kv"
                    ]
                    for p in res_after_fail.page_paths
                ]
                self.assertEqual(voltages, [66, 66])

                # 4. Retrying forced refresh after network recovery publishes coherent 220 kV.
                state["fail_page_1"] = False
                res_retry = fetch_grid_layer_pages(
                    spec=spec,
                    bbox=bbox,
                    out_dir=pages_dir,
                    page_size=2,
                    max_retries=1,
                    force=True,
                )
                voltages_retry = [
                    json.loads(p.read_text(encoding="utf-8"))["features"][0]["attributes"][
                        "voltage_kv"
                    ]
                    for p in res_retry.page_paths
                ]
                self.assertEqual(voltages_retry, [220, 220])


class TestPostgisCommandAndCliDryRun(unittest.TestCase):
    def test_dsn_conversion_forwards_sslmode_handles_pg_prefix_and_redacts_spaces(self) -> None:
        uri_with_space_pw = "postgresql://gis:my%20secret%20pw@localhost:5432/vicgis?sslmode=require"
        ogr_pg = dsn_to_ogr_pg_string(uri_with_space_pw)
        self.assertIn("sslmode=require", ogr_pg)
        self.assertIn("password='my secret pw'", ogr_pg)

        # Redaction must hide the ENTIRE quoted password including spaces.
        redacted_pg = mask_dsn(ogr_pg)
        self.assertNotIn("my", redacted_pg)
        self.assertNotIn("secret", redacted_pg)
        self.assertNotIn("pw", redacted_pg)
        self.assertIn("password=***", redacted_pg)

        # Redaction must also hide libpq conninfo passwords with whitespace around '='.
        for conninfo in (
            "PG:dbname=test password = 'dummy secret'",
            "PG:dbname=test password = dummy_unquoted host=localhost",
            "PG:dbname=test PASSWORD = 'escaped\\' quote secret'",
        ):
            with self.subTest(conninfo=conninfo):
                masked_ci = mask_dsn(conninfo)
                self.assertNotIn("dummy", masked_ci)
                self.assertNotIn("secret", masked_ci)
                self.assertNotIn("unquoted", masked_ci)
                self.assertIn("***", masked_ci)

        # Redaction must also work on raw URI and stderr text containing both forms.
        self.assertEqual(
            mask_dsn(uri_with_space_pw),
            "postgresql://gis:***@localhost:5432/vicgis?sslmode=require",
        )
        self.assertEqual(
            dsn_to_libpq_dsn("PG:dbname=vicgis host=localhost user=gis password='my secret'"),
            "dbname=vicgis host=localhost user=gis password='my secret'",
        )

        cmd = build_ogr2ogr_postgis_command(
            gpkg_path=Path("/tmp/bendigo_grid_substations.gpkg"),
            spec=LAYERS["grid_substations"],
            pg_dsn=uri_with_space_pw,
        )
        redacted = " ".join(redact_command(cmd))
        self.assertNotIn("secret", redacted)
        self.assertIn("sslmode=require", redacted)
        for token in (
            "SCHEMA=raw",
            "FID=id",
            "GEOMETRY_NAME=geom",
            "LAUNDER=YES",
            "OVERWRITE=YES",
            "EPSG:7844",
            "-nlt POINT",
            "-overwrite",
        ):
            self.assertIn(token, redacted)

    def test_cli_dry_run_respects_custom_buffer_without_real_data_or_network(self) -> None:
        # Guard canonical fallback extent against accidental regressions (must cover southern Bendigo ~ -37.06).
        self.assertEqual(
            buffer_extent_7844(DEFAULT_BENDIGO_EXTENT_7844, buffer_km=50.0),
            (143.417075, -37.537628, 145.438476, -35.90238),
        )

        env = os.environ.copy()
        env.pop("VICGIS_DSN", None)
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_zones = Path(tmpdir) / "no_such_zones.gpkg"
            res_10 = subprocess.run(
                [
                    sys.executable,
                    str(FETCH_GRID_SCRIPT),
                    "--zones-gpkg",
                    str(missing_zones),
                    "--buffer-km",
                    "10",
                    "--load-postgis",
                    "--pg-dsn",
                    "postgresql://gis:my%20secret@127.0.0.1:59999/vicgis?sslmode=disable",
                    "--dry-run",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            combined = f"{res_10.stdout}\n{res_10.stderr}"
            self.assertEqual(res_10.returncode, 0, f"--dry-run failed:\n{combined}")
            self.assertNotIn("secret", combined)
            self.assertIn("sslmode=disable", combined)
            self.assertIn("grid_substations", combined)
            self.assertIn("grid_transmission_lines", combined)
            self.assertIn("OVERWRITE=YES", combined)
            expected_10 = str(buffer_extent_7844(DEFAULT_BENDIGO_EXTENT_7844, buffer_km=10.0))
            self.assertIn(expected_10, combined)

            # Also verify PG: conninfo with spaces around '=' is redacted end-to-end in CLI dry-run.
            res_pg = subprocess.run(
                [
                    sys.executable,
                    str(FETCH_GRID_SCRIPT),
                    "--zones-gpkg",
                    str(missing_zones),
                    "--load-postgis",
                    "--pg-dsn",
                    "PG:dbname=test password = 'dummy secret'",
                    "--dry-run",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            combined_pg = f"{res_pg.stdout}\n{res_pg.stderr}"
            self.assertEqual(res_pg.returncode, 0, f"--dry-run PG: failed:\n{combined_pg}")
            self.assertNotIn("dummy", combined_pg)
            self.assertNotIn("secret", combined_pg)
            self.assertIn("(143.417075, -37.537628, 145.438476, -35.90238)", combined_pg)


@unittest.skipUnless(
    REAL_SUBS_GPKG.is_file() and REAL_LINES_GPKG.is_file(),
    "Real Bendigo GA grid GeoPackages not present",
)
class TestRealBendigoGridParity(unittest.TestCase):
    def test_real_bendigo_grid_gpkgs_are_valid_epsg_7844(self) -> None:
        if DEFAULT_ZONES_GPKG.is_file():
            self.assertEqual(
                buffer_extent_7844(DEFAULT_BENDIGO_EXTENT_7844, buffer_km=50.0),
                compute_buffered_bbox_7844(DEFAULT_ZONES_GPKG, buffer_km=50.0),
            )
        subs = validate_grid_gpkg(REAL_SUBS_GPKG, LAYERS["grid_substations"])
        self.assertEqual(subs.srid, 7844)
        self.assertGreaterEqual(subs.feature_count, 10)
        self.assertEqual(subs.null_or_empty_geom_count, 0)
        self.assertEqual(subs.invalid_geom_count, 0)
        self.assertIn("220", subs.voltage_counts)

        lines = validate_grid_gpkg(REAL_LINES_GPKG, LAYERS["grid_transmission_lines"])
        self.assertEqual(lines.srid, 7844)
        self.assertGreaterEqual(lines.feature_count, 20)
        self.assertEqual(lines.null_or_empty_geom_count, 0)
        self.assertEqual(lines.invalid_geom_count, 0)
        self.assertIn("220", lines.voltage_counts)


if __name__ == "__main__":
    unittest.main()
