"""Black-box acceptance and regression tests for Milestone 3 (Data Quality & Governance)."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from osgeo import ogr, osr

ogr.UseExceptions()
osr.UseExceptions()

REPO_ROOT = Path(__file__).resolve().parent.parent
DQ_SQL_PATH = REPO_ROOT / "sql" / "03_dq_checks.sql"
RUN_DQ_SCRIPT = REPO_ROOT / "src" / "run_dq.py"
SUITABILITY_SCRIPT = REPO_ROOT / "src" / "suitability.py"
ZONES_GPKG = REPO_ROOT / "data" / "raw" / "bendigo_planning_zones.gpkg"
OVERLAYS_GPKG = REPO_ROOT / "data" / "raw" / "bendigo_planning_overlays.gpkg"

REQUIRED_DATASETS = (
    "raw.planning_zones",
    "raw.planning_overlays",
    "processed.planning_zones_clean",
    "processed.planning_overlays_clean",
    "processed.candidate_solar_sites",
)

REQUIRED_CHECK_NAMES = (
    "srid_consistency",
    "null_or_empty_geom",
    "geometry_validity",
    "required_attribute_completeness",
    "gaz_begin_date_completeness",
    "unique_pfi_integrity",
    "freshness_provenance",
    "planar_partition_no_overlap",
    "multilayer_overlap_profile",
    "processed_validity_and_srid",
    "min_area_threshold",
    "no_candidate_self_overlap",
    "hard_exclusion_zero_intrusion",
)


def _normalize_sql(sql_text: str) -> str:
    """Strip SQL comments and collapse whitespace for case-insensitive contract checks."""
    no_line_comments = re.sub(r"--[^\n]*", " ", sql_text)
    no_block_comments = re.sub(r"/\*.*?\*/", " ", no_line_comments, flags=re.DOTALL)
    return re.sub(r"\s+", " ", no_block_comments).strip().lower()


def _strip_sql_literals(norm_sql: str) -> str:
    """Replace single-quoted SQL string literals so literal content does not skew paren checks."""
    return re.sub(r"'(?:''|[^'])*'", "''", norm_sql)


def _make_srs(epsg: int) -> osr.SpatialReference:
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


_SRS_7844 = _make_srs(7844)
_SRS_7855 = _make_srs(7855)
_TX_7855_TO_7844 = osr.CoordinateTransformation(_SRS_7855, _SRS_7844)
_TX_7844_TO_7855 = osr.CoordinateTransformation(_SRS_7844, _SRS_7855)


def _rect_poly_7844(xmin: float, ymin: float, xmax: float, ymax: float) -> ogr.Geometry:
    """Build a valid EPSG:7844 Polygon from an EPSG:7855 bounding box (meters)."""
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
    poly.Transform(_TX_7855_TO_7844)
    return poly


def _rect_7844(xmin: float, ymin: float, xmax: float, ymax: float) -> ogr.Geometry:
    """Build a valid EPSG:7844 MultiPolygon from an EPSG:7855 bounding box (meters)."""
    mp = ogr.Geometry(ogr.wkbMultiPolygon)
    mp.AddGeometry(_rect_poly_7844(xmin, ymin, xmax, ymax))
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


def _geom_area_ha_7855(geom_7844: ogr.Geometry) -> float:
    g = geom_7844.Clone()
    g.Transform(_TX_7844_TO_7855)
    return float(g.GetArea()) / 10000.0


def _geom_perim_m_7855(geom_7844: ogr.Geometry) -> float:
    g = geom_7844.Clone()
    g.Transform(_TX_7844_TO_7855)
    return float(g.Boundary().Length())


def _create_bool_field(name: str) -> ogr.FieldDefn:
    fld = ogr.FieldDefn(name, ogr.OFTInteger)
    fld.SetSubType(ogr.OFSTBoolean)
    return fld


def _create_raw_gpkg(
    path: Path,
    layer_name: str,
    features: list[dict[str, Any]],
    epsg: int = 7844,
) -> Path:
    """Create a GeoPackage matching the raw Vicmap planning layer schema."""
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
            gaz_date = row.get("gaz_begin_date", "2025-01-15T00:00:00Z")
            if gaz_date is not None:
                feat.SetField("gaz_begin_date", str(gaz_date))
            feat.SetField("pfi_created", str(row.get("pfi_created", "2026-01-01T00:00:00Z")))
            feat.SetField("ufi", int(row.get("ufi", idx * 10000 + int(row["pfi"]))))
            feat.SetField("ufi_created", str(row.get("ufi_created", "2026-11-01T00:00:00Z")))
            geom = row["geom"]
            if geom is not None:
                feat.SetField("Shape__Area", float(row.get("Shape__Area", geom.GetArea())))
                feat.SetField(
                    "Shape__Length",
                    float(row.get("Shape__Length", geom.Boundary().Length())),
                )
                feat.SetGeometry(geom)
            layer.CreateFeature(feat)
    finally:
        ds = None
    return path


def _create_processed_gpkg(
    path: Path,
    *,
    zones_clean: list[dict[str, Any]],
    overlays_clean: list[dict[str, Any]],
    candidate_sites: list[dict[str, Any]],
    epsg: int = 7844,
) -> Path:
    """Create a 3-layer GeoPackage matching `src/suitability.py` processed outputs."""
    srs = _make_srs(epsg)
    driver = ogr.GetDriverByName("GPKG")
    if path.exists():
        path.unlink()

    ds = driver.CreateDataSource(str(path))
    try:
        z_layer = ds.CreateLayer("planning_zones_clean", srs=srs, geom_type=ogr.wkbMultiPolygon)
        for fld in (
            ogr.FieldDefn("id", ogr.OFTInteger),
            ogr.FieldDefn("pfi", ogr.OFTInteger),
            ogr.FieldDefn("scheme_code", ogr.OFTString),
            ogr.FieldDefn("lga", ogr.OFTString),
            ogr.FieldDefn("zone_code", ogr.OFTString),
            ogr.FieldDefn("zone_description", ogr.OFTString),
            ogr.FieldDefn("gaz_begin_date", ogr.OFTString),
            ogr.FieldDefn("ufi_created", ogr.OFTString),
            _create_bool_field("was_repaired"),
            ogr.FieldDefn("area_ha", ogr.OFTReal),
        ):
            z_layer.CreateField(fld)
        z_defn = z_layer.GetLayerDefn()
        for idx, row in enumerate(zones_clean, start=1):
            feat = ogr.Feature(z_defn)
            geom = row["geom"]
            feat.SetField("id", int(row.get("id", idx)))
            feat.SetField("pfi", int(row["pfi"]))
            feat.SetField("scheme_code", str(row.get("scheme_code", "ZN")))
            feat.SetField("lga", str(row.get("lga", "GREATER BENDIGO")))
            feat.SetField("zone_code", str(row["zone_code"]))
            feat.SetField("zone_description", str(row.get("zone_description", row["zone_code"])))
            feat.SetField("gaz_begin_date", str(row.get("gaz_begin_date", "2025-01-15T00:00:00Z")))
            feat.SetField("ufi_created", str(row.get("ufi_created", "2026-11-01T00:00:00Z")))
            feat.SetField("was_repaired", 1 if row.get("was_repaired", False) else 0)
            feat.SetField("area_ha", float(row.get("area_ha", round(_geom_area_ha_7855(geom), 4))))
            feat.SetGeometry(geom)
            z_layer.CreateFeature(feat)

        o_layer = ds.CreateLayer("planning_overlays_clean", srs=srs, geom_type=ogr.wkbMultiPolygon)
        for fld in (
            ogr.FieldDefn("id", ogr.OFTInteger),
            ogr.FieldDefn("pfi", ogr.OFTInteger),
            ogr.FieldDefn("scheme_code", ogr.OFTString),
            ogr.FieldDefn("lga", ogr.OFTString),
            ogr.FieldDefn("zone_code", ogr.OFTString),
            ogr.FieldDefn("zone_description", ogr.OFTString),
            ogr.FieldDefn("gaz_begin_date", ogr.OFTString),
            ogr.FieldDefn("ufi_created", ogr.OFTString),
            _create_bool_field("was_repaired"),
            _create_bool_field("is_hard_exclusion"),
            ogr.FieldDefn("area_ha", ogr.OFTReal),
        ):
            o_layer.CreateField(fld)
        o_defn = o_layer.GetLayerDefn()
        for idx, row in enumerate(overlays_clean, start=1):
            feat = ogr.Feature(o_defn)
            geom = row["geom"]
            feat.SetField("id", int(row.get("id", idx)))
            feat.SetField("pfi", int(row["pfi"]))
            feat.SetField("scheme_code", str(row["scheme_code"]))
            feat.SetField("lga", str(row.get("lga", "GREATER BENDIGO")))
            feat.SetField("zone_code", str(row["zone_code"]))
            feat.SetField("zone_description", str(row.get("zone_description", row["zone_code"])))
            feat.SetField("gaz_begin_date", str(row.get("gaz_begin_date", "2025-01-15T00:00:00Z")))
            feat.SetField("ufi_created", str(row.get("ufi_created", "2026-11-01T00:00:00Z")))
            feat.SetField("was_repaired", 1 if row.get("was_repaired", False) else 0)
            feat.SetField("is_hard_exclusion", 1 if row.get("is_hard_exclusion", False) else 0)
            feat.SetField("area_ha", float(row.get("area_ha", round(_geom_area_ha_7855(geom), 4))))
            feat.SetGeometry(geom)
            o_layer.CreateFeature(feat)

        s_layer = ds.CreateLayer("candidate_solar_sites", srs=srs, geom_type=ogr.wkbPolygon)
        for fld in (
            ogr.FieldDefn("site_id", ogr.OFTInteger),
            ogr.FieldDefn("source_zone_pfis", ogr.OFTString),
            ogr.FieldDefn("source_zone_codes", ogr.OFTString),
            ogr.FieldDefn("lga", ogr.OFTString),
            ogr.FieldDefn("area_ha", ogr.OFTReal),
            ogr.FieldDefn("perimeter_m", ogr.OFTReal),
            ogr.FieldDefn("compactness_pp", ogr.OFTReal),
            ogr.FieldDefn("soft_overlay_codes", ogr.OFTString),
            ogr.FieldDefn("soft_overlay_overlap_ha", ogr.OFTReal),
            ogr.FieldDefn("centroid_lon", ogr.OFTReal),
            ogr.FieldDefn("centroid_lat", ogr.OFTReal),
            ogr.FieldDefn("created_at", ogr.OFTString),
        ):
            s_layer.CreateField(fld)
        s_defn = s_layer.GetLayerDefn()
        for idx, row in enumerate(candidate_sites, start=1):
            feat = ogr.Feature(s_defn)
            geom = row["geom"]
            area_ha = float(row.get("area_ha", round(_geom_area_ha_7855(geom), 4)))
            perim_m = float(row.get("perimeter_m", round(_geom_perim_m_7855(geom), 2)))
            pp = (
                min(1.0, (4.0 * math.pi * area_ha * 10000.0) / (perim_m * perim_m))
                if perim_m > 0
                else 0.0
            )
            centroid = geom.Centroid()
            feat.SetField("site_id", int(row.get("site_id", idx)))
            feat.SetField("source_zone_pfis", str(row.get("source_zone_pfis", "1001")))
            feat.SetField("source_zone_codes", str(row.get("source_zone_codes", "FZ1")))
            feat.SetField("lga", str(row.get("lga", "GREATER BENDIGO")))
            feat.SetField("area_ha", area_ha)
            feat.SetField("perimeter_m", perim_m)
            feat.SetField("compactness_pp", float(row.get("compactness_pp", round(pp, 4))))
            feat.SetField("soft_overlay_codes", str(row.get("soft_overlay_codes", "")))
            feat.SetField("soft_overlay_overlap_ha", float(row.get("soft_overlay_overlap_ha", 0.0)))
            feat.SetField("centroid_lon", float(row.get("centroid_lon", round(centroid.GetX(), 6))))
            feat.SetField("centroid_lat", float(row.get("centroid_lat", round(centroid.GetY(), 6))))
            feat.SetField("created_at", str(row.get("created_at", "2026-12-13T00:00:00Z")))
            feat.SetGeometry(geom)
            s_layer.CreateFeature(feat)
    finally:
        ds = None
    return path


def _run_subprocess(script: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _parse_dq_report(json_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    if "overall_status" in data:
        run_meta = data
    elif "run" in data and isinstance(data["run"], dict):
        run_meta = data["run"]
    elif "dq_run" in data and isinstance(data["dq_run"], dict):
        run_meta = data["dq_run"]
    else:
        raise AssertionError(f"Unable to locate run summary in DQ JSON report: {list(data)}")

    for key in ("checks", "results", "check_results", "dq_check_results"):
        if key in data and isinstance(data[key], list):
            return run_meta, data[key]
    raise AssertionError(f"Unable to locate check list in DQ JSON report: {list(data)}")


def _get_check(
    checks: list[dict[str, Any]],
    dataset: str,
    check_name: str,
) -> dict[str, Any]:
    matches = [
        c
        for c in checks
        if c.get("dataset") == dataset and c.get("check_name") == check_name
    ]
    if not matches:
        available = [(c.get("dataset"), c.get("check_name")) for c in checks]
        raise AssertionError(
            f"Missing DQ check ({dataset!r}, {check_name!r}); available: {available}"
        )
    return matches[0]


class TestDqSql(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_sql = (
            DQ_SQL_PATH.read_text(encoding="utf-8") if DQ_SQL_PATH.is_file() else ""
        )
        cls.norm_sql = _normalize_sql(cls.raw_sql)
        cls.stripped_sql = _strip_sql_literals(cls.norm_sql)

    def test_dq_sql_exists_and_balances_parens(self) -> None:
        self.assertTrue(DQ_SQL_PATH.is_file(), f"Missing {DQ_SQL_PATH}")
        self.assertTrue(self.norm_sql, "sql/03_dq_checks.sql must not be empty")
        self.assertEqual(
            self.stripped_sql.count("("),
            self.stripped_sql.count(")"),
            "Unbalanced parentheses in sql/03_dq_checks.sql",
        )

    def test_crs_references_7844_and_7855_without_4326(self) -> None:
        self.assertTrue(DQ_SQL_PATH.is_file(), f"Missing {DQ_SQL_PATH}")
        self.assertIn("7844", self.norm_sql, "Expected EPSG:7844 reference in DQ SQL")
        self.assertIn("7855", self.norm_sql, "Expected EPSG:7855 reference in DQ SQL")
        self.assertNotIn("4326", self.norm_sql, "EPSG:4326 must never appear in DQ SQL")

    def test_populates_qa_tables_for_all_datasets_and_checks(self) -> None:
        self.assertTrue(DQ_SQL_PATH.is_file(), f"Missing {DQ_SQL_PATH}")
        for table in ("qa.dq_runs", "qa.dq_check_results"):
            self.assertRegex(
                self.norm_sql,
                rf"insert\s+into\s+{re.escape(table)}\b",
                f"Expected INSERT INTO {table} in sql/03_dq_checks.sql",
            )

        for dataset in REQUIRED_DATASETS:
            self.assertIn(
                dataset.lower(),
                self.norm_sql,
                f"Missing dataset {dataset!r} in sql/03_dq_checks.sql",
            )

        for check_name in REQUIRED_CHECK_NAMES:
            self.assertIn(
                f"'{check_name.lower()}'",
                self.norm_sql,
                f"Missing check name {check_name!r} in sql/03_dq_checks.sql",
            )

        for fn in ("st_srid", "st_isvalid", "st_isempty", "st_transform", "st_intersects", "st_area"):
            self.assertIn(fn, self.norm_sql, f"Expected PostGIS check function {fn} in DQ SQL")

    def test_no_postgres_reserved_overlaps_cte(self) -> None:
        self.assertNotRegex(
            self.stripped_sql,
            r"(?:with|,)\s+overlaps\s+as\s*\(",
            "PostgreSQL reserves OVERLAPS as a keyword; do not name a CTE `overlaps`.",
        )


class TestDqSyntheticFailureModes(unittest.TestCase):
    def _build_clean_baseline(
        self,
        tmp: Path,
        *,
        zones_features: list[dict[str, Any]] | None = None,
        overlays_features: list[dict[str, Any]] | None = None,
        zones_epsg: int = 7844,
        overlays_epsg: int = 7844,
        zones_clean_rows: list[dict[str, Any]] | None = None,
        overlays_clean_rows: list[dict[str, Any]] | None = None,
        candidate_rows: list[dict[str, Any]] | None = None,
    ) -> tuple[Path, Path, Path, Path]:
        if zones_features is None:
            zones_features = [
                {
                    "pfi": 1001,
                    "scheme_code": "ZN",
                    "zone_code": "FZ1",
                    "geom": _rect_7844(250000, 5930000, 251000, 5930800),  # 80 ha
                },
                {
                    "pfi": 1002,
                    "scheme_code": "ZN",
                    "zone_code": "RCZ1",
                    "geom": _rect_7844(251000, 5930000, 251600, 5930800),  # 48 ha touching edge
                },
            ]
        if overlays_features is None:
            overlays_features = [
                {
                    "pfi": 9001,
                    "scheme_code": "BMO",
                    "zone_code": "BMO",
                    "geom": _rect_7844(251100, 5930100, 251500, 5930500),  # inside RCZ1
                },
                {
                    "pfi": 9002,
                    "scheme_code": "RO",
                    "zone_code": "RO",
                    "geom": _rect_7844(250000, 5930000, 250400, 5930400),  # overlaps DDO1
                },
                {
                    "pfi": 9003,
                    "scheme_code": "DDO",
                    "zone_code": "DDO1",
                    "geom": _rect_7844(250200, 5930000, 250600, 5930400),  # overlaps RO
                },
            ]

        zones_gpkg = _create_raw_gpkg(
            tmp / "zones.gpkg", "planning_zones", zones_features, epsg=zones_epsg
        )
        overlays_gpkg = _create_raw_gpkg(
            tmp / "overlays.gpkg", "planning_overlays", overlays_features, epsg=overlays_epsg
        )
        processed_gpkg = tmp / "processed.gpkg"

        if (
            zones_clean_rows is None
            and overlays_clean_rows is None
            and candidate_rows is None
        ):
            zones_clean_rows = [
                {
                    "id": 1,
                    "pfi": 1001,
                    "scheme_code": "ZN",
                    "zone_code": "FZ1",
                    "geom": _rect_7844(250000, 5930000, 251000, 5930800),
                },
                {
                    "id": 2,
                    "pfi": 1002,
                    "scheme_code": "ZN",
                    "zone_code": "RCZ1",
                    "geom": _rect_7844(251000, 5930000, 251600, 5930800),
                },
            ]
            overlays_clean_rows = [
                {
                    "id": 1,
                    "pfi": 9001,
                    "scheme_code": "BMO",
                    "zone_code": "BMO",
                    "is_hard_exclusion": True,
                    "geom": _rect_7844(251100, 5930100, 251500, 5930500),
                },
                {
                    "id": 2,
                    "pfi": 9002,
                    "scheme_code": "RO",
                    "zone_code": "RO",
                    "is_hard_exclusion": False,
                    "geom": _rect_7844(250000, 5930000, 250400, 5930400),
                },
                {
                    "id": 3,
                    "pfi": 9003,
                    "scheme_code": "DDO",
                    "zone_code": "DDO1",
                    "is_hard_exclusion": False,
                    "geom": _rect_7844(250200, 5930000, 250600, 5930400),
                },
            ]
            candidate_rows = [
                {
                    "site_id": 1,
                    "source_zone_pfis": "1001",
                    "source_zone_codes": "FZ1",
                    "soft_overlay_codes": "DDO,RO",
                    "soft_overlay_overlap_ha": 24.0,
                    "geom": _rect_poly_7844(250000, 5930000, 251000, 5930800),  # 80 ha
                }
            ]

        _create_processed_gpkg(
            processed_gpkg,
            zones_clean=zones_clean_rows or [],
            overlays_clean=overlays_clean_rows or [],
            candidate_sites=candidate_rows or [],
        )
        out_json = tmp / "dq_report.json"
        return zones_gpkg, overlays_gpkg, processed_gpkg, out_json

    def _run_strict_dq(
        self,
        zones_gpkg: Path,
        overlays_gpkg: Path,
        processed_gpkg: Path,
        out_json: Path,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Any], list[dict[str, Any]]]:
        self.assertTrue(RUN_DQ_SCRIPT.is_file(), f"Missing {RUN_DQ_SCRIPT}")
        res = _run_subprocess(
            RUN_DQ_SCRIPT,
            [
                "--mode",
                "local",
                "--zones-gpkg",
                str(zones_gpkg),
                "--overlays-gpkg",
                str(overlays_gpkg),
                "--processed-gpkg",
                str(processed_gpkg),
                "--out-json",
                str(out_json),
                "--strict",
            ],
        )
        self.assertTrue(out_json.is_file(), f"Expected DQ JSON report at {out_json}\n{res.stdout}\n{res.stderr}")
        run_meta, checks = _parse_dq_report(out_json)
        return res, run_meta, checks

    def test_clean_synthetic_pass(self) -> None:
        self.assertTrue(SUITABILITY_SCRIPT.is_file(), f"Missing {SUITABILITY_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg, overlays_gpkg, processed_gpkg, out_json = self._build_clean_baseline(tmp)

            # Produce processed_gpkg via suitability.py to verify end-to-end synthetic parity.
            suit_res = _run_subprocess(
                SUITABILITY_SCRIPT,
                [
                    "--zones-gpkg",
                    str(zones_gpkg),
                    "--overlays-gpkg",
                    str(overlays_gpkg),
                    "--out-gpkg",
                    str(processed_gpkg),
                ],
            )
            self.assertEqual(suit_res.returncode, 0, f"suitability.py failed:\n{suit_res.stdout}\n{suit_res.stderr}")

            res, run_meta, checks = self._run_strict_dq(zones_gpkg, overlays_gpkg, processed_gpkg, out_json)
            self.assertEqual(res.returncode, 0, f"Expected clean synthetic pass:\n{res.stdout}\n{res.stderr}")
            self.assertEqual(run_meta["overall_status"], "PASS")
            self.assertEqual(int(run_meta["critical_failures"]), 0)

            ov_overlap = _get_check(checks, "raw.planning_overlays", "multilayer_overlap_profile")
            self.assertEqual(ov_overlap["severity"], "INFO")
            self.assertEqual(ov_overlap["status"], "INFO")

    def test_bad_srid_4326_fails_critical(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg, overlays_gpkg, processed_gpkg, out_json = self._build_clean_baseline(
                tmp, zones_epsg=4326
            )
            res, run_meta, checks = self._run_strict_dq(zones_gpkg, overlays_gpkg, processed_gpkg, out_json)
            self.assertNotEqual(res.returncode, 0, "Expected --strict exit != 0 for EPSG:4326")
            self.assertEqual(run_meta["overall_status"], "FAIL")
            self.assertGreater(int(run_meta["critical_failures"]), 0)

            srid_check = _get_check(checks, "raw.planning_zones", "srid_consistency")
            self.assertEqual(srid_check["severity"], "CRITICAL")
            self.assertEqual(srid_check["status"], "FAIL")

    def test_invalid_raw_zone_bowtie_fails_critical(self) -> None:
        bowtie = _bowtie_7844(250000, 5930000, 251000, 5930800)
        self.assertFalse(bowtie.IsValid(), "Synthetic bowtie must start invalid")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg, overlays_gpkg, processed_gpkg, out_json = self._build_clean_baseline(
                tmp,
                zones_features=[
                    {
                        "pfi": 1001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": bowtie,
                    }
                ],
            )
            res, run_meta, checks = self._run_strict_dq(zones_gpkg, overlays_gpkg, processed_gpkg, out_json)
            self.assertNotEqual(res.returncode, 0, "Expected --strict exit != 0 for invalid raw zone")
            self.assertEqual(run_meta["overall_status"], "FAIL")
            self.assertGreater(int(run_meta["critical_failures"]), 0)

            val_check = _get_check(checks, "raw.planning_zones", "geometry_validity")
            self.assertEqual(val_check["severity"], "CRITICAL")
            self.assertEqual(val_check["status"], "FAIL")

    def test_raw_zone_overlap_fails_planar_partition_critical(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg, overlays_gpkg, processed_gpkg, out_json = self._build_clean_baseline(
                tmp,
                zones_features=[
                    {
                        "pfi": 1001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": _rect_7844(250000, 5930000, 251000, 5930800),
                    },
                    {
                        "pfi": 1002,
                        "scheme_code": "ZN",
                        "zone_code": "RCZ1",
                        # Overlaps FZ1 by 100 m x 800 m = 80,000 m² (> 1.0 m²)
                        "geom": _rect_7844(250900, 5930000, 251500, 5930800),
                    },
                ],
            )
            res, run_meta, checks = self._run_strict_dq(zones_gpkg, overlays_gpkg, processed_gpkg, out_json)
            self.assertNotEqual(res.returncode, 0, "Expected --strict exit != 0 for zone-to-zone overlap")
            self.assertEqual(run_meta["overall_status"], "FAIL")
            self.assertGreater(int(run_meta["critical_failures"]), 0)

            overlap_check = _get_check(checks, "raw.planning_zones", "planar_partition_no_overlap")
            self.assertEqual(overlap_check["severity"], "CRITICAL")
            self.assertEqual(overlap_check["status"], "FAIL")

    def test_duplicate_pfi_in_raw_fails_critical(self) -> None:
        for dataset_label in ("raw.planning_zones", "raw.planning_overlays"):
            with self.subTest(dataset=dataset_label), tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                kwargs: dict[str, Any] = {}
                if dataset_label == "raw.planning_zones":
                    kwargs["zones_features"] = [
                        {
                            "pfi": 1001,
                            "scheme_code": "ZN",
                            "zone_code": "FZ1",
                            "geom": _rect_7844(250000, 5930000, 251000, 5930800),
                        },
                        {
                            "pfi": 1001,  # duplicate pfi
                            "scheme_code": "ZN",
                            "zone_code": "RCZ1",
                            "geom": _rect_7844(251000, 5930000, 251600, 5930800),
                        },
                    ]
                else:
                    kwargs["overlays_features"] = [
                        {
                            "pfi": 9001,
                            "scheme_code": "BMO",
                            "zone_code": "BMO",
                            "geom": _rect_7844(251100, 5930100, 251500, 5930500),
                        },
                        {
                            "pfi": 9001,  # duplicate pfi
                            "scheme_code": "RO",
                            "zone_code": "RO",
                            "geom": _rect_7844(250000, 5930000, 250400, 5930400),
                        },
                    ]

                zones_gpkg, overlays_gpkg, processed_gpkg, out_json = self._build_clean_baseline(
                    tmp, **kwargs
                )
                res, run_meta, checks = self._run_strict_dq(
                    zones_gpkg, overlays_gpkg, processed_gpkg, out_json
                )
                self.assertNotEqual(res.returncode, 0, f"Expected exit != 0 for duplicate pfi in {dataset_label}")
                self.assertEqual(run_meta["overall_status"], "FAIL")
                self.assertGreater(int(run_meta["critical_failures"]), 0)

                pfi_check = _get_check(checks, dataset_label, "unique_pfi_integrity")
                self.assertEqual(pfi_check["severity"], "CRITICAL")
                self.assertEqual(pfi_check["status"], "FAIL")

    def test_candidate_below_50_ha_fails_min_area_critical(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg, overlays_gpkg, processed_gpkg, out_json = self._build_clean_baseline(
                tmp,
                zones_clean_rows=[
                    {
                        "id": 1,
                        "pfi": 1001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": _rect_7844(250000, 5930000, 251000, 5930800),
                    }
                ],
                overlays_clean_rows=[
                    {
                        "id": 1,
                        "pfi": 9001,
                        "scheme_code": "BMO",
                        "zone_code": "BMO",
                        "is_hard_exclusion": True,
                        "geom": _rect_7844(251100, 5930100, 251500, 5930500),
                    }
                ],
                candidate_rows=[
                    {
                        "site_id": 1,
                        "geom": _rect_poly_7844(250000, 5930000, 250500, 5930600),  # 30 ha (< 50 ha)
                    }
                ],
            )
            res, run_meta, checks = self._run_strict_dq(zones_gpkg, overlays_gpkg, processed_gpkg, out_json)
            self.assertNotEqual(res.returncode, 0, "Expected --strict exit != 0 for < 50 ha candidate")
            self.assertEqual(run_meta["overall_status"], "FAIL")
            self.assertGreater(int(run_meta["critical_failures"]), 0)

            area_check = _get_check(checks, "processed.candidate_solar_sites", "min_area_threshold")
            self.assertEqual(area_check["severity"], "CRITICAL")
            self.assertEqual(area_check["status"], "FAIL")

    def test_candidate_hard_exclusion_intrusion_fails_critical(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg, overlays_gpkg, processed_gpkg, out_json = self._build_clean_baseline(
                tmp,
                zones_clean_rows=[
                    {
                        "id": 1,
                        "pfi": 1001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": _rect_7844(250000, 5930000, 251000, 5930800),
                    }
                ],
                overlays_clean_rows=[
                    {
                        "id": 1,
                        "pfi": 9001,
                        "scheme_code": "BMO",
                        "zone_code": "BMO",
                        "is_hard_exclusion": True,
                        # Intrudes 1 ha (10,000 m²) into candidate site
                        "geom": _rect_7844(250900, 5930000, 251100, 5930100),
                    }
                ],
                candidate_rows=[
                    {
                        "site_id": 1,
                        "geom": _rect_poly_7844(250000, 5930000, 251000, 5930800),  # 80 ha
                    }
                ],
            )
            res, run_meta, checks = self._run_strict_dq(zones_gpkg, overlays_gpkg, processed_gpkg, out_json)
            self.assertNotEqual(res.returncode, 0, "Expected --strict exit != 0 for hard-exclusion intrusion")
            self.assertEqual(run_meta["overall_status"], "FAIL")
            self.assertGreater(int(run_meta["critical_failures"]), 0)

            excl_check = _get_check(
                checks, "processed.candidate_solar_sites", "hard_exclusion_zero_intrusion"
            )
            self.assertEqual(excl_check["severity"], "CRITICAL")
            self.assertEqual(excl_check["status"], "FAIL")

    def test_candidate_self_overlap_fails_critical(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg, overlays_gpkg, processed_gpkg, out_json = self._build_clean_baseline(
                tmp,
                zones_clean_rows=[
                    {
                        "id": 1,
                        "pfi": 1001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": _rect_7844(250000, 5930000, 252000, 5931000),
                    }
                ],
                overlays_clean_rows=[
                    {
                        "id": 1,
                        "pfi": 9001,
                        "scheme_code": "BMO",
                        "zone_code": "BMO",
                        "is_hard_exclusion": True,
                        "geom": _rect_7844(252500, 5930000, 253000, 5930500),
                    }
                ],
                candidate_rows=[
                    {
                        "site_id": 1,
                        "geom": _rect_poly_7844(250000, 5930000, 251000, 5930600),  # 60 ha
                    },
                    {
                        "site_id": 2,
                        # Overlaps site 1 by 100 m x 600 m = 60,000 m² (> 1.0 m²)
                        "geom": _rect_poly_7844(250900, 5930000, 251900, 5930600),  # 60 ha
                    },
                ],
            )
            res, run_meta, checks = self._run_strict_dq(zones_gpkg, overlays_gpkg, processed_gpkg, out_json)
            self.assertNotEqual(res.returncode, 0, "Expected --strict exit != 0 for candidate self-overlap")
            self.assertEqual(run_meta["overall_status"], "FAIL")
            self.assertGreater(int(run_meta["critical_failures"]), 0)

            self_ov_check = _get_check(
                checks, "processed.candidate_solar_sites", "no_candidate_self_overlap"
            )
            self.assertEqual(self_ov_check["severity"], "CRITICAL")
            self.assertEqual(self_ov_check["status"], "FAIL")


@unittest.skipUnless(
    ZONES_GPKG.is_file() and OVERLAYS_GPKG.is_file(),
    "Real Bendigo GeoPackages not present",
)
class TestDqRealBendigo(unittest.TestCase):
    def test_real_bendigo_suitability_and_dq_strict_pass(self) -> None:
        self.assertTrue(SUITABILITY_SCRIPT.is_file(), f"Missing {SUITABILITY_SCRIPT}")
        self.assertTrue(RUN_DQ_SCRIPT.is_file(), f"Missing {RUN_DQ_SCRIPT}")
        self.assertTrue(ZONES_GPKG.is_file(), f"Missing real zones GPKG: {ZONES_GPKG}")
        self.assertTrue(OVERLAYS_GPKG.is_file(), f"Missing real overlays GPKG: {OVERLAYS_GPKG}")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            processed_gpkg = tmp / "bendigo_phase1_outputs_dq_test.gpkg"
            out_json = tmp / "dq_report_bendigo_test.json"

            suit_res = _run_subprocess(
                SUITABILITY_SCRIPT,
                [
                    "--zones-gpkg",
                    str(ZONES_GPKG),
                    "--overlays-gpkg",
                    str(OVERLAYS_GPKG),
                    "--out-gpkg",
                    str(processed_gpkg),
                ],
            )
            self.assertEqual(
                suit_res.returncode,
                0,
                f"Real Bendigo suitability failed:\n{suit_res.stdout}\n{suit_res.stderr}",
            )

            dq_res = _run_subprocess(
                RUN_DQ_SCRIPT,
                [
                    "--mode",
                    "local",
                    "--zones-gpkg",
                    str(ZONES_GPKG),
                    "--overlays-gpkg",
                    str(OVERLAYS_GPKG),
                    "--processed-gpkg",
                    str(processed_gpkg),
                    "--out-json",
                    str(out_json),
                    "--strict",
                ],
            )
            self.assertEqual(
                dq_res.returncode,
                0,
                f"Real Bendigo DQ --strict failed:\n{dq_res.stdout}\n{dq_res.stderr}",
            )
            self.assertTrue(out_json.is_file(), f"Missing DQ JSON report: {out_json}")

            run_meta, checks = _parse_dq_report(out_json)
            self.assertEqual(run_meta["overall_status"], "PASS")
            self.assertEqual(int(run_meta["critical_failures"]), 0)
            self.assertEqual(int(run_meta["warnings"]), 1)

            raw_ov_validity = _get_check(checks, "raw.planning_overlays", "geometry_validity")
            self.assertEqual(raw_ov_validity["severity"], "WARN")
            self.assertEqual(raw_ov_validity["status"], "WARN")
            self.assertIn("2", str(raw_ov_validity["metric_value"]))

            ov_overlap = _get_check(checks, "raw.planning_overlays", "multilayer_overlap_profile")
            self.assertEqual(ov_overlap["severity"], "INFO")
            self.assertEqual(ov_overlap["status"], "INFO")
            pair_nums = [int(n) for n in re.findall(r"\d+", str(ov_overlap["metric_value"]))]
            self.assertTrue(
                any(n > 0 for n in pair_nums),
                f"Expected > 0 overlap pairs in multilayer_overlap_profile, got: {ov_overlap}",
            )

            zones_overlap = _get_check(checks, "raw.planning_zones", "planar_partition_no_overlap")
            self.assertEqual(zones_overlap["severity"], "CRITICAL")
            self.assertEqual(zones_overlap["status"], "PASS")
            self.assertRegex(str(zones_overlap["metric_value"]), r"^0(?:\.0+)?\b")

            processed_datasets = {
                "processed.planning_zones_clean",
                "processed.planning_overlays_clean",
                "processed.candidate_solar_sites",
            }
            processed_critical = [
                c
                for c in checks
                if c.get("dataset") in processed_datasets and c.get("severity") == "CRITICAL"
            ]
            self.assertGreaterEqual(len(processed_critical), 6)
            for chk in processed_critical:
                self.assertEqual(chk["status"], "PASS", f"Processed CRITICAL check failed: {chk}")


if __name__ == "__main__":
    unittest.main()
