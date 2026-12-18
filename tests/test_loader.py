"""Black-box acceptance tests for Milestone 1 (pyproject, schemas, GeoPackage loader)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from osgeo import ogr, osr

ogr.UseExceptions()
osr.UseExceptions()

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
INIT_SQL_PATH = REPO_ROOT / "sql" / "00_init_schemas.sql"
LOADER_SCRIPT = REPO_ROOT / "src" / "load_postgis.py"
ZONES_GPKG = REPO_ROOT / "data" / "raw" / "bendigo_planning_zones.gpkg"
OVERLAYS_GPKG = REPO_ROOT / "data" / "raw" / "bendigo_planning_overlays.gpkg"


def _create_synthetic_gpkg(path: Path, layer_name: str, epsg: int) -> Path:
    """Create a minimal single-polygon GeoPackage with the given layer name and EPSG code."""
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    driver = ogr.GetDriverByName("GPKG")
    if path.exists():
        path.unlink()
    ds = driver.CreateDataSource(str(path))
    try:
        layer = ds.CreateLayer(layer_name, srs=srs, geom_type=ogr.wkbMultiPolygon)
        layer.CreateField(ogr.FieldDefn("pfi", ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn("zone_code", ogr.OFTString))

        feat = ogr.Feature(layer.GetLayerDefn())
        feat.SetField("pfi", 1)
        feat.SetField("zone_code", "FZ1")
        geom = ogr.CreateGeometryFromWkt(
            "MULTIPOLYGON (((144.2 -36.8, 144.21 -36.8, 144.21 -36.79, 144.2 -36.79, 144.2 -36.8)))"
        )
        feat.SetGeometry(geom)
        layer.CreateFeature(feat)
    finally:
        ds = None
    return path


def _normalize_sql(sql_text: str) -> str:
    """Strip SQL comments and collapse whitespace for case-insensitive contract checks."""
    no_line_comments = re.sub(r"--[^\n]*", " ", sql_text)
    no_block_comments = re.sub(r"/\*.*?\*/", " ", no_line_comments, flags=re.DOTALL)
    return re.sub(r"\s+", " ", no_block_comments).strip().lower()


def _extract_create_table_block(norm_sql: str, table_name: str) -> str:
    """Return the normalized CREATE TABLE (...) block for a given schema-qualified table."""
    pattern = re.compile(
        rf"create\s+table\s+(?:if\s+not\s+exists\s+)?{re.escape(table_name.lower())}\s*\((.*?)\)\s*;",
        flags=re.DOTALL,
    )
    match = pattern.search(norm_sql)
    if not match:
        raise AssertionError(f"Missing CREATE TABLE statement for {table_name}")
    return match.group(1)


def _run_loader(
    args: list[str],
    *,
    clear_dsn_env: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if clear_dsn_env:
        env.pop("VICGIS_DSN", None)
    env.setdefault("PYTHONUNBUFFERED", "1")
    return subprocess.run(
        [sys.executable, str(LOADER_SCRIPT), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class TestPyprojectToml(unittest.TestCase):
    def test_pyproject_exists_and_declares_dependencies(self) -> None:
        self.assertTrue(PYPROJECT_PATH.is_file(), f"Missing {PYPROJECT_PATH}")
        data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))

        project = data.get("project", {})
        self.assertTrue(project.get("name"), "pyproject.toml [project].name must be set")

        deps = [d.lower() for d in project.get("dependencies", [])]
        self.assertTrue(
            any(d.startswith("psycopg") for d in deps),
            f"Expected psycopg in [project].dependencies, got: {deps}",
        )

        opt_deps = project.get("optional-dependencies", {})
        dep_groups = data.get("dependency-groups", {})
        dev_entries: list[str] = []
        for group in (*opt_deps.values(), *dep_groups.values()):
            if isinstance(group, list):
                dev_entries.extend(str(item).lower() for item in group)

        self.assertTrue(
            any("pytest" in item for item in dev_entries),
            f"Expected pytest in dev dependencies, got: {dev_entries}",
        )
        self.assertTrue(
            any("ruff" in item for item in dev_entries),
            f"Expected ruff in dev dependencies, got: {dev_entries}",
        )


class TestInitSchemasSql(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_sql = INIT_SQL_PATH.read_text(encoding="utf-8") if INIT_SQL_PATH.is_file() else ""
        cls.norm_sql = _normalize_sql(cls.raw_sql)

    def test_init_schemas_sql_exists_and_balances_parens(self) -> None:
        self.assertTrue(INIT_SQL_PATH.is_file(), f"Missing {INIT_SQL_PATH}")
        self.assertEqual(
            self.norm_sql.count("("),
            self.norm_sql.count(")"),
            "Unbalanced parentheses in sql/00_init_schemas.sql",
        )
        self.assertNotIn("4326", self.norm_sql, "EPSG:4326 must not appear in schema definitions")

    def test_extension_and_schemas_created_without_raw_tables(self) -> None:
        self.assertIn("create extension if not exists postgis", self.norm_sql)
        for schema in ("raw", "processed", "qa"):
            self.assertRegex(
                self.norm_sql,
                rf"create\s+schema\s+if\s+not\s+exists\s+{schema}\b",
                f"Missing schema creation for {schema}",
            )

        for raw_table in ("raw.planning_zones", "raw.planning_overlays"):
            self.assertNotRegex(
                self.norm_sql,
                rf"create\s+table\s+(?:if\s+not\s+exists\s+)?{re.escape(raw_table)}\b",
                f"{raw_table} must be created by ogr2ogr, not 00_init_schemas.sql",
            )

    def test_processed_tables_match_spec_contract(self) -> None:
        zones_body = _extract_create_table_block(self.norm_sql, "processed.planning_zones_clean")
        for token in (
            "id",
            "pfi",
            "scheme_code",
            "lga",
            "zone_code",
            "zone_description",
            "gaz_begin_date",
            "ufi_created",
            "was_repaired",
            "area_ha",
            "geom",
            "multipolygon, 7844",
        ):
            self.assertIn(token, zones_body, f"processed.planning_zones_clean missing {token}")

        overlays_body = _extract_create_table_block(self.norm_sql, "processed.planning_overlays_clean")
        for token in ("was_repaired", "is_hard_exclusion", "area_ha", "multipolygon, 7844"):
            self.assertIn(token, overlays_body, f"processed.planning_overlays_clean missing {token}")

        sites_body = _extract_create_table_block(self.norm_sql, "processed.candidate_solar_sites")
        for token in (
            "site_id",
            "source_zone_pfis",
            "integer[]",
            "source_zone_codes",
            "text[]",
            "lga",
            "area_ha",
            "perimeter_m",
            "compactness_pp",
            "soft_overlay_codes",
            "soft_overlay_overlap_ha",
            "centroid_lon",
            "centroid_lat",
            "created_at",
            "polygon, 7844",
        ):
            self.assertIn(token, sites_body, f"processed.candidate_solar_sites missing {token}")

        for table in (
            "processed.planning_zones_clean",
            "processed.planning_overlays_clean",
            "processed.candidate_solar_sites",
        ):
            self.assertRegex(
                self.norm_sql,
                rf"create\s+index\s+(?:if\s+not\s+exists\s+)?\w+\s+on\s+{re.escape(table)}\s+using\s+gist\s*\(\s*geom\s*\)",
                f"Missing GIST spatial index on {table}(geom)",
            )

    def test_qa_tables_match_spec_contract(self) -> None:
        runs_body = _extract_create_table_block(self.norm_sql, "qa.dq_runs")
        for token in ("run_id", "run_ts", "target_env", "overall_status", "critical_failures", "warnings"):
            self.assertIn(token, runs_body, f"qa.dq_runs missing {token}")

        results_body = _extract_create_table_block(self.norm_sql, "qa.dq_check_results")
        for token in (
            "check_id",
            "run_id",
            "dataset",
            "check_name",
            "severity",
            "status",
            "metric_value",
            "threshold",
            "details",
        ):
            self.assertIn(token, results_body, f"qa.dq_check_results missing {token}")


class TestLoadPostgisCli(unittest.TestCase):
    def _assert_dry_run_output(self, result: subprocess.CompletedProcess[str]) -> str:
        combined = f"{result.stdout}\n{result.stderr}"
        self.assertEqual(result.returncode, 0, f"--dry-run failed:\n{combined}")

        for expected_token in (
            "ogr2ogr",
            "PostgreSQL",
            "SCHEMA=raw",
            "FID=id",
            "GEOMETRY_NAME=geom",
            "LAUNDER=YES",
            "OVERWRITE=YES",
            "PROMOTE_TO_MULTI",
            "EPSG:7844",
            "-overwrite",
        ):
            self.assertIn(
                expected_token,
                combined,
                f"Expected '{expected_token}' in --dry-run output:\n{combined}",
            )
        for layer_name in ("planning_zones", "planning_overlays"):
            self.assertRegex(
                combined,
                rf"-nln['\",\s]+{layer_name}\b",
                f"Expected '-nln {layer_name}' in --dry-run output:\n{combined}",
            )
        return combined

    def test_loader_script_exists(self) -> None:
        self.assertTrue(LOADER_SCRIPT.is_file(), f"Missing {LOADER_SCRIPT}")

    def test_dry_run_synthetic_gpkgs_builds_ogr2ogr_commands_without_db_connection(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg = _create_synthetic_gpkg(
                tmp / "zones.gpkg", layer_name="planning_zones", epsg=7844
            )
            overlays_gpkg = _create_synthetic_gpkg(
                tmp / "overlays.gpkg", layer_name="planning_overlays", epsg=7844
            )

            # Point --pg-dsn at a closed port to verify --dry-run does not open a TCP socket.
            result = _run_loader(
                [
                    "--zones-gpkg",
                    str(zones_gpkg),
                    "--overlays-gpkg",
                    str(overlays_gpkg),
                    "--pg-dsn",
                    "postgresql://gis:gis@127.0.0.1:59999/vicgis",
                    "--dry-run",
                ]
            )
            self._assert_dry_run_output(result)

    @unittest.skipUnless(
        ZONES_GPKG.is_file() and OVERLAYS_GPKG.is_file(),
        "Real Bendigo GeoPackages not present",
    )
    def test_dry_run_real_gpkgs_builds_ogr2ogr_commands_without_db_connection(self) -> None:
        self.assertTrue(ZONES_GPKG.is_file(), f"Missing real zones GPKG: {ZONES_GPKG}")
        self.assertTrue(OVERLAYS_GPKG.is_file(), f"Missing real overlays GPKG: {OVERLAYS_GPKG}")

        # Point --pg-dsn at a closed port to verify --dry-run does not attempt a TCP connection.
        result = _run_loader(
            [
                "--zones-gpkg",
                str(ZONES_GPKG),
                "--overlays-gpkg",
                str(OVERLAYS_GPKG),
                "--pg-dsn",
                "postgresql://gis:gis@127.0.0.1:59999/vicgis",
                "--dry-run",
            ]
        )
        self._assert_dry_run_output(result)

    def test_default_dsn_matches_docker_compose(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zones_gpkg = _create_synthetic_gpkg(
                tmp / "zones.gpkg", layer_name="planning_zones", epsg=7844
            )
            overlays_gpkg = _create_synthetic_gpkg(
                tmp / "overlays.gpkg", layer_name="planning_overlays", epsg=7844
            )
            result = _run_loader(
                [
                    "--zones-gpkg",
                    str(zones_gpkg),
                    "--overlays-gpkg",
                    str(overlays_gpkg),
                    "--dry-run",
                ],
                clear_dsn_env=True,
            )
            combined = self._assert_dry_run_output(result)
            self.assertIn(
                "vicgis",
                combined,
                f"Expected default DB 'vicgis' in dry-run output:\n{combined}",
            )
            self.assertIn(
                "5432",
                combined,
                f"Expected default port '5432' in dry-run output:\n{combined}",
            )

    def test_preflight_rejects_missing_file(self) -> None:
        self.assertTrue(LOADER_SCRIPT.is_file(), f"Missing {LOADER_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            missing_gpkg = tmp / "does_not_exist.gpkg"
            valid_overlays = _create_synthetic_gpkg(
                tmp / "overlays.gpkg", layer_name="planning_overlays", epsg=7844
            )
            result = _run_loader(
                [
                    "--zones-gpkg",
                    str(missing_gpkg),
                    "--overlays-gpkg",
                    str(valid_overlays),
                    "--dry-run",
                ]
            )
            combined = f"{result.stdout}\n{result.stderr}"
            self.assertNotEqual(result.returncode, 0, "Expected non-zero exit for missing file")
            self.assertRegex(combined.lower(), r"not found|does not exist|missing|no such")

    def test_preflight_rejects_missing_layer(self) -> None:
        self.assertTrue(LOADER_SCRIPT.is_file(), f"Missing {LOADER_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            valid_zones = _create_synthetic_gpkg(
                tmp / "zones.gpkg", layer_name="planning_zones", epsg=7844
            )
            valid_overlays = _create_synthetic_gpkg(
                tmp / "overlays.gpkg", layer_name="planning_overlays", epsg=7844
            )
            wrong_layer_gpkg = _create_synthetic_gpkg(
                tmp / "wrong_layer.gpkg", layer_name="wrong_layer", epsg=7844
            )
            cases = [
                (
                    "zones",
                    ["--zones-gpkg", str(wrong_layer_gpkg), "--overlays-gpkg", str(valid_overlays)],
                    "planning_zones",
                ),
                (
                    "overlays",
                    ["--zones-gpkg", str(valid_zones), "--overlays-gpkg", str(wrong_layer_gpkg)],
                    "planning_overlays",
                ),
            ]
            for label, extra_args, expected_layer in cases:
                with self.subTest(target=label):
                    result = _run_loader([*extra_args, "--dry-run"])
                    combined = f"{result.stdout}\n{result.stderr}"
                    self.assertNotEqual(
                        result.returncode,
                        0,
                        f"Expected non-zero exit for missing {expected_layer}",
                    )
                    self.assertIn(expected_layer, combined)

    def test_preflight_rejects_wrong_srs_4326(self) -> None:
        self.assertTrue(LOADER_SCRIPT.is_file(), f"Missing {LOADER_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            valid_zones = _create_synthetic_gpkg(
                tmp / "zones.gpkg", layer_name="planning_zones", epsg=7844
            )
            valid_overlays = _create_synthetic_gpkg(
                tmp / "overlays.gpkg", layer_name="planning_overlays", epsg=7844
            )
            for label, flag, layer_name in (
                ("zones", "--zones-gpkg", "planning_zones"),
                ("overlays", "--overlays-gpkg", "planning_overlays"),
            ):
                with self.subTest(target=label):
                    bad_srs_gpkg = _create_synthetic_gpkg(
                        tmp / f"bad_srs_{label}.gpkg", layer_name=layer_name, epsg=4326
                    )
                    args = (
                        [
                            "--zones-gpkg",
                            str(bad_srs_gpkg),
                            "--overlays-gpkg",
                            str(valid_overlays),
                            "--dry-run",
                        ]
                        if flag == "--zones-gpkg"
                        else [
                            "--zones-gpkg",
                            str(valid_zones),
                            "--overlays-gpkg",
                            str(bad_srs_gpkg),
                            "--dry-run",
                        ]
                    )
                    result = _run_loader(args)
                    combined = f"{result.stdout}\n{result.stderr}"
                    self.assertNotEqual(
                        result.returncode,
                        0,
                        f"Expected non-zero exit for EPSG:4326 {label}",
                    )
                    self.assertRegex(combined, re.compile(r"7844|4326|SRS|CRS", re.IGNORECASE))


if __name__ == "__main__":
    unittest.main()
