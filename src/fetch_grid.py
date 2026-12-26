"""Download Geoscience Australia Electricity Infrastructure layers and load into PostGIS."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlparse

try:
    from osgeo import gdal, ogr, osr
except ImportError:  # pragma: no cover - surfaced with actionable error at runtime
    gdal = None  # type: ignore[assignment]
    ogr = None  # type: ignore[assignment]
    osr = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ZONES_GPKG = PROJECT_ROOT / "data" / "raw" / "bendigo_planning_zones.gpkg"
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_INIT_SQL = PROJECT_ROOT / "sql" / "00_init_schemas.sql"
DEFAULT_PG_DSN = "postgresql://gis:gis@localhost:5432/vicgis"
ENV_PG_DSN = "VICGIS_DSN"
HOMEBREW_PSQL_PATH = Path("/opt/homebrew/opt/libpq/bin/psql")

BASE_URL = (
    "https://services.ga.gov.au/gis/rest/services/"
    "Electricity_Infrastructure/MapServer"
)

OUT_SR = 7844  # GDA2020 geographic (storage standard)
DEFAULT_METRIC_SR = 7855  # GDA2020 / MGA Zone 55 (Greater Bendigo metric CRS)
DEFAULT_BUFFER_KM = 50.0
DEFAULT_CACHE_TTL_HOURS = 24.0
# Canonical Greater Bendigo LGA EPSG:7844 extent (from raw bendigo_planning_zones.gpkg)
# used as a deterministic fallback for data-free --dry-run runs.
DEFAULT_BENDIGO_EXTENT_7844: tuple[float, float, float, float] = (
    144.025905341895,
    -37.0603880846391,
    144.853569214982,
    -36.3852065278168,
)
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_METRE_UNIT_NAMES = frozenset({"metre", "meter", "metres", "meters"})


@dataclass(frozen=True)
class GridLayerSpec:
    """Metadata and OGR conversion settings for a GA Electricity Infrastructure layer."""

    name: str
    layer_id: int
    ogr_nlt: str
    voltage_field: str


LAYERS: dict[str, GridLayerSpec] = {
    "grid_substations": GridLayerSpec(
        name="grid_substations",
        layer_id=0,
        ogr_nlt="POINT",
        voltage_field="voltage_kv",
    ),
    "grid_transmission_lines": GridLayerSpec(
        name="grid_transmission_lines",
        layer_id=2,
        ogr_nlt="PROMOTE_TO_MULTI",
        voltage_field="capacity_kv",
    ),
}


@dataclass(frozen=True)
class GridValidationSummary:
    """Validation and attribute summary for a merged grid GeoPackage layer."""

    gpkg_path: Path
    layer_name: str
    srid: int
    feature_count: int
    geometry_type: str
    null_or_empty_geom_count: int
    invalid_geom_count: int
    voltage_field: str
    voltage_counts: dict[str, int]
    status_counts: dict[str, int]


@dataclass(frozen=True)
class FetchPagesResult:
    """Result returned by `fetch_grid_layer_pages` with exact page paths for merging."""

    feature_count: int
    query_hash: str
    page_paths: tuple[Path, ...]


def _require_osgeo() -> None:
    if gdal is None or ogr is None or osr is None:
        raise RuntimeError(
            "Python GDAL bindings (`osgeo.ogr` / `osgeo.osr`) are not available. "
            "Run with a Python environment that has GDAL installed."
        )
    gdal.UseExceptions()
    ogr.UseExceptions()
    osr.UseExceptions()


def _make_srs(epsg: int) -> Any:
    _require_osgeo()
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _make_validated_metric_srs(metric_srid: int) -> Any:
    """Build and verify a projected metre-unit CRS for metric buffering."""
    srs = _make_srs(metric_srid)
    if not srs.IsProjected():
        raise ValueError(
            f"metric_srid EPSG:{metric_srid} is not a projected CRS; "
            "provide a projected metre CRS such as EPSG:7855."
        )
    unit_name = (srs.GetLinearUnitsName() or "").strip().lower()
    if unit_name not in _METRE_UNIT_NAMES:
        raise ValueError(
            f"metric_srid EPSG:{metric_srid} uses linear unit {unit_name!r}; "
            "expected a metre-based projected CRS (e.g., EPSG:7855)."
        )
    return srs


def resolve_pg_dsn(pg_dsn: str | None = None) -> str:
    """Resolve PostgreSQL DSN from CLI arg, `VICGIS_DSN`, or default."""
    if pg_dsn is not None and pg_dsn.strip():
        return pg_dsn.strip()
    env_dsn = os.environ.get(ENV_PG_DSN, "").strip()
    if env_dsn:
        return env_dsn
    return DEFAULT_PG_DSN


def mask_dsn(text: str) -> str:
    """Redact passwords in PostgreSQL URIs, OGR `PG:` strings, or error messages."""
    masked = re.sub(
        r"(postgres(?:ql)?://[^:/@\s]+:)([^@\s]+)(@)",
        r"\1***\3",
        text,
    )
    masked = re.sub(
        r"(\bpassword\s*=\s*)(?:'(?:\\.|[^'])*'|\S+)",
        r"\1***",
        masked,
        flags=re.IGNORECASE,
    )
    return masked


def _format_pg_kv(key: str, value: str) -> str:
    if value == "" or any(ch.isspace() or ch in {"'", "\\"} for ch in value):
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
    for key, val in parse_qsl(parsed.query, keep_blank_values=True):
        if key:
            parts.append(_format_pg_kv(key, val))
    return "PG:" + " ".join(parts)


def dsn_to_libpq_dsn(pg_dsn: str) -> str:
    """Normalize a PostgreSQL URI or OGR `PG:` string for `psycopg` / `psql`."""
    stripped = pg_dsn.strip()
    if not stripped:
        raise ValueError("PostgreSQL DSN must not be empty.")
    if stripped.startswith("PG:"):
        conninfo = stripped[3:].strip()
        if not conninfo:
            raise ValueError("OGR 'PG:' connection string is empty.")
        return conninfo
    return stripped


def parse_bbox(raw_bbox: str) -> tuple[float, float, float, float]:
    """Parse and validate `min_lon,min_lat,max_lon,max_lat` in EPSG:7844 degrees."""
    parts = [part.strip() for part in raw_bbox.split(",")]
    if len(parts) != 4:
        raise ValueError(
            f"Invalid --bbox {raw_bbox!r}; expected 4 comma-separated floats "
            "'min_lon,min_lat,max_lon,max_lat'."
        )
    try:
        min_lon, min_lat, max_lon, max_lat = (float(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"Non-numeric --bbox value in {raw_bbox!r}.") from exc

    vals = (min_lon, min_lat, max_lon, max_lat)
    if not all(math.isfinite(v) for v in vals):
        raise ValueError(f"--bbox values must be finite numbers: {raw_bbox!r}.")
    if not (-180.0 <= min_lon < max_lon <= 180.0):
        raise ValueError(
            f"Invalid longitude bounds ({min_lon}, {max_lon}); "
            "expected -180 <= min_lon < max_lon <= 180."
        )
    if not (-90.0 <= min_lat < max_lat <= 90.0):
        raise ValueError(
            f"Invalid latitude bounds ({min_lat}, {max_lat}); "
            "expected -90 <= min_lat < max_lat <= 90."
        )
    return (min_lon, min_lat, max_lon, max_lat)


def buffer_extent_7844(
    extent_7844: tuple[float, float, float, float],
    buffer_km: float = DEFAULT_BUFFER_KM,
    metric_srid: int = DEFAULT_METRIC_SR,
) -> tuple[float, float, float, float]:
    """Buffer an EPSG:7844 extent `(min_lon, min_lat, max_lon, max_lat)` in a projected metre CRS."""
    _require_osgeo()
    if not math.isfinite(buffer_km) or buffer_km < 0.0:
        raise ValueError(f"buffer_km must be a non-negative finite number, got {buffer_km!r}.")

    min_lon, min_lat, max_lon, max_lat = extent_7844
    geo_srs = _make_srs(OUT_SR)
    metric_srs = _make_validated_metric_srs(metric_srid)
    tx_to_metric = osr.CoordinateTransformation(geo_srs, metric_srs)
    tx_to_geo = osr.CoordinateTransformation(metric_srs, geo_srs)

    mid_lon = (min_lon + max_lon) / 2.0
    mid_lat = (min_lat + max_lat) / 2.0
    sample_geo_pts = [
        (min_lon, min_lat),
        (min_lon, mid_lat),
        (min_lon, max_lat),
        (mid_lon, min_lat),
        (mid_lon, max_lat),
        (max_lon, min_lat),
        (max_lon, mid_lat),
        (max_lon, max_lat),
    ]
    metric_pts = [tx_to_metric.TransformPoint(lon, lat)[:2] for lon, lat in sample_geo_pts]
    buf_m = buffer_km * 1000.0
    min_x = min(pt[0] for pt in metric_pts) - buf_m
    max_x = max(pt[0] for pt in metric_pts) + buf_m
    min_y = min(pt[1] for pt in metric_pts) - buf_m
    max_y = max(pt[1] for pt in metric_pts) + buf_m

    mid_x = (min_x + max_x) / 2.0
    mid_y = (min_y + max_y) / 2.0
    buffered_metric_pts = [
        (min_x, min_y),
        (min_x, mid_y),
        (min_x, max_y),
        (mid_x, min_y),
        (mid_x, max_y),
        (max_x, min_y),
        (max_x, mid_y),
        (max_x, max_y),
    ]
    geo_pts = [tx_to_geo.TransformPoint(x, y)[:2] for x, y in buffered_metric_pts]
    return (
        round(min(pt[0] for pt in geo_pts), 6),
        round(min(pt[1] for pt in geo_pts), 6),
        round(max(pt[0] for pt in geo_pts), 6),
        round(max(pt[1] for pt in geo_pts), 6),
    )


def compute_buffered_bbox_7844(
    zones_gpkg: Path,
    layer_name: str = "planning_zones",
    buffer_km: float = DEFAULT_BUFFER_KM,
    metric_srid: int = DEFAULT_METRIC_SR,
) -> tuple[float, float, float, float]:
    """Expand an EPSG:7844 layer's bounding envelope by `buffer_km` in a projected metre CRS.

    Note: this expands the layer's rectangular bounding envelope (matching ArcGIS REST
    `esriGeometryEnvelope` queries) rather than buffering the exact LGA polygon boundary.
    Downstream PostGIS queries compute exact metric distances in `EPSG:7855`.
    """
    _require_osgeo()
    if not math.isfinite(buffer_km) or buffer_km < 0.0:
        raise ValueError(f"buffer_km must be a non-negative finite number, got {buffer_km!r}.")
    _make_validated_metric_srs(metric_srid)

    path = Path(zones_gpkg)
    if not path.is_file():
        raise FileNotFoundError(f"Reference zones GeoPackage not found: {path}")

    ds = None
    layer = None
    try:
        ds = ogr.Open(str(path), 0)
        if ds is None:
            raise ValueError(f"Failed to open GeoPackage {path} with OGR.")

        layer = ds.GetLayerByName(layer_name)
        if layer is None:
            raise ValueError(f"Layer {layer_name!r} not found in {path}.")

        srs = layer.GetSpatialRef()
        if srs is None:
            raise ValueError(f"Layer {layer_name!r} in {path} has no spatial reference.")
        srs_check = srs.Clone()
        srs_check.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        try:
            srs_check.AutoIdentifyEPSG()
        except RuntimeError:
            pass
        auth_name = srs_check.GetAuthorityName(None)
        auth_code = srs_check.GetAuthorityCode(None)
        if auth_name != "EPSG" or auth_code != str(OUT_SR):
            raise ValueError(
                f"Reference layer {layer_name!r} has SRS {auth_name}:{auth_code}, "
                f"expected EPSG:{OUT_SR}."
            )

        if layer.GetFeatureCount() <= 0:
            raise ValueError(f"Reference layer {layer_name!r} in {path} is empty.")

        min_lon, max_lon, min_lat, max_lat = layer.GetExtent()
    finally:
        layer = None
        ds = None

    return buffer_extent_7844(
        (min_lon, min_lat, max_lon, max_lat),
        buffer_km=buffer_km,
        metric_srid=metric_srid,
    )


def fetch_json(url: str, max_retries: int = 5, timeout: int = 90) -> dict[str, Any]:
    """Fetch JSON from an ArcGIS REST endpoint with exponential backoff on transient failures."""
    req = urllib.request.Request(url, headers={"User-Agent": "vic-solar-siting/0.2"})

    for attempt in range(max_retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if "error" in data:
                    raise RuntimeError(f"ArcGIS API error: {data['error']}")
                return data
        except urllib.error.HTTPError as exc:
            status_code = exc.code
            if status_code not in RETRYABLE_STATUS_CODES or attempt == max_retries - 1:
                raise
            exc.close()
            wait_s = 2 ** (attempt + 1)
            print(
                f"  HTTP {status_code}, retrying in {wait_s}s ({attempt + 1}/{max_retries})...",
                flush=True,
            )
            time.sleep(wait_s)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == max_retries - 1:
                raise
            wait_s = 2 ** (attempt + 1)
            print(
                f"  Network error ({exc}), retrying in {wait_s}s ({attempt + 1}/{max_retries})...",
                flush=True,
            )
            time.sleep(wait_s)

    raise RuntimeError("Exceeded maximum retries")


def is_valid_page(
    path: Path,
    max_age_hours: float | None = None,
    *,
    now: float | None = None,
) -> bool:
    """Return True when a cached EsriJSON page exists, is within TTL (if set), and is non-empty."""
    if max_age_hours is not None:
        if not math.isfinite(max_age_hours) or max_age_hours < 0.0:
            raise ValueError(
                f"max_age_hours must be a non-negative finite number, got {max_age_hours!r}."
            )
        if max_age_hours == 0.0:
            return False

    if not path.is_file():
        return False
    try:
        stat = path.stat()
    except OSError:
        return False
    if stat.st_size == 0:
        return False
    if max_age_hours is not None:
        current_ts = time.time() if now is None else now
        if current_ts - stat.st_mtime > max_age_hours * 3600.0:
            return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(payload.get("features"), list) and len(payload["features"]) > 0
    except (OSError, json.JSONDecodeError):
        return False


def _atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically to `path` via a same-directory temp file and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def compute_query_hash(
    base_url: str,
    layer_id: int,
    bbox: tuple[float, float, float, float],
    where: str,
    page_size: int,
) -> str:
    """Compute a deterministic short cache key covering endpoint, layer, bbox, filter, and page size."""
    norm_bbox = ",".join(f"{val:.6f}" for val in bbox)
    fingerprint = f"{base_url.rstrip('/')}|{layer_id}|{norm_bbox}|{where.strip()}|{page_size}"
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:12]


def _extract_feature_oid(feature: dict[str, Any]) -> int:
    attrs = feature.get("attributes")
    if not isinstance(attrs, dict):
        raise RuntimeError("ArcGIS feature payload is missing 'attributes' dict.")
    for key, value in attrs.items():
        if key.lower() == "objectid" and value is not None:
            return int(value)
    raise RuntimeError("ArcGIS feature payload is missing a non-null OBJECTID attribute.")


def build_query_params(
    bbox: tuple[float, float, float, float],
    where: str = "1=1",
    *,
    count_only: bool = False,
    offset: int = 0,
    page_size: int = 500,
) -> dict[str, str]:
    """Build deterministic ArcGIS REST query parameters in EPSG:7844."""
    geom_str = ",".join(f"{val:.6f}" for val in bbox)
    params: dict[str, str] = {
        "where": where,
        "geometry": geom_str,
        "geometryType": "esriGeometryEnvelope",
        "inSR": str(OUT_SR),
        "spatialRel": "esriSpatialRelIntersects",
        "f": "json",
    }
    if count_only:
        params["returnCountOnly"] = "true"
    else:
        params.update(
            {
                "outFields": "*",
                "outSR": str(OUT_SR),
                "orderByFields": "OBJECTID ASC",
                "resultOffset": str(offset),
                "resultRecordCount": str(page_size),
            }
        )
    return params


def fetch_grid_layer_pages(
    spec: GridLayerSpec,
    bbox: tuple[float, float, float, float],
    out_dir: Path,
    region_slug: str = "bendigo",
    where: str = "1=1",
    page_size: int = 500,
    max_retries: int = 5,
    force: bool = False,
    cache_ttl_hours: float = DEFAULT_CACHE_TTL_HOURS,
    base_url: str = BASE_URL,
) -> FetchPagesResult:
    """Fetch paginated EsriJSON pages with query-scoped cache keys, TTL freshness, and OID checks."""
    if page_size <= 0:
        raise ValueError(f"page_size must be positive, got {page_size!r}.")
    if not math.isfinite(cache_ttl_hours) or cache_ttl_hours < 0.0:
        raise ValueError(
            f"cache_ttl_hours must be a non-negative finite number, got {cache_ttl_hours!r}."
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    query_hash = compute_query_hash(
        base_url=base_url,
        layer_id=spec.layer_id,
        bbox=bbox,
        where=where,
        page_size=page_size,
    )
    prefix = f"{region_slug}_{spec.name}_{query_hash}_page_"
    now = time.time()

    refresh_all = force or cache_ttl_hours == 0.0
    if not refresh_all:
        # Avoid mixing pages across snapshots if any cached page for this query has expired.
        existing_pages = sorted(out_dir.glob(f"{prefix}*.esrijson"))
        if any(now - p.stat().st_mtime > cache_ttl_hours * 3600.0 for p in existing_pages):
            refresh_all = True
            print(
                f"[{spec.name}] Cached pages for key={query_hash} exceeded "
                f"TTL ({cache_ttl_hours:g}h); refreshing snapshot.",
                flush=True,
            )

    count_query = urllib.parse.urlencode(
        build_query_params(bbox=bbox, where=where, count_only=True)
    )
    count_resp = fetch_json(
        f"{base_url}/{spec.layer_id}/query?{count_query}",
        max_retries=max_retries,
    )
    total = int(count_resp["count"])
    print(
        f"[{spec.name}] Total features in bbox {bbox} (where={where!r}, key={query_hash}): "
        f"{total} (page_size={page_size}, cache_ttl={cache_ttl_hours:g}h)",
        flush=True,
    )
    if total == 0:
        if refresh_all:
            for stale in out_dir.glob(f"{prefix}*.esrijson"):
                stale.unlink(missing_ok=True)
        return FetchPagesResult(feature_count=0, query_hash=query_hash, page_paths=())

    def _download_pages(target_dir: Path, use_cache: bool) -> list[Path]:
        fetched = 0
        page = 0
        seen_oids: set[int] = set()
        downloaded: list[Path] = []

        while fetched < total:
            page_path = target_dir / f"{prefix}{page:03d}.esrijson"

            if use_cache and is_valid_page(page_path, max_age_hours=cache_ttl_hours, now=now):
                payload = json.loads(page_path.read_text(encoding="utf-8"))
                features = payload["features"]
                from_cache = True
            else:
                page_query = urllib.parse.urlencode(
                    build_query_params(
                        bbox=bbox,
                        where=where,
                        count_only=False,
                        offset=fetched,
                        page_size=page_size,
                    )
                )
                payload = fetch_json(
                    f"{base_url}/{spec.layer_id}/query?{page_query}",
                    max_retries=max_retries,
                )
                features = payload.get("features", [])
                if not features:
                    raise RuntimeError(
                        f"[{spec.name}] Incomplete download: API returned an empty page at "
                        f"offset {fetched} of expected {total} features."
                    )
                _atomic_write_text(page_path, json.dumps(payload))
                from_cache = False

            for feat in features:
                oid = _extract_feature_oid(feat)
                if oid in seen_oids:
                    raise RuntimeError(
                        f"[{spec.name}] Duplicate OBJECTID {oid} detected while paginating "
                        f"(page {page_path.name}); aborting to avoid corrupting merged output."
                    )
                seen_oids.add(oid)

            fetched += len(features)
            downloaded.append(page_path)
            page += 1
            action = "skipped" if from_cache else "saved"
            suffix = " (cached," if from_cache else " ("
            print(f"  {action} {page_path.name}{suffix} {fetched}/{total})", flush=True)

        if fetched != total or len(seen_oids) != total:
            raise RuntimeError(
                f"[{spec.name}] Count mismatch after pagination: expected {total} unique features, "
                f"got fetched={fetched}, unique_oids={len(seen_oids)}."
            )
        return downloaded

    if refresh_all:
        # Stage all refreshed pages in a temporary directory before publishing so an
        # interrupted multi-page refresh can never leave a mixed old/new snapshot in `out_dir`.
        with tempfile.TemporaryDirectory(
            dir=str(out_dir),
            prefix=f".{region_slug}_{spec.name}.tmp.",
        ) as stage_dir_str:
            staged_paths = _download_pages(Path(stage_dir_str), use_cache=False)
            published_paths: list[Path] = []
            for staged_path in staged_paths:
                final_path = out_dir / staged_path.name
                os.replace(staged_path, final_path)
                published_paths.append(final_path)

        keep_set = set(published_paths)
        for stale in out_dir.glob(f"{prefix}*.esrijson"):
            if stale not in keep_set:
                stale.unlink(missing_ok=True)
        page_paths = published_paths
    else:
        page_paths = _download_pages(out_dir, use_cache=True)

    return FetchPagesResult(
        feature_count=total,
        query_hash=query_hash,
        page_paths=tuple(page_paths),
    )


def merge_pages_to_gpkg(
    spec: GridLayerSpec,
    pages: Sequence[Path],
    out_gpkg: Path,
) -> Path:
    """Merge EsriJSON pages into a temporary EPSG:7844 GeoPackage, validate, then atomically replace."""
    page_list = [Path(p) for p in pages]
    if not page_list:
        raise FileNotFoundError(f"No downloaded pages provided for {spec.name}.")
    for p in page_list:
        if not p.is_file():
            raise FileNotFoundError(f"Expected EsriJSON page file not found: {p}")

    out_path = Path(out_gpkg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ogr2ogr_bin = shutil.which("ogr2ogr") or "ogr2ogr"

    # Stage inside a temporary directory on the same filesystem so any merge or
    # validation failure preserves an existing `out_gpkg` untouched.
    with tempfile.TemporaryDirectory(
        dir=str(out_path.parent),
        prefix=f".{out_path.stem}.tmp.",
    ) as tmp_dir:
        tmp_gpkg = Path(tmp_dir) / out_path.name
        for idx, page_path in enumerate(page_list):
            cmd = [ogr2ogr_bin, "-f", "GPKG"]
            if idx > 0:
                cmd.extend(["-update", "-append"])
            cmd.extend(
                [
                    "-nln",
                    spec.name,
                    "-nlt",
                    spec.ogr_nlt,
                    "-t_srs",
                    f"EPSG:{OUT_SR}",
                    str(tmp_gpkg),
                    str(page_path),
                ]
            )
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as exc:
                stderr = (exc.stderr or "").strip()
                raise RuntimeError(
                    f"`ogr2ogr` merge failed for {spec.name} on {page_path.name} "
                    f"(exit code {exc.returncode}): {stderr}"
                ) from exc

        # Validate the staged GeoPackage before atomically replacing `out_path`.
        summary = validate_grid_gpkg(tmp_gpkg, spec)
        if summary.null_or_empty_geom_count > 0 or summary.invalid_geom_count > 0:
            raise ValueError(
                f"Refusing to replace {out_path} with invalid {spec.name} output: "
                f"null_or_empty={summary.null_or_empty_geom_count}, "
                f"invalid={summary.invalid_geom_count}."
            )
        os.replace(tmp_gpkg, out_path)

    print(f"[{spec.name}] Merged {len(page_list)} page(s) -> {out_path}", flush=True)
    return out_path


def validate_grid_gpkg(gpkg_path: Path, spec: GridLayerSpec) -> GridValidationSummary:
    """Validate EPSG:7844 CRS, non-empty counts, geometry validity, and voltage/status profile."""
    _require_osgeo()
    path = Path(gpkg_path)
    if not path.is_file():
        raise FileNotFoundError(f"Grid GeoPackage not found: {path}")

    ds = None
    layer = None
    feature = None
    try:
        ds = ogr.Open(str(path), 0)
        if ds is None:
            raise ValueError(f"Failed to open GeoPackage {path} with OGR.")

        layer = ds.GetLayerByName(spec.name)
        if layer is None:
            available = [ds.GetLayerByIndex(i).GetName() for i in range(ds.GetLayerCount())]
            raise ValueError(
                f"Expected layer {spec.name!r} not found in {path}; available: {available}"
            )

        srs = layer.GetSpatialRef()
        if srs is None:
            raise ValueError(f"Layer {spec.name!r} in {path} has no spatial reference.")
        srs_check = srs.Clone()
        srs_check.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        try:
            srs_check.AutoIdentifyEPSG()
        except RuntimeError:
            pass
        auth_name = srs_check.GetAuthorityName(None)
        auth_code = srs_check.GetAuthorityCode(None)
        if auth_name != "EPSG" or auth_code != str(OUT_SR):
            raise ValueError(
                f"Layer {spec.name!r} in {path} has SRS {auth_name}:{auth_code}, "
                f"expected EPSG:{OUT_SR}."
            )

        feature_count = int(layer.GetFeatureCount())
        if feature_count <= 0:
            raise ValueError(f"Layer {spec.name!r} in {path} contains 0 features.")

        defn = layer.GetLayerDefn()
        field_map = {
            defn.GetFieldDefn(i).GetName().lower(): defn.GetFieldDefn(i).GetName()
            for i in range(defn.GetFieldCount())
        }
        voltage_col = field_map.get(spec.voltage_field.lower())
        status_col = field_map.get("status")

        null_or_empty = 0
        invalid_count = 0
        voltage_counter: Counter[str] = Counter()
        status_counter: Counter[str] = Counter()

        layer.ResetReading()
        for feature in layer:
            geom = feature.GetGeometryRef()
            if geom is None or geom.IsEmpty():
                null_or_empty += 1
            elif not geom.IsValid():
                invalid_count += 1

            v_val = feature.GetField(voltage_col) if voltage_col else None
            voltage_counter["NULL" if v_val is None else str(v_val)] += 1

            s_val = feature.GetField(status_col) if status_col else None
            status_counter["NULL" if s_val is None else str(s_val)] += 1

        geom_type = ogr.GeometryTypeToName(layer.GetGeomType())
        return GridValidationSummary(
            gpkg_path=path,
            layer_name=spec.name,
            srid=OUT_SR,
            feature_count=feature_count,
            geometry_type=geom_type,
            null_or_empty_geom_count=null_or_empty,
            invalid_geom_count=invalid_count,
            voltage_field=spec.voltage_field,
            voltage_counts=dict(sorted(voltage_counter.items())),
            status_counts=dict(sorted(status_counter.items())),
        )
    finally:
        feature = None
        layer = None
        ds = None


def build_ogr2ogr_postgis_command(
    gpkg_path: Path,
    spec: GridLayerSpec,
    pg_dsn: str,
    schema: str = "raw",
) -> list[str]:
    """Construct the canonical idempotent `ogr2ogr` command for loading a grid layer into PostGIS."""
    pg_ogr_dsn = dsn_to_ogr_pg_string(pg_dsn)
    return [
        "ogr2ogr",
        "-f",
        "PostgreSQL",
        pg_ogr_dsn,
        str(gpkg_path),
        spec.name,
        "-nln",
        spec.name,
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
        spec.ogr_nlt,
        "-t_srs",
        f"EPSG:{OUT_SR}",
        "-overwrite",
    ]


def redact_command(cmd: list[str]) -> list[str]:
    """Return a copy of a command list with DSN passwords redacted."""
    return [mask_dsn(part) for part in cmd]


def _find_psql_executable() -> str | None:
    on_path = shutil.which("psql")
    if on_path:
        return on_path
    if HOMEBREW_PSQL_PATH.is_file() and os.access(HOMEBREW_PSQL_PATH, os.X_OK):
        return str(HOMEBREW_PSQL_PATH)
    return None


def _ensure_raw_schema(pg_dsn: str, init_sql_path: Path = DEFAULT_INIT_SQL) -> str:
    """Apply `sql/00_init_schemas.sql` (idempotent) so `raw` schema and PostGIS exist."""
    sql_path = Path(init_sql_path)
    if not sql_path.is_file():
        raise FileNotFoundError(f"Schema init SQL file not found: {sql_path}")
    sql_text = sql_path.read_text(encoding="utf-8")
    libpq_dsn = dsn_to_libpq_dsn(pg_dsn)

    try:
        psycopg = importlib.import_module("psycopg")
    except ImportError:
        psycopg = None

    if psycopg is not None:
        try:
            with psycopg.connect(libpq_dsn, autocommit=True) as conn:
                conn.execute(sql_text)
            return "psycopg"
        except Exception as exc:
            raise RuntimeError(
                f"Failed to apply {sql_path} via psycopg ({mask_dsn(pg_dsn)}): "
                f"{mask_dsn(str(exc))}"
            ) from exc

    psql_bin = _find_psql_executable()
    if psql_bin is None:
        raise RuntimeError(
            "Neither Python package `psycopg` nor CLI `psql` is available to initialize PostGIS."
        )
    try:
        subprocess.run(
            [psql_bin, libpq_dsn, "-v", "ON_ERROR_STOP=1", "-f", str(sql_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = mask_dsn((exc.stderr or "").strip())
        raise RuntimeError(
            f"Failed to apply {sql_path} via psql ({mask_dsn(pg_dsn)}): "
            f"{stderr or f'exit code {exc.returncode}'}"
        ) from exc
    return f"psql ({psql_bin})"


def load_grid_gpkg_to_postgis(
    gpkg_path: Path,
    spec: GridLayerSpec,
    pg_dsn: str,
    init_sql_path: Path = DEFAULT_INIT_SQL,
    ensure_schema: bool = True,
) -> list[str]:
    """Validate a grid GeoPackage and load it idempotently into PostGIS `raw.<layer>`."""
    summary = validate_grid_gpkg(gpkg_path, spec)
    if summary.null_or_empty_geom_count > 0 or summary.invalid_geom_count > 0:
        raise ValueError(
            f"Refusing to load {spec.name}: found null_or_empty={summary.null_or_empty_geom_count}, "
            f"invalid={summary.invalid_geom_count}."
        )

    if ensure_schema:
        _ensure_raw_schema(pg_dsn=pg_dsn, init_sql_path=init_sql_path)

    cmd = build_ogr2ogr_postgis_command(gpkg_path=gpkg_path, spec=spec, pg_dsn=pg_dsn)
    ogr2ogr_bin = shutil.which("ogr2ogr")
    if ogr2ogr_bin is None:
        raise RuntimeError("`ogr2ogr` executable not found on PATH.")
    exec_cmd = [ogr2ogr_bin, *cmd[1:]]
    try:
        subprocess.run(exec_cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        stderr = mask_dsn((exc.stderr or "").strip())
        redacted = shlex.join(redact_command(exec_cmd))
        raise RuntimeError(
            f"`ogr2ogr` failed (exit code {exc.returncode}) for `{redacted}`: {stderr}"
        ) from exc
    return redact_command(cmd)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for GA Electricity Infrastructure ingestion."""
    parser = argparse.ArgumentParser(
        description=(
            "Fetch Geoscience Australia Electricity Infrastructure layers "
            "(Substations & Transmission Lines) in EPSG:7844 and optionally load into PostGIS."
        )
    )
    parser.add_argument(
        "--layer",
        choices=("all", *LAYERS.keys()),
        default="all",
        help="Which grid layer to process (default: all)",
    )
    parser.add_argument(
        "--region-slug",
        default="bendigo",
        help="Prefix slug for cached pages and output GeoPackages (default: bendigo)",
    )
    parser.add_argument(
        "--zones-gpkg",
        type=Path,
        default=DEFAULT_ZONES_GPKG,
        help=(
            "Reference EPSG:7844 zones GeoPackage for dynamic metric bbox "
            f"(default: {DEFAULT_ZONES_GPKG})"
        ),
    )
    parser.add_argument(
        "--buffer-km",
        type=float,
        default=DEFAULT_BUFFER_KM,
        help=(
            "Metric expansion in km applied to the reference zones bounding envelope "
            f"in --metric-srid (default: {DEFAULT_BUFFER_KM})"
        ),
    )
    parser.add_argument(
        "--metric-srid",
        type=int,
        default=DEFAULT_METRIC_SR,
        help=f"Metric projected CRS for buffering (default: {DEFAULT_METRIC_SR})",
    )
    parser.add_argument(
        "--bbox",
        default=None,
        help=(
            "Explicit EPSG:7844 bounding box 'min_lon,min_lat,max_lon,max_lat' "
            "(overrides --zones-gpkg)"
        ),
    )
    parser.add_argument(
        "--where",
        default="1=1",
        help="SQL WHERE clause for ArcGIS REST query (default: '1=1')",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=500,
        help="Records per ArcGIS REST request (default: 500)",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=5,
        help="Max retry attempts on transient HTTP/network errors (default: 5)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help=f"Output raw data directory (default: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download pages even if valid cached pages exist locally",
    )
    parser.add_argument(
        "--cache-ttl-hours",
        type=float,
        default=DEFAULT_CACHE_TTL_HOURS,
        help=(
            "Maximum age in hours before cached EsriJSON pages are refreshed; "
            f"set 0 to disable cache reuse (default: {DEFAULT_CACHE_TTL_HOURS:g})"
        ),
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help="Merge downloaded EsriJSON pages into EPSG:7844 GeoPackages",
    )
    parser.add_argument(
        "--load-postgis",
        action="store_true",
        help="Validate and load merged GeoPackages into PostGIS `raw.*` (implies --merge)",
    )
    parser.add_argument(
        "--pg-dsn",
        default=None,
        help=f"PostgreSQL DSN for --load-postgis (default: ${ENV_PG_DSN} or {DEFAULT_PG_DSN})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Print resolved bbox, query endpoints, and redacted PostGIS commands "
            "without network/DB calls"
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on success and 1 on error."""
    args = parse_args(argv)
    region_slug = re.sub(r"[^a-z0-9]+", "_", args.region_slug.lower()).strip("_") or "vic"

    try:
        if args.bbox is not None:
            bbox = parse_bbox(args.bbox)
        elif args.zones_gpkg.is_file():
            bbox = compute_buffered_bbox_7844(
                zones_gpkg=args.zones_gpkg,
                buffer_km=args.buffer_km,
                metric_srid=args.metric_srid,
            )
        elif args.dry_run:
            bbox = buffer_extent_7844(
                DEFAULT_BENDIGO_EXTENT_7844,
                buffer_km=args.buffer_km,
                metric_srid=args.metric_srid,
            )
        else:
            raise FileNotFoundError(
                f"Reference zones GeoPackage not found ({args.zones_gpkg}) "
                "and --bbox was not provided."
            )

        selected = (
            list(LAYERS.values()) if args.layer == "all" else [LAYERS[args.layer]]
        )
        pages_dir = args.out_dir / "ga_grid_pages"
        pg_dsn = resolve_pg_dsn(args.pg_dsn)
        should_merge = args.merge or args.load_postgis

        if args.dry_run:
            print(f"[DRY-RUN] Region slug: {region_slug}")
            print(f"[DRY-RUN] Resolved EPSG:{OUT_SR} bbox: {bbox}")
            for spec in selected:
                out_gpkg = args.out_dir / f"{region_slug}_{spec.name}.gpkg"
                query = urllib.parse.urlencode(
                    build_query_params(bbox=bbox, where=args.where, count_only=True)
                )
                print(
                    f"[DRY-RUN] Count URL ({spec.name}): "
                    f"{BASE_URL}/{spec.layer_id}/query?{query}"
                )
                if args.load_postgis:
                    cmd = redact_command(
                        build_ogr2ogr_postgis_command(
                            gpkg_path=out_gpkg,
                            spec=spec,
                            pg_dsn=pg_dsn,
                        )
                    )
                    print(f"[DRY-RUN] PostGIS CMD: {shlex.join(cmd)}")
            return 0

        schema_ready = False
        for spec in selected:
            fetch_res = fetch_grid_layer_pages(
                spec=spec,
                bbox=bbox,
                out_dir=pages_dir,
                region_slug=region_slug,
                where=args.where,
                page_size=args.page_size,
                max_retries=args.max_retries,
                force=args.force,
                cache_ttl_hours=args.cache_ttl_hours,
            )
            if fetch_res.feature_count == 0:
                print(
                    f"[{spec.name}] WARNING: 0 features returned for bbox {bbox}.",
                    flush=True,
                )
                continue

            if should_merge:
                out_gpkg = args.out_dir / f"{region_slug}_{spec.name}.gpkg"
                merge_pages_to_gpkg(
                    spec=spec,
                    pages=fetch_res.page_paths,
                    out_gpkg=out_gpkg,
                )
                summary = validate_grid_gpkg(out_gpkg, spec)
                print(
                    f"[VALIDATED] {summary.layer_name}: {summary.feature_count} features, "
                    f"EPSG:{summary.srid}, {summary.geometry_type}, "
                    f"invalid={summary.invalid_geom_count}, "
                    f"{summary.voltage_field}={summary.voltage_counts}, "
                    f"status={summary.status_counts}",
                    flush=True,
                )
                if args.load_postgis:
                    cmd_redacted = load_grid_gpkg_to_postgis(
                        gpkg_path=out_gpkg,
                        spec=spec,
                        pg_dsn=pg_dsn,
                        ensure_schema=not schema_ready,
                    )
                    schema_ready = True
                    print(f"[LOADED] {shlex.join(cmd_redacted)}", flush=True)

        return 0
    except Exception as exc:
        print(f"ERROR: {mask_dsn(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
