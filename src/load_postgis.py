"""Pre-flight validate Vicmap GeoPackages and load them into PostGIS `raw.*`."""

from __future__ import annotations

import argparse
import importlib
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

try:
    from osgeo import gdal, ogr, osr
except ImportError:  # pragma: no cover - surfaced with actionable error at runtime
    gdal = None  # type: ignore[assignment]
    ogr = None  # type: ignore[assignment]
    osr = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ZONES_GPKG = PROJECT_ROOT / "data" / "raw" / "bendigo_planning_zones.gpkg"
DEFAULT_OVERLAYS_GPKG = PROJECT_ROOT / "data" / "raw" / "bendigo_planning_overlays.gpkg"
DEFAULT_INIT_SQL = PROJECT_ROOT / "sql" / "00_init_schemas.sql"
DEFAULT_PG_DSN = "postgresql://gis:gis@localhost:5432/vicgis"
ENV_PG_DSN = "VICGIS_DSN"

EXPECTED_SRID = 7844
LAYER_PLANNING_ZONES = "planning_zones"
LAYER_PLANNING_OVERLAYS = "planning_overlays"
HOMEBREW_PSQL_PATH = Path("/opt/homebrew/opt/libpq/bin/psql")


@dataclass(frozen=True)
class LayerPreflightResult:
    """Summary of pre-flight GeoPackage layer validation."""

    gpkg_path: Path
    layer_name: str
    feature_count: int
    srid: int
    geometry_type: str


@dataclass(frozen=True)
class LoadSummary:
    """Outcome summary returned by `load_gpkg_to_postgis`."""

    dry_run: bool
    pg_dsn_masked: str
    init_sql_path: Path
    init_method: str | None
    preflight_results: tuple[LayerPreflightResult, ...]
    commands: tuple[list[str], ...]


def resolve_pg_dsn(pg_dsn: str | None = None) -> str:
    """Resolve PostGIS DSN from explicit CLI arg, `VICGIS_DSN` env var, or default."""
    if pg_dsn is not None and pg_dsn.strip():
        return pg_dsn.strip()
    env_dsn = os.environ.get(ENV_PG_DSN, "").strip()
    if env_dsn:
        return env_dsn
    return DEFAULT_PG_DSN


def mask_dsn(dsn: str) -> str:
    """Redact passwords from PostgreSQL URI or OGR `PG:` connection strings."""
    if dsn.startswith("PG:"):
        return re.sub(r"(password=)(\S+|'[^']*')", r"\1***", dsn)
    return re.sub(r"(postgres(?:ql)?://[^:/@]+:)([^@]+)(@)", r"\1***\3", dsn)


def _format_pg_kv(key: str, value: str) -> str:
    if any(ch.isspace() or ch in {"'", "\\"} for ch in value):
        escaped = value.replace("\\", "\\\\").replace("'", "\\'")
        return f"{key}='{escaped}'"
    return f"{key}={value}"


def dsn_to_ogr_pg_string(pg_dsn: str) -> str:
    """Convert a PostgreSQL URI (`postgresql://...`) to an OGR `PG:` connection string."""
    stripped = pg_dsn.strip()
    if not stripped:
        raise ValueError("PostgreSQL DSN must not be empty.")
    if stripped.startswith("PG:"):
        return stripped

    parsed = urlparse(stripped)
    if parsed.scheme not in {"postgresql", "postgres"}:
        raise ValueError(
            f"Unsupported DSN scheme {parsed.scheme!r}; expected 'postgresql://', "
            "'postgres://', or 'PG:...'."
        )

    dbname = parsed.path.lstrip("/")
    if not dbname:
        raise ValueError(f"PostgreSQL DSN is missing a database name: {mask_dsn(stripped)}")

    parts = [_format_pg_kv("dbname", unquote(dbname))]
    if parsed.hostname:
        parts.append(_format_pg_kv("host", parsed.hostname))
    if parsed.port is not None:
        parts.append(_format_pg_kv("port", str(parsed.port)))
    if parsed.username:
        parts.append(_format_pg_kv("user", unquote(parsed.username)))
    if parsed.password is not None:
        parts.append(_format_pg_kv("password", unquote(parsed.password)))
    return "PG:" + " ".join(parts)


def _require_osgeo() -> None:
    if gdal is None or ogr is None or osr is None:
        raise RuntimeError(
            "Python GDAL bindings (`osgeo.ogr` / `osgeo.osr`) are not available. "
            "Run with the system/Homebrew Python that includes GDAL."
        )
    gdal.UseExceptions()
    ogr.UseExceptions()
    osr.UseExceptions()


def validate_gpkg_layer(
    gpkg_path: Path,
    expected_layer: str,
    expected_srid: int = EXPECTED_SRID,
) -> LayerPreflightResult:
    """Verify GeoPackage exists, contains `expected_layer`, uses `EPSG:7844`, and is non-empty."""
    _require_osgeo()
    path = Path(gpkg_path)
    if not path.is_file():
        raise FileNotFoundError(f"GeoPackage file not found: {path}")

    try:
        ds = ogr.Open(str(path), 0)
    except RuntimeError as exc:
        raise ValueError(f"Failed to open GeoPackage {path}: {exc}") from exc

    if ds is None:
        raise ValueError(f"Failed to open GeoPackage {path} with OGR.")

    try:
        layer = ds.GetLayerByName(expected_layer)
        if layer is None:
            available = [
                ds.GetLayerByIndex(idx).GetName() for idx in range(ds.GetLayerCount())
            ]
            raise ValueError(
                f"Expected layer {expected_layer!r} not found in {path}; "
                f"available layers: {available}"
            )

        srs = layer.GetSpatialRef()
        if srs is None:
            raise ValueError(
                f"Layer {expected_layer!r} in {path} has no spatial reference system."
            )

        srs_check = srs.Clone()
        srs_check.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        srs_check.AutoIdentifyEPSG()
        auth_name = srs_check.GetAuthorityName(None)
        auth_code = srs_check.GetAuthorityCode(None)
        if auth_name != "EPSG" or auth_code != str(expected_srid):
            raise ValueError(
                f"Layer {expected_layer!r} in {path} has SRS {auth_name}:{auth_code}, "
                f"expected EPSG:{expected_srid}."
            )

        feature_count = layer.GetFeatureCount()
        if feature_count is None or feature_count <= 0:
            raise ValueError(
                f"Layer {expected_layer!r} in {path} contains 0 features "
                "(non-zero feature count required)."
            )

        geom_type = ogr.GeometryTypeToName(layer.GetGeomType())
        return LayerPreflightResult(
            gpkg_path=path,
            layer_name=expected_layer,
            feature_count=int(feature_count),
            srid=expected_srid,
            geometry_type=geom_type,
        )
    finally:
        ds = None


def build_ogr2ogr_command(
    gpkg_path: Path,
    layer_name: str,
    pg_dsn: str,
    schema: str = "raw",
    target_srid: int = EXPECTED_SRID,
) -> list[str]:
    """Construct the canonical `ogr2ogr` PostgreSQL ingestion command for a raw layer."""
    pg_ogr_dsn = dsn_to_ogr_pg_string(pg_dsn)
    return [
        "ogr2ogr",
        "-f",
        "PostgreSQL",
        pg_ogr_dsn,
        str(gpkg_path),
        layer_name,
        "-nln",
        layer_name,
        "-lco",
        f"SCHEMA={schema}",
        "-lco",
        "FID=id",
        "-lco",
        "GEOMETRY_NAME=geom",
        "-lco",
        "LAUNDER=YES",
        "-lco",
        "OVERWRITE=YES",
        "-nlt",
        "PROMOTE_TO_MULTI",
        "-t_srs",
        f"EPSG:{target_srid}",
        "-overwrite",
    ]


def redact_command(cmd: list[str]) -> list[str]:
    """Return a copy of an `ogr2ogr` command list with DSN passwords masked."""
    return [mask_dsn(part) for part in cmd]


def _find_psql_executable() -> str | None:
    on_path = shutil.which("psql")
    if on_path:
        return on_path
    if HOMEBREW_PSQL_PATH.is_file() and os.access(HOMEBREW_PSQL_PATH, os.X_OK):
        return str(HOMEBREW_PSQL_PATH)
    return None


def apply_init_sql(init_sql_path: Path, pg_dsn: str) -> str:
    """Apply `sql/00_init_schemas.sql` via `psycopg`, falling back to `psql`."""
    sql_path = Path(init_sql_path)
    if not sql_path.is_file():
        raise FileNotFoundError(f"Schema initialization SQL file not found: {sql_path}")

    sql_text = sql_path.read_text(encoding="utf-8")
    if not sql_text.strip():
        raise ValueError(f"Schema initialization SQL file is empty: {sql_path}")

    try:
        psycopg = importlib.import_module("psycopg")
    except ImportError:
        psycopg = None

    if psycopg is not None:
        try:
            with psycopg.connect(pg_dsn, autocommit=True) as conn:
                conn.execute(sql_text)
            return "psycopg"
        except Exception as exc:
            raise RuntimeError(
                f"Failed to apply {sql_path} via psycopg ({mask_dsn(pg_dsn)}): {exc}"
            ) from exc

    psql_bin = _find_psql_executable()
    if psql_bin is None:
        raise RuntimeError(
            "Neither Python package `psycopg` nor CLI `psql` is available to apply "
            f"{sql_path}. Install project dependencies (`pip install -e .`) or `libpq`."
        )

    try:
        subprocess.run(
            [psql_bin, pg_dsn, "-v", "ON_ERROR_STOP=1", "-f", str(sql_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        return f"psql ({psql_bin})"
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise RuntimeError(
            f"Failed to apply {sql_path} via psql ({mask_dsn(pg_dsn)}): "
            f"{stderr or f'exit code {exc.returncode}'}"
        ) from exc


def load_gpkg_to_postgis(
    zones_gpkg: Path = DEFAULT_ZONES_GPKG,
    overlays_gpkg: Path = DEFAULT_OVERLAYS_GPKG,
    pg_dsn: str | None = None,
    init_sql_path: Path = DEFAULT_INIT_SQL,
    dry_run: bool = False,
) -> LoadSummary:
    """Validate GeoPackages, build `ogr2ogr` commands, and optionally load PostGIS."""
    resolved_dsn = resolve_pg_dsn(pg_dsn)
    masked = mask_dsn(resolved_dsn)
    init_path = Path(init_sql_path)
    if not init_path.is_file():
        raise FileNotFoundError(f"Schema initialization SQL file not found: {init_path}")

    layer_specs = [
        (Path(zones_gpkg), LAYER_PLANNING_ZONES),
        (Path(overlays_gpkg), LAYER_PLANNING_OVERLAYS),
    ]
    preflight_results = tuple(
        validate_gpkg_layer(gpkg_path=gpkg_path, expected_layer=layer_name)
        for gpkg_path, layer_name in layer_specs
    )
    commands = tuple(
        build_ogr2ogr_command(gpkg_path=res.gpkg_path, layer_name=res.layer_name, pg_dsn=resolved_dsn)
        for res in preflight_results
    )

    if dry_run:
        return LoadSummary(
            dry_run=True,
            pg_dsn_masked=masked,
            init_sql_path=init_path,
            init_method=None,
            preflight_results=preflight_results,
            commands=commands,
        )

    ogr2ogr_bin = shutil.which("ogr2ogr")
    if ogr2ogr_bin is None:
        raise RuntimeError(
            "`ogr2ogr` executable not found on PATH. Install GDAL (e.g. `brew install gdal`)."
        )

    init_method = apply_init_sql(init_path, resolved_dsn)
    for cmd in commands:
        run_cmd = [ogr2ogr_bin, *cmd[1:]]
        try:
            subprocess.run(run_cmd, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            safe_cmd = shlex.join(redact_command(run_cmd))
            raise RuntimeError(
                f"`ogr2ogr` failed (exit code {exc.returncode}) for command `{safe_cmd}`: "
                f"{stderr or 'no stderr output'}"
            ) from exc

    return LoadSummary(
        dry_run=False,
        pg_dsn_masked=masked,
        init_sql_path=init_path,
        init_method=init_method,
        preflight_results=preflight_results,
        commands=commands,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the PostGIS GeoPackage loader."""
    parser = argparse.ArgumentParser(
        description="Validate Vicmap GeoPackages and load them into PostGIS `raw.*` tables."
    )
    parser.add_argument(
        "--zones-gpkg",
        type=Path,
        default=DEFAULT_ZONES_GPKG,
        help=f"Path to planning zones GeoPackage (default: {DEFAULT_ZONES_GPKG})",
    )
    parser.add_argument(
        "--overlays-gpkg",
        type=Path,
        default=DEFAULT_OVERLAYS_GPKG,
        help=f"Path to planning overlays GeoPackage (default: {DEFAULT_OVERLAYS_GPKG})",
    )
    parser.add_argument(
        "--pg-dsn",
        default=None,
        help=(
            f"PostgreSQL DSN (default: ${ENV_PG_DSN} env var or {DEFAULT_PG_DSN})"
        ),
    )
    parser.add_argument(
        "--init-sql",
        type=Path,
        default=DEFAULT_INIT_SQL,
        help=f"Path to PostGIS schema init SQL (default: {DEFAULT_INIT_SQL})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run pre-flight GeoPackage checks and print planned SQL/ogr2ogr commands only.",
    )
    return parser.parse_args(argv)


def _print_summary(summary: LoadSummary) -> None:
    mode = "DRY RUN" if summary.dry_run else "LOADED"
    print(f"[{mode}] Target PostGIS DSN: {summary.pg_dsn_masked}")
    print(f"[{mode}] Schema init SQL: {summary.init_sql_path}")
    if summary.init_method:
        print(f"[{mode}] Schema init method: {summary.init_method}")
    for res in summary.preflight_results:
        print(
            f"[PREFLIGHT OK] {res.layer_name}: {res.feature_count} features, "
            f"EPSG:{res.srid}, {res.geometry_type} ({res.gpkg_path})"
        )
    prefix = "[PLANNED CMD]" if summary.dry_run else "[EXECUTED CMD]"
    for cmd in summary.commands:
        print(f"{prefix} {shlex.join(redact_command(cmd))}")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on success and 1 on validation/load failure."""
    args = parse_args(argv)
    try:
        summary = load_gpkg_to_postgis(
            zones_gpkg=args.zones_gpkg,
            overlays_gpkg=args.overlays_gpkg,
            pg_dsn=args.pg_dsn,
            init_sql_path=args.init_sql,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    _print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
