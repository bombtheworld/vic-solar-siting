"""Black-box acceptance and regression tests for Milestone 2 (Phase 1 suitability)."""

from __future__ import annotations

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
SUITABILITY_SQL_PATH = REPO_ROOT / "sql" / "02_suitability_phase1.sql"
SUITABILITY_SCRIPT = REPO_ROOT / "src" / "suitability.py"
ZONES_GPKG = REPO_ROOT / "data" / "raw" / "bendigo_planning_zones.gpkg"
OVERLAYS_GPKG = REPO_ROOT / "data" / "raw" / "bendigo_planning_overlays.gpkg"

HARD_EXCLUSION_SCHEMES = (
    "AEO",
    "BAO",
    "BMO",
    "EAO",
    "EMO",
    "ESO",
    "FO",
    "HO",
    "LSIO",
    "PAO",
    "SBO",
    "SMO",
    "VPO",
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
            if row.get("gaz_begin_date") is not None:
                feat.SetField("gaz_begin_date", str(row["gaz_begin_date"]))
            feat.SetField("pfi_created", str(row.get("pfi_created", "2026-01-01T00:00:00Z")))
            feat.SetField("ufi", int(row.get("ufi", row["pfi"])))
            feat.SetField("ufi_created", str(row.get("ufi_created", "2026-11-01T00:00:00Z")))
            geom = row["geom"]
            feat.SetField("Shape__Area", float(row.get("Shape__Area", geom.GetArea())))
            feat.SetField("Shape__Length", float(row.get("Shape__Length", geom.Boundary().Length())))
            feat.SetGeometry(geom)
            layer.CreateFeature(feat)
    finally:
        ds = None
    return path


def _read_gpkg_layer(gpkg_path: Path, layer_name: str) -> tuple[str | None, list[dict[str, Any]]]:
    """Read SRS authority code and all features (attributes + cloned geometry) from a GPKG layer."""
    ds = ogr.Open(str(gpkg_path), 0)
    if ds is None:
        raise AssertionError(f"Failed to open output GeoPackage: {gpkg_path}")
    try:
        layer = ds.GetLayerByName(layer_name)
        if layer is None:
            available = [ds.GetLayerByIndex(i).GetName() for i in range(ds.GetLayerCount())]
            raise AssertionError(f"Missing layer {layer_name!r} in {gpkg_path}; found {available}")

        srs = layer.GetSpatialRef()
        auth_code: str | None = None
        if srs is not None:
            srs_copy = srs.Clone()
            srs_copy.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            srs_copy.AutoIdentifyEPSG()
            auth_code = f"{srs_copy.GetAuthorityName(None)}:{srs_copy.GetAuthorityCode(None)}"

        rows: list[dict[str, Any]] = []
        defn = layer.GetLayerDefn()
        field_names = [defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())]
        for feat in layer:
            record = {name: feat.GetField(name) for name in field_names}
            geom = feat.GetGeometryRef()
            record["_geom"] = geom.Clone() if geom is not None else None
            rows.append(record)
        return auth_code, rows
    finally:
        ds = None


def _run_suitability(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    return subprocess.run(
        [sys.executable, str(SUITABILITY_SCRIPT), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "t", "yes", "y"}
    return bool(value)


class TestSuitabilitySql(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_sql = (
            SUITABILITY_SQL_PATH.read_text(encoding="utf-8")
            if SUITABILITY_SQL_PATH.is_file()
            else ""
        )
        cls.norm_sql = _normalize_sql(cls.raw_sql)
        cls.stripped_sql = _strip_sql_literals(cls.norm_sql)

    def test_suitability_sql_exists_and_balances_parens(self) -> None:
        self.assertTrue(SUITABILITY_SQL_PATH.is_file(), f"Missing {SUITABILITY_SQL_PATH}")
        self.assertTrue(self.norm_sql, "sql/02_suitability_phase1.sql must not be empty")
        self.assertEqual(
            self.stripped_sql.count("("),
            self.stripped_sql.count(")"),
            "Unbalanced parentheses in sql/02_suitability_phase1.sql",
        )

    def test_crs_references_7844_and_7855_without_4326(self) -> None:
        self.assertTrue(SUITABILITY_SQL_PATH.is_file(), f"Missing {SUITABILITY_SQL_PATH}")
        self.assertIn("7844", self.norm_sql, "Expected EPSG:7844 reference in suitability SQL")
        self.assertIn("7855", self.norm_sql, "Expected EPSG:7855 reference in suitability SQL")
        self.assertNotIn("4326", self.norm_sql, "EPSG:4326 must never appear in suitability SQL")

    def test_geometry_repair_explosion_and_null_guard(self) -> None:
        self.assertTrue(SUITABILITY_SQL_PATH.is_file(), f"Missing {SUITABILITY_SQL_PATH}")
        self.assertIn("st_makevalid", self.norm_sql)
        self.assertRegex(
            self.norm_sql,
            r"st_collectionextract\s*\([^;]+,\s*3\s*\)",
            "Expected ST_CollectionExtract(..., 3) for polygon extraction",
        )
        self.assertIn("st_dump", self.norm_sql)
        self.assertRegex(
            self.norm_sql,
            r"(?:case\s+when|coalesce\s*\()",
            "Expected empty-overlay NULL guard via CASE WHEN or COALESCE",
        )
        self.assertIn("st_difference", self.norm_sql)

    def test_hard_exclusions_zones_area_and_target_tables(self) -> None:
        self.assertTrue(SUITABILITY_SQL_PATH.is_file(), f"Missing {SUITABILITY_SQL_PATH}")
        for scheme in HARD_EXCLUSION_SCHEMES:
            self.assertIn(
                f"'{scheme.lower()}'",
                self.norm_sql,
                f"Missing hard exclusion scheme {scheme!r} in suitability SQL",
            )

        for zone in ("'fz1'", "'fz2'", "'fz3'"):
            self.assertIn(zone, self.norm_sql, f"Missing Farming Zone code {zone}")

        self.assertRegex(
            self.norm_sql,
            r">=\s*50(?:\.0+)?\b",
            "Expected >= 50 ha minimum area filter in suitability SQL",
        )

        for table in (
            "processed.planning_zones_clean",
            "processed.planning_overlays_clean",
            "processed.candidate_solar_sites",
        ):
            self.assertRegex(
                self.norm_sql,
                rf"insert\s+into\s+{re.escape(table)}\b",
                f"Expected INSERT INTO {table} in suitability SQL",
            )

        for col in (
            "was_repaired",
            "is_hard_exclusion",
            "source_zone_pfis",
            "source_zone_codes",
            "soft_overlay_codes",
            "soft_overlay_overlap_ha",
        ):
            self.assertIn(col, self.norm_sql, f"Missing column {col!r} in suitability SQL")


class TestSuitabilitySynthetic(unittest.TestCase):
    def _assert_output_invariants(
        self,
        out_gpkg: Path,
        *,
        expect_overlays_nonempty: bool = True,
        expect_sites_nonempty: bool = True,
    ) -> dict[str, list[dict[str, Any]]]:
        layers: dict[str, list[dict[str, Any]]] = {}
        for layer_name in (
            "planning_zones_clean",
            "planning_overlays_clean",
            "candidate_solar_sites",
        ):
            srs_str, rows = _read_gpkg_layer(out_gpkg, layer_name)
            self.assertEqual(srs_str, "EPSG:7844", f"{layer_name} must use EPSG:7844, got {srs_str}")
            for idx, row in enumerate(rows):
                geom = row["_geom"]
                self.assertIsNotNone(geom, f"{layer_name} row {idx} has NULL geometry")
                self.assertFalse(geom.IsEmpty(), f"{layer_name} row {idx} has empty geometry")
                self.assertTrue(geom.IsValid(), f"{layer_name} row {idx} has invalid geometry")
            layers[layer_name] = rows

        self.assertGreater(len(layers["planning_zones_clean"]), 0)
        if expect_overlays_nonempty:
            self.assertGreater(len(layers["planning_overlays_clean"]), 0)
        if expect_sites_nonempty:
            self.assertGreater(len(layers["candidate_solar_sites"]), 0)

        for site in layers["candidate_solar_sites"]:
            area_ha = float(site["area_ha"])
            perimeter_m = float(site["perimeter_m"])
            compactness_pp = float(site["compactness_pp"])
            soft_ha = float(site["soft_overlay_overlap_ha"])
            centroid_lon = float(site["centroid_lon"])
            centroid_lat = float(site["centroid_lat"])
            self.assertGreaterEqual(area_ha, 50.0, f"Site below 50 ha: {site}")
            self.assertGreater(perimeter_m, 0.0, f"Site perimeter must be > 0: {site}")
            self.assertGreater(compactness_pp, 0.0)
            self.assertLessEqual(compactness_pp, 1.0001)
            self.assertGreaterEqual(soft_ha, 0.0)
            self.assertLessEqual(soft_ha, area_ha + 1e-4)
            self.assertTrue(140.0 <= centroid_lon <= 150.0, f"Unexpected centroid_lon: {centroid_lon}")
            self.assertTrue(-39.5 <= centroid_lat <= -34.0, f"Unexpected centroid_lat: {centroid_lat}")

        return layers

    def test_adjacent_fz1_fz2_dissolve_and_empty_overlay_guard(self) -> None:
        self.assertTrue(SUITABILITY_SCRIPT.is_file(), f"Missing {SUITABILITY_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg = _create_raw_gpkg(
                tmp / "zones.gpkg",
                "planning_zones",
                [
                    {
                        "pfi": 1002,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": _rect_7844(250000, 5930000, 250500, 5930600),  # 30 ha
                    },
                    {
                        "pfi": 1001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ2",
                        "geom": _rect_7844(250500, 5930000, 251000, 5930600),  # 30 ha touching
                    },
                    {
                        "pfi": 1003,
                        "scheme_code": "ZN",
                        "zone_code": "RCZ1",
                        "geom": _rect_7844(251000, 5930000, 252000, 5930800),  # 80 ha non-candidate
                    },
                ],
            )
            # Empty overlays layer: verifies 0 hard-exclusion overlays do NOT drop candidate sites.
            overlays_gpkg = _create_raw_gpkg(tmp / "overlays.gpkg", "planning_overlays", [])
            out_gpkg = tmp / "out.gpkg"

            res = _run_suitability(
                [
                    "--zones-gpkg",
                    str(zones_gpkg),
                    "--overlays-gpkg",
                    str(overlays_gpkg),
                    "--out-gpkg",
                    str(out_gpkg),
                ]
            )
            self.assertEqual(res.returncode, 0, f"suitability.py failed:\n{res.stdout}\n{res.stderr}")

            layers = self._assert_output_invariants(out_gpkg, expect_overlays_nonempty=False)
            sites = layers["candidate_solar_sites"]
            self.assertEqual(len(sites), 1, f"Expected 1 dissolved site, got {len(sites)}: {sites}")
            site = sites[0]
            self.assertAlmostEqual(float(site["area_ha"]), 60.0, delta=0.5)
            self.assertEqual(site["source_zone_codes"], "FZ1,FZ2")
            self.assertEqual(site["source_zone_pfis"], "1001,1002")
            self.assertEqual(site["soft_overlay_codes"] or "", "")
            self.assertAlmostEqual(float(site["soft_overlay_overlap_ha"]), 0.0, places=3)

    def test_hard_exclusion_subtraction_and_min_area_filtering(self) -> None:
        self.assertTrue(SUITABILITY_SCRIPT.is_file(), f"Missing {SUITABILITY_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg = _create_raw_gpkg(
                tmp / "zones.gpkg",
                "planning_zones",
                [
                    {
                        "pfi": 2001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": _rect_7844(250000, 5930000, 251200, 5931000),  # 120 ha
                    }
                ],
            )
            overlays_gpkg = _create_raw_gpkg(
                tmp / "overlays.gpkg",
                "planning_overlays",
                [
                    {
                        "pfi": 9001,
                        "scheme_code": "BMO",
                        "zone_code": "BMO",
                        # Splits 120 ha into 70 ha (>= 50 ha) and 30 ha (< 50 ha)
                        "geom": _rect_7844(250700, 5929900, 250900, 5931100),
                    }
                ],
            )
            out_gpkg = tmp / "out.gpkg"

            res = _run_suitability(
                [
                    "--zones-gpkg",
                    str(zones_gpkg),
                    "--overlays-gpkg",
                    str(overlays_gpkg),
                    "--out-gpkg",
                    str(out_gpkg),
                ]
            )
            self.assertEqual(res.returncode, 0, f"suitability.py failed:\n{res.stdout}\n{res.stderr}")

            layers = self._assert_output_invariants(out_gpkg)
            sites = layers["candidate_solar_sites"]
            self.assertEqual(len(sites), 1, f"Expected only the 70 ha fragment to survive: {sites}")
            self.assertAlmostEqual(float(sites[0]["area_ha"]), 70.0, delta=0.5)
            self.assertTrue(_is_truthy(layers["planning_overlays_clean"][0]["is_hard_exclusion"]))

    def test_invalid_lsio1_bowtie_repaired_and_excluded(self) -> None:
        self.assertTrue(SUITABILITY_SCRIPT.is_file(), f"Missing {SUITABILITY_SCRIPT}")
        bowtie = _bowtie_7844(250200, 5930100, 250600, 5930600)  # 10 ha self-intersecting
        self.assertFalse(bowtie.IsValid(), "Synthetic bowtie test input must start invalid")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg = _create_raw_gpkg(
                tmp / "zones.gpkg",
                "planning_zones",
                [
                    {
                        "pfi": 3001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": _rect_7844(250000, 5930000, 251000, 5930800),  # 80 ha
                    }
                ],
            )
            overlays_gpkg = _create_raw_gpkg(
                tmp / "overlays.gpkg",
                "planning_overlays",
                [
                    {
                        "pfi": 9002,
                        "scheme_code": "LSIO",
                        "zone_code": "LSIO1",
                        "geom": bowtie,
                    }
                ],
            )
            out_gpkg = tmp / "out.gpkg"

            res = _run_suitability(
                [
                    "--zones-gpkg",
                    str(zones_gpkg),
                    "--overlays-gpkg",
                    str(overlays_gpkg),
                    "--out-gpkg",
                    str(out_gpkg),
                ]
            )
            self.assertEqual(res.returncode, 0, f"suitability.py failed:\n{res.stdout}\n{res.stderr}")

            layers = self._assert_output_invariants(out_gpkg)
            clean_overlays = layers["planning_overlays_clean"]
            self.assertEqual(len(clean_overlays), 1)
            self.assertTrue(_is_truthy(clean_overlays[0]["was_repaired"]), "Bowtie must be flagged repaired")
            self.assertTrue(_is_truthy(clean_overlays[0]["is_hard_exclusion"]))

            sites = layers["candidate_solar_sites"]
            self.assertEqual(len(sites), 1)
            # 80 ha - 10 ha repaired bowtie = 70 ha
            self.assertAlmostEqual(float(sites[0]["area_ha"]), 70.0, delta=0.5)

    def test_soft_overlay_tagging_and_net_unioned_overlap(self) -> None:
        self.assertTrue(SUITABILITY_SCRIPT.is_file(), f"Missing {SUITABILITY_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg = _create_raw_gpkg(
                tmp / "zones.gpkg",
                "planning_zones",
                [
                    {
                        "pfi": 4001,
                        "scheme_code": "ZN",
                        "zone_code": "FZ1",
                        "geom": _rect_7844(250000, 5930000, 251000, 5931000),  # 100 ha
                    }
                ],
            )
            overlays_gpkg = _create_raw_gpkg(
                tmp / "overlays.gpkg",
                "planning_overlays",
                [
                    {
                        "pfi": 9003,
                        "scheme_code": "RO",
                        "zone_code": "RO",
                        "geom": _rect_7844(250000, 5930000, 250700, 5931000),  # 70 ha
                    },
                    {
                        "pfi": 9004,
                        "scheme_code": "DDO",
                        "zone_code": "DDO1",
                        "geom": _rect_7844(250100, 5930000, 250800, 5931000),  # 70 ha, 60 ha overlap -> 80 ha net
                    },
                ],
            )
            out_gpkg = tmp / "out.gpkg"

            res = _run_suitability(
                [
                    "--zones-gpkg",
                    str(zones_gpkg),
                    "--overlays-gpkg",
                    str(overlays_gpkg),
                    "--out-gpkg",
                    str(out_gpkg),
                ]
            )
            self.assertEqual(res.returncode, 0, f"suitability.py failed:\n{res.stdout}\n{res.stderr}")

            layers = self._assert_output_invariants(out_gpkg)
            for ov in layers["planning_overlays_clean"]:
                self.assertFalse(_is_truthy(ov["is_hard_exclusion"]))

            sites = layers["candidate_solar_sites"]
            self.assertEqual(len(sites), 1)
            site = sites[0]
            self.assertEqual(site["soft_overlay_codes"], "DDO,RO")
            self.assertAlmostEqual(float(site["area_ha"]), 100.0, delta=0.5)
            self.assertAlmostEqual(float(site["soft_overlay_overlap_ha"]), 80.0, delta=0.5)
            self.assertLessEqual(float(site["soft_overlay_overlap_ha"]), float(site["area_ha"]))


@unittest.skipUnless(
    ZONES_GPKG.is_file() and OVERLAYS_GPKG.is_file(),
    "Real Bendigo GeoPackages not present",
)
class TestSuitabilityRealBendigo(unittest.TestCase):
    def test_real_bendigo_end_to_end_parity(self) -> None:
        self.assertTrue(SUITABILITY_SCRIPT.is_file(), f"Missing {SUITABILITY_SCRIPT}")
        self.assertTrue(ZONES_GPKG.is_file(), f"Missing real zones GPKG: {ZONES_GPKG}")
        self.assertTrue(OVERLAYS_GPKG.is_file(), f"Missing real overlays GPKG: {OVERLAYS_GPKG}")

        with tempfile.TemporaryDirectory() as tmpdir:
            out_gpkg = Path(tmpdir) / "bendigo_phase1_outputs_test.gpkg"
            res = _run_suitability(
                [
                    "--zones-gpkg",
                    str(ZONES_GPKG),
                    "--overlays-gpkg",
                    str(OVERLAYS_GPKG),
                    "--out-gpkg",
                    str(out_gpkg),
                ]
            )
            self.assertEqual(res.returncode, 0, f"Real Bendigo run failed:\n{res.stdout}\n{res.stderr}")
            self.assertTrue(out_gpkg.is_file(), f"Expected output GeoPackage at {out_gpkg}")

            layers: dict[str, list[dict[str, Any]]] = {}
            for layer_name in (
                "planning_zones_clean",
                "planning_overlays_clean",
                "candidate_solar_sites",
            ):
                srs_str, rows = _read_gpkg_layer(out_gpkg, layer_name)
                self.assertEqual(srs_str, "EPSG:7844", f"{layer_name} must be EPSG:7844")
                for idx, row in enumerate(rows):
                    geom = row["_geom"]
                    self.assertIsNotNone(geom, f"{layer_name} row {idx} has NULL geometry")
                    self.assertFalse(geom.IsEmpty(), f"{layer_name} row {idx} has empty geometry")
                    self.assertTrue(geom.IsValid(), f"{layer_name} row {idx} is invalid")
                layers[layer_name] = rows

            self.assertEqual(len(layers["planning_zones_clean"]), 1725)
            self.assertEqual(len(layers["planning_overlays_clean"]), 3465)

            repaired_overlays = [
                row for row in layers["planning_overlays_clean"] if _is_truthy(row["was_repaired"])
            ]
            self.assertEqual(
                len(repaired_overlays),
                2,
                f"Expected 2 repaired raw LSIO1 geometries, got {len(repaired_overlays)}",
            )

            sites = layers["candidate_solar_sites"]
            self.assertLessEqual(
                abs(len(sites) - 112),
                1,
                f"Expected 112 (±1) candidate sites, got {len(sites)}",
            )

            areas = [float(row["area_ha"]) for row in sites]
            self.assertGreaterEqual(min(areas), 50.0, "All candidate sites must be >= 50.0 ha")

            total_area_ha = sum(areas)
            expected_area_ha = 104187.51
            self.assertLessEqual(
                abs(total_area_ha - expected_area_ha),
                expected_area_ha * 0.005,
                f"Total candidate area {total_area_ha:.2f} ha differs >0.5% from {expected_area_ha:.2f} ha",
            )

            for row in sites:
                soft_ha = float(row["soft_overlay_overlap_ha"])
                area_ha = float(row["area_ha"])
                self.assertGreaterEqual(soft_ha, 0.0)
                self.assertLessEqual(soft_ha, area_ha + 1e-4)


if __name__ == "__main__":
    unittest.main()
