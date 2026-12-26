"""Clip DEA 1-second Smoothed DEM (DEM-S) COG and derive EPSG:7855 slope and aspect rasters."""

from __future__ import annotations

import argparse
import hashlib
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
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import numpy as np
except ImportError:  # pragma: no cover - surfaced with actionable error at runtime
    np = None  # type: ignore[assignment]

try:
    from osgeo import gdal, ogr, osr
except ImportError:  # pragma: no cover - surfaced with actionable error at runtime
    gdal = None  # type: ignore[assignment]
    ogr = None  # type: ignore[assignment]
    osr = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ZONES_GPKG = PROJECT_ROOT / "data" / "raw" / "bendigo_planning_zones.gpkg"
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"
DEFAULT_PROCESSED_DIR = PROJECT_ROOT / "data" / "processed"

DEA_DEMS_COG_URL = (
    "https://dea-public-data.s3-ap-southeast-2.amazonaws.com/"
    "projects/elevation/ga_srtm_dem1sv1_0/dems1sv1_0.tif"
)

STORAGE_SR = 7844  # GDA2020 geographic (storage standard for vector/extent bounds)
DEFAULT_METRIC_SR = 7855  # GDA2020 / MGA Zone 55 (Greater Bendigo metric CRS)
DEFAULT_DEM_BUFFER_KM = 2.0  # Metric envelope padding to avoid 3x3 slope kernel edge loss
DEFAULT_RESOLUTION_M = 30.0  # Native ~1 arc-sec (~25-31 m in Victoria) aligned to 30 m grid
DEFAULT_NODATA = -9999.0
DEFAULT_CACHE_TTL_HOURS = 168.0  # 7 days for static SRTM DEM-S; set 0 to force refresh
DEFAULT_FLAT_SLOPE_PCT = 1.0  # Below 1% grade treated as flat terrain for aspect partitioning

# Canonical Greater Bendigo LGA EPSG:7844 extent (from raw bendigo_planning_zones.gpkg)
# used as a deterministic fallback for data-free --dry-run runs.
DEFAULT_BENDIGO_EXTENT_7844: tuple[float, float, float, float] = (
    144.025905341895,
    -37.0603880846391,
    144.853569214982,
    -36.3852065278168,
)

META_QUERY_HASH = "VIC_SOLAR_QUERY_HASH"
META_NATIVE_SHA256 = "VIC_SOLAR_NATIVE_SHA256"
META_DERIVE_HASH = "VIC_SOLAR_DERIVE_HASH"
META_BATCH_ID = "VIC_SOLAR_BATCH_ID"
META_BBOX_7844 = "VIC_SOLAR_BBOX_7844"
META_SOURCE = "VIC_SOLAR_SOURCE"

_METRE_UNIT_NAMES = frozenset({"metre", "meter", "metres", "meters"})


@dataclass(frozen=True)
class RasterValidationSummary:
    """Structural, CRS, and pixel summary for a validated single-band GeoTIFF raster."""

    path: Path
    srid: int | None
    is_projected: bool
    linear_unit: str
    width: int
    height: int
    pixel_size_x: float
    pixel_size_y: float
    nodata: float | None
    valid_pixels: int
    total_pixels: int
    valid_ratio: float
    min_value: float | None
    max_value: float | None
    mean_value: float | None
    metadata: dict[str, str]


@dataclass(frozen=True)
class TerrainSummary:
    """Aligned metric terrain profile across DEM, percent slope, and aspect rasters."""

    region_slug: str
    spatial_scope: str
    generated_at_utc: str
    source: str
    bbox_7844: tuple[float, float, float, float]
    metric_srid: int
    resolution_m: float
    native_dem_sha256: str
    derive_hash: str
    batch_id: str
    native_dem_path: str
    metric_dem_path: str
    slope_pct_path: str
    aspect_deg_path: str
    width: int
    height: int
    valid_pixels: int
    total_pixels: int
    valid_ratio: float
    elev_min_m: float
    elev_mean_m: float
    elev_p90_m: float
    elev_max_m: float
    slope_min_pct: float
    slope_mean_pct: float
    slope_p50_pct: float
    slope_p90_pct: float
    slope_max_pct: float
    pct_slope_le_3: float
    pct_slope_le_5: float
    pct_slope_gt_10: float
    flat_slope_threshold_pct: float
    pct_flat: float
    pct_north_sloped: float
    pct_south_sloped: float
    pct_east_west_sloped: float
    pct_favorable_flat_or_north: float


def _require_osgeo_and_numpy() -> None:
    if gdal is None or ogr is None or osr is None:
        raise RuntimeError(
            "Python GDAL bindings (`osgeo.gdal` / `osgeo.ogr` / `osgeo.osr`) are not available. "
            "Run with a Python environment that has GDAL installed."
        )
    if np is None:
        raise RuntimeError(
            "NumPy is required for raster terrain statistics (`band.ReadAsArray()`)."
        )
    gdal.UseExceptions()
    ogr.UseExceptions()
    osr.UseExceptions()


def _make_srs(epsg: int) -> Any:
    _require_osgeo_and_numpy()
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _make_validated_metric_srs(metric_srid: int) -> Any:
    """Build and verify a projected metre-unit CRS for metric buffering and terrain derivatives."""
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


def _identify_epsg(srs: Any) -> int | None:
    srs_check = srs.Clone()
    srs_check.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    try:
        srs_check.AutoIdentifyEPSG()
    except RuntimeError:
        pass
    auth_name = srs_check.GetAuthorityName(None)
    auth_code = srs_check.GetAuthorityCode(None)
    if auth_name == "EPSG" and auth_code is not None:
        try:
            return int(auth_code)
        except ValueError:
            return None
    return None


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
    buffer_km: float = DEFAULT_DEM_BUFFER_KM,
    metric_srid: int = DEFAULT_METRIC_SR,
) -> tuple[float, float, float, float]:
    """Expand an EPSG:7844 bounding envelope by `buffer_km` in a projected metre CRS."""
    _require_osgeo_and_numpy()
    if not math.isfinite(buffer_km) or buffer_km < 0.0:
        raise ValueError(f"buffer_km must be a non-negative finite number, got {buffer_km!r}.")

    min_lon, min_lat, max_lon, max_lat = extent_7844
    geo_srs = _make_srs(STORAGE_SR)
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
    buffer_km: float = DEFAULT_DEM_BUFFER_KM,
    metric_srid: int = DEFAULT_METRIC_SR,
) -> tuple[float, float, float, float]:
    """Expand an EPSG:7844 layer's bounding envelope by `buffer_km` in a projected metre CRS."""
    _require_osgeo_and_numpy()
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
        srid = _identify_epsg(srs)
        if srid != STORAGE_SR:
            raise ValueError(
                f"Reference layer {layer_name!r} has SRS EPSG:{srid}, expected EPSG:{STORAGE_SR}."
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


def normalize_dem_source(source: str) -> str:
    """Normalize an HTTPS COG URL to GDAL `/vsicurl/...`, or keep `/vsi*` / local paths."""
    stripped = source.strip()
    if not stripped:
        raise ValueError("DEM source must not be empty.")
    if stripped.startswith(("https://", "http://")):
        return f"/vsicurl/{stripped}"
    return stripped


def compute_file_sha256(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of a file's bytes."""
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def compute_clip_hash(source: str, bbox_7844: tuple[float, float, float, float]) -> str:
    """Compute a deterministic short cache key for a DEM source and EPSG:7844 clip window."""
    norm_source = normalize_dem_source(source)
    norm_bbox = ",".join(f"{val:.6f}" for val in bbox_7844)
    return hashlib.sha256(f"{norm_source}|{norm_bbox}".encode()).hexdigest()[:12]


def compute_derive_hash(
    native_content_hash: str,
    metric_srid: int,
    resolution_m: float,
    nodata: float = DEFAULT_NODATA,
) -> str:
    """Compute a deterministic provenance key bound to actual native DEM file content."""
    fingerprint = f"{native_content_hash}|{metric_srid}|{resolution_m:.4f}|{nodata:.4f}|bilinear|horn"
    return hashlib.sha256(fingerprint.encode()).hexdigest()[:12]


def _gdal_env(is_remote: bool) -> dict[str, str]:
    env = os.environ.copy()
    if is_remote:
        env.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
        env.setdefault("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif")
        env.setdefault("VSI_CACHE", "TRUE")
        env.setdefault("GDAL_HTTP_MULTIPLEX", "NO")
        env.setdefault("GDAL_HTTP_CONNECTTIMEOUT", "15")
        env.setdefault("GDAL_HTTP_TIMEOUT", "45")
        env.setdefault("GDAL_HTTP_MAX_RETRY", "5")
        env.setdefault("GDAL_HTTP_RETRY_DELAY", "2")
    return env


def _require_cli(tool_name: str) -> str:
    resolved = shutil.which(tool_name)
    if resolved is None:
        raise RuntimeError(f"Required GDAL CLI `{tool_name}` not found on PATH.")
    return resolved


def _run_gdal_cmd(cmd: list[str], *, is_remote: bool = False) -> None:
    try:
        subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            env=_gdal_env(is_remote=is_remote),
            timeout=300 if is_remote else 180,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"`{cmd[0]}` timed out after {exc.timeout}s for `{shlex.join(cmd)}`"
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise RuntimeError(
            f"`{cmd[0]}` failed (exit code {exc.returncode}) for `{shlex.join(cmd)}`: {stderr}"
        ) from exc


def _valid_pixel_mask(arr: Any, nodata: float | None) -> Any:
    valid = np.isfinite(arr)
    if nodata is not None and math.isfinite(nodata):
        if abs(nodata) > 1e10:
            valid &= ~np.isclose(arr, nodata, rtol=1e-6, atol=0.0)
        else:
            valid &= arr != nodata
    return valid


def validate_raster(
    raster_path: Path,
    *,
    expected_srid: int | None = None,
    require_projected_metres: bool = False,
    expected_resolution_m: float | None = None,
    min_valid_pixels: int = 1,
) -> RasterValidationSummary:
    """Validate GeoTIFF readability, CRS/unit invariants, resolution, and valid pixel values."""
    _require_osgeo_and_numpy()
    path = Path(raster_path)
    if not path.is_file():
        raise FileNotFoundError(f"Raster file not found: {path}")

    ds = None
    band = None
    try:
        ds = gdal.Open(str(path), gdal.GA_ReadOnly)
        if ds is None:
            raise ValueError(f"Failed to open GeoTIFF {path} with GDAL.")

        width = int(ds.RasterXSize)
        height = int(ds.RasterYSize)
        if width <= 0 or height <= 0 or ds.RasterCount < 1:
            raise ValueError(
                f"Invalid raster dimensions/bands for {path}: "
                f"{width}x{height}, bands={ds.RasterCount}."
            )

        srs = ds.GetSpatialRef()
        if srs is None:
            raise ValueError(f"Raster {path} has no spatial reference.")
        srid = _identify_epsg(srs)
        is_projected = bool(srs.IsProjected())
        linear_unit = (srs.GetLinearUnitsName() or "").strip().lower() if is_projected else "degree"

        if expected_srid is not None and srid != expected_srid:
            raise ValueError(
                f"Raster {path} has SRS EPSG:{srid}, expected EPSG:{expected_srid}."
            )
        if require_projected_metres:
            if not is_projected or linear_unit not in _METRE_UNIT_NAMES:
                raise ValueError(
                    f"Raster {path} must use a projected metre CRS, got "
                    f"EPSG:{srid} (projected={is_projected}, unit={linear_unit!r})."
                )

        gt = ds.GetGeoTransform()
        pixel_size_x = abs(float(gt[1]))
        pixel_size_y = abs(float(gt[5]))
        if not (
            math.isfinite(pixel_size_x)
            and math.isfinite(pixel_size_y)
            and pixel_size_x > 0.0
            and pixel_size_y > 0.0
        ):
            raise ValueError(
                f"Raster {path} has invalid pixel size ({pixel_size_x}, {pixel_size_y})."
            )
        if expected_resolution_m is not None:
            if not (
                math.isclose(pixel_size_x, expected_resolution_m, rel_tol=1e-3, abs_tol=1e-3)
                and math.isclose(pixel_size_y, expected_resolution_m, rel_tol=1e-3, abs_tol=1e-3)
            ):
                raise ValueError(
                    f"Raster {path} pixel size ({pixel_size_x}, {pixel_size_y}) "
                    f"does not match expected {expected_resolution_m} m."
                )

        band = ds.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        arr = band.ReadAsArray().astype(np.float64, copy=False)
        valid_mask = _valid_pixel_mask(arr, nodata)
        total_pixels = int(arr.size)
        valid_pixels = int(np.count_nonzero(valid_mask))
        if valid_pixels < min_valid_pixels:
            raise ValueError(
                f"Raster {path} has too few valid pixels: {valid_pixels} < {min_valid_pixels}."
            )

        valid_vals = arr[valid_mask]
        metadata = {str(k): str(v) for k, v in (ds.GetMetadata() or {}).items()}
        return RasterValidationSummary(
            path=path,
            srid=srid,
            is_projected=is_projected,
            linear_unit=linear_unit,
            width=width,
            height=height,
            pixel_size_x=round(pixel_size_x, 8),
            pixel_size_y=round(pixel_size_y, 8),
            nodata=None if nodata is None else float(nodata),
            valid_pixels=valid_pixels,
            total_pixels=total_pixels,
            valid_ratio=round(valid_pixels / total_pixels, 6),
            min_value=None if valid_pixels == 0 else float(np.min(valid_vals)),
            max_value=None if valid_pixels == 0 else float(np.max(valid_vals)),
            mean_value=None if valid_pixels == 0 else float(np.mean(valid_vals)),
            metadata=metadata,
        )
    finally:
        band = None
        ds = None


def build_clip_command(
    source: str,
    bbox_7844: tuple[float, float, float, float],
    out_tif: Path,
    gdal_translate_bin: str = "gdal_translate",
) -> list[str]:
    """Construct the lossless COG subset `gdal_translate` command for an EPSG:7844 window."""
    min_lon, min_lat, max_lon, max_lat = bbox_7844
    norm_source = normalize_dem_source(source)
    return [
        gdal_translate_bin,
        "-projwin",
        f"{min_lon:.6f}",
        f"{max_lat:.6f}",
        f"{max_lon:.6f}",
        f"{min_lat:.6f}",
        "-projwin_srs",
        f"EPSG:{STORAGE_SR}",
        "-co",
        "COMPRESS=DEFLATE",
        "-co",
        "PREDICTOR=3",
        "-co",
        "TILED=YES",
        norm_source,
        str(out_tif),
    ]


def build_metric_warp_command(
    native_tif: Path,
    out_tif: Path,
    *,
    metric_srid: int = DEFAULT_METRIC_SR,
    resolution_m: float = DEFAULT_RESOLUTION_M,
    nodata: float = DEFAULT_NODATA,
    gdalwarp_bin: str = "gdalwarp",
) -> list[str]:
    """Construct single-pass continuous `gdalwarp` into a projected metre CRS (e.g., EPSG:7855)."""
    return [
        gdalwarp_bin,
        "-t_srs",
        f"EPSG:{metric_srid}",
        "-tr",
        f"{resolution_m:g}",
        f"{resolution_m:g}",
        "-tap",
        "-r",
        "bilinear",
        "-ot",
        "Float32",
        "-dstnodata",
        f"{nodata:g}",
        "-co",
        "COMPRESS=DEFLATE",
        "-co",
        "PREDICTOR=3",
        "-co",
        "TILED=YES",
        str(native_tif),
        str(out_tif),
    ]


def build_slope_command(
    dem_metric_tif: Path,
    out_tif: Path,
    gdaldem_bin: str = "gdaldem",
) -> list[str]:
    """Construct `gdaldem slope` command in percent rise using Horn's algorithm."""
    return [
        gdaldem_bin,
        "slope",
        str(dem_metric_tif),
        str(out_tif),
        "-p",
        "-alg",
        "Horn",
        "-compute_edges",
        "-co",
        "COMPRESS=DEFLATE",
        "-co",
        "PREDICTOR=3",
        "-co",
        "TILED=YES",
    ]


def build_aspect_command(
    dem_metric_tif: Path,
    out_tif: Path,
    gdaldem_bin: str = "gdaldem",
) -> list[str]:
    """Construct `gdaldem aspect` command keeping flat pixels as NoData (not 0° North)."""
    return [
        gdaldem_bin,
        "aspect",
        str(dem_metric_tif),
        str(out_tif),
        "-alg",
        "Horn",
        "-compute_edges",
        "-co",
        "COMPRESS=DEFLATE",
        "-co",
        "PREDICTOR=3",
        "-co",
        "TILED=YES",
    ]


def _set_geotiff_metadata(path: Path, items: dict[str, str]) -> None:
    _require_osgeo_and_numpy()
    ds = None
    try:
        ds = gdal.Open(str(path), gdal.GA_Update)
        if ds is None:
            raise ValueError(f"Failed to open {path} for metadata tagging.")
        for key, value in items.items():
            ds.SetMetadataItem(key, value)
        ds.FlushCache()
    finally:
        ds = None


def _is_cached_raster_fresh(
    path: Path,
    *,
    meta_key: str,
    expected_hash: str,
    cache_ttl_hours: float,
    now: float,
    expected_srid: int | None = None,
    require_projected_metres: bool = False,
    expected_resolution_m: float | None = None,
) -> bool:
    if cache_ttl_hours <= 0.0 or not path.is_file():
        return False
    try:
        age_s = now - path.stat().st_mtime
    except OSError:
        return False
    if age_s > cache_ttl_hours * 3600.0:
        return False
    try:
        summary = validate_raster(
            path,
            expected_srid=expected_srid,
            require_projected_metres=require_projected_metres,
            expected_resolution_m=expected_resolution_m,
        )
    except (FileNotFoundError, ValueError, RuntimeError):
        return False
    return summary.metadata.get(meta_key) == expected_hash


def clip_dem_native(
    source: str,
    bbox_7844: tuple[float, float, float, float],
    out_tif: Path,
    *,
    force: bool = False,
    cache_ttl_hours: float = DEFAULT_CACHE_TTL_HOURS,
) -> tuple[Path, str, bool]:
    """Clip a lossless native DEM window via `gdal_translate` with TTL cache and atomic replace.

    Returns `(out_tif, clip_hash, was_refreshed)`.
    """
    _require_osgeo_and_numpy()
    if not math.isfinite(cache_ttl_hours) or cache_ttl_hours < 0.0:
        raise ValueError(
            f"cache_ttl_hours must be a non-negative finite number, got {cache_ttl_hours!r}."
        )

    norm_source = normalize_dem_source(source)
    is_remote = norm_source.startswith("/vsi")
    if not is_remote and not Path(norm_source).is_file():
        raise FileNotFoundError(f"Local DEM source not found: {norm_source}")

    out_path = Path(out_tif)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    clip_hash = compute_clip_hash(norm_source, bbox_7844)
    now = time.time()

    if not force and _is_cached_raster_fresh(
        out_path,
        meta_key=META_QUERY_HASH,
        expected_hash=clip_hash,
        cache_ttl_hours=cache_ttl_hours,
        now=now,
    ):
        print(
            f"[dem_native] Reusing cached clip {out_path.name} "
            f"(key={clip_hash}, ttl={cache_ttl_hours:g}h)",
            flush=True,
        )
        return out_path, clip_hash, False

    gdal_translate_bin = _require_cli("gdal_translate")
    print(
        f"[dem_native] Clipping bbox {bbox_7844} from {norm_source} (key={clip_hash})...",
        flush=True,
    )
    with tempfile.TemporaryDirectory(
        dir=str(out_path.parent),
        prefix=f".{out_path.stem}.tmp.",
    ) as tmp_dir:
        tmp_tif = Path(tmp_dir) / out_path.name
        cmd = build_clip_command(
            source=norm_source,
            bbox_7844=bbox_7844,
            out_tif=tmp_tif,
            gdal_translate_bin=gdal_translate_bin,
        )
        _run_gdal_cmd(cmd, is_remote=is_remote)
        bbox_str = ",".join(f"{v:.6f}" for v in bbox_7844)
        _set_geotiff_metadata(
            tmp_tif,
            {
                META_QUERY_HASH: clip_hash,
                META_BBOX_7844: bbox_str,
                META_SOURCE: norm_source,
            },
        )
        summary = validate_raster(tmp_tif, min_valid_pixels=1)
        os.replace(tmp_tif, out_path)

    print(
        f"[dem_native] Clipped {summary.width}x{summary.height} (EPSG:{summary.srid}, "
        f"valid={summary.valid_ratio:.1%}, elev=[{summary.min_value:.1f}, {summary.max_value:.1f}] m) "
        f"-> {out_path}",
        flush=True,
    )
    return out_path, clip_hash, True


def _backup_existing_file(src: Path, backup_dir: Path) -> Path | None:
    if not src.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / src.name
    try:
        os.link(src, backup_path)
    except OSError:
        shutil.copy2(src, backup_path)
    return backup_path


def _publish_raster_batch(
    staged_pairs: list[tuple[Path, Path]],
    backup_dir: Path,
) -> None:
    """Publish staged rasters and attempt full reverse rollback if any replacement fails."""
    backups: dict[Path, Path | None] = {
        target: _backup_existing_file(target, backup_dir) for _, target in staged_pairs
    }
    replaced: list[Path] = []
    try:
        for staged, target in staged_pairs:
            os.replace(staged, target)
            replaced.append(target)
    except BaseException as publish_exc:
        rollback_errors: list[str] = []
        for target in reversed(replaced):
            backup_path = backups.get(target)
            try:
                if backup_path is not None and backup_path.exists():
                    os.replace(backup_path, target)
                else:
                    target.unlink(missing_ok=True)
            except BaseException as rb_exc:
                rollback_errors.append(f"{target}: {rb_exc}")
        if rollback_errors:
            raise OSError(
                f"Batch publish failed ({publish_exc}) and rollback encountered errors: "
                + "; ".join(rollback_errors)
            ) from publish_exc
        raise


def _load_and_validate_aligned_rasters(
    dem_tif: Path,
    slope_tif: Path,
    aspect_tif: Path,
    *,
    metric_srid: int,
    expected_resolution_m: float | None = None,
    expected_native_sha256: str | None = None,
    expected_derive_hash: str | None = None,
    require_batch_metadata: bool = True,
) -> dict[str, Any]:
    """Open DEM, slope, and aspect once; validate CRS, alignment, batch metadata, and read arrays."""
    _require_osgeo_and_numpy()
    paths = (Path(dem_tif), Path(slope_tif), Path(aspect_tif))
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"Raster file not found: {path}")

    datasets: list[Any] = []
    try:
        arrays: list[Any] = []
        masks: list[Any] = []
        shapes: list[tuple[int, int]] = []
        gts: list[tuple[float, ...]] = []
        metas: list[dict[str, str]] = []
        nodatas: list[float | None] = []

        for idx, path in enumerate(paths):
            ds = gdal.Open(str(path), gdal.GA_ReadOnly)
            if ds is None:
                raise ValueError(f"Failed to open GeoTIFF {path} with GDAL.")
            datasets.append(ds)

            width = int(ds.RasterXSize)
            height = int(ds.RasterYSize)
            if width <= 0 or height <= 0 or ds.RasterCount < 1:
                raise ValueError(
                    f"Invalid raster dimensions/bands for {path}: "
                    f"{width}x{height}, bands={ds.RasterCount}."
                )

            srs = ds.GetSpatialRef()
            if srs is None:
                raise ValueError(f"Raster {path} has no spatial reference.")
            srid = _identify_epsg(srs)
            is_projected = bool(srs.IsProjected())
            linear_unit = (srs.GetLinearUnitsName() or "").strip().lower() if is_projected else "degree"
            if srid != metric_srid or not is_projected or linear_unit not in _METRE_UNIT_NAMES:
                raise ValueError(
                    f"Raster {path} must use projected metre CRS EPSG:{metric_srid}, got "
                    f"EPSG:{srid} (projected={is_projected}, unit={linear_unit!r})."
                )

            gt = tuple(float(v) for v in ds.GetGeoTransform())
            px_x = abs(gt[1])
            px_y = abs(gt[5])
            if not (math.isfinite(px_x) and math.isfinite(px_y) and px_x > 0.0 and px_y > 0.0):
                raise ValueError(f"Raster {path} has invalid pixel size ({px_x}, {px_y}).")
            if expected_resolution_m is not None and not (
                math.isclose(px_x, expected_resolution_m, rel_tol=1e-3, abs_tol=1e-3)
                and math.isclose(px_y, expected_resolution_m, rel_tol=1e-3, abs_tol=1e-3)
            ):
                raise ValueError(
                    f"Raster {path} pixel size ({px_x}, {px_y}) "
                    f"does not match expected {expected_resolution_m} m."
                )

            band = ds.GetRasterBand(1)
            nodata = band.GetNoDataValue()
            arr = band.ReadAsArray().astype(np.float64, copy=False)
            mask = _valid_pixel_mask(arr, nodata)
            min_valid = 0 if idx == 2 else 1  # Aspect may have 0 valid pixels on a 0% flat plane.
            if int(np.count_nonzero(mask)) < min_valid:
                raise ValueError(f"Raster {path} has 0 valid pixels.")

            shapes.append((width, height))
            gts.append(gt)
            metas.append({str(k): str(v) for k, v in (ds.GetMetadata() or {}).items()})
            arrays.append(arr)
            masks.append(mask)
            nodatas.append(None if nodata is None else float(nodata))

        if len(set(shapes)) != 1:
            raise ValueError(f"Terrain rasters do not share identical dimensions: {shapes}")
        for gt in gts[1:]:
            if not all(
                math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-6) for a, b in zip(gts[0], gt)
            ):
                raise ValueError(f"Terrain rasters do not share identical geotransforms: {gts}")

        batch_ids = [m.get(META_BATCH_ID, "") for m in metas]
        derive_hashes = [m.get(META_DERIVE_HASH, "") for m in metas]
        native_hashes = [m.get(META_NATIVE_SHA256, "") for m in metas]

        if require_batch_metadata or any(batch_ids):
            if not all(batch_ids) or len(set(batch_ids)) != 1:
                raise ValueError(
                    "Terrain rasters belong to missing or mismatched derivation batches: "
                    f"{batch_ids}"
                )
        if require_batch_metadata or any(derive_hashes):
            if not all(derive_hashes) or len(set(derive_hashes)) != 1:
                raise ValueError(
                    f"Terrain rasters have missing or mismatched derivation hashes: {derive_hashes}"
                )
        if require_batch_metadata or any(native_hashes):
            if not all(native_hashes) or len(set(native_hashes)) != 1:
                raise ValueError(
                    "Terrain rasters have missing or mismatched native source SHA-256 digests: "
                    f"{native_hashes}"
                )

        if expected_native_sha256 is not None and native_hashes[0] != expected_native_sha256:
            raise ValueError(
                "Derived terrain rasters do not match current native DEM content digest: "
                f"derived={native_hashes[0]!r}, current_native={expected_native_sha256!r}"
            )
        if expected_derive_hash is not None and derive_hashes[0] != expected_derive_hash:
            raise ValueError(
                "Derived terrain rasters do not match expected derivation hash: "
                f"derived={derive_hashes[0]!r}, expected={expected_derive_hash!r}"
            )

        return {
            "width": shapes[0][0],
            "height": shapes[0][1],
            "geotransform": gts[0],
            "derive_hash": derive_hashes[0],
            "batch_id": batch_ids[0],
            "native_sha256": native_hashes[0],
            "dem_arr": arrays[0],
            "dem_valid": masks[0],
            "slope_arr": arrays[1],
            "slope_valid": masks[1],
            "aspect_arr": arrays[2],
            "aspect_valid": masks[2],
            "nodatas": tuple(nodatas),
        }
    finally:
        datasets.clear()


def derive_metric_terrain_rasters(
    native_tif: Path,
    dem_metric_tif: Path,
    slope_pct_tif: Path,
    aspect_deg_tif: Path,
    *,
    clip_hash: str,
    metric_srid: int = DEFAULT_METRIC_SR,
    resolution_m: float = DEFAULT_RESOLUTION_M,
    nodata: float = DEFAULT_NODATA,
    force: bool = False,
) -> tuple[Path, Path, Path, bool]:
    """Derive aligned metric DEM, percent slope, and aspect rasters in one rollback-safe batch."""
    _require_osgeo_and_numpy()
    _make_validated_metric_srs(metric_srid)
    if not math.isfinite(resolution_m) or resolution_m <= 0.0:
        raise ValueError(f"resolution_m must be positive finite, got {resolution_m!r}.")
    native_path = Path(native_tif)
    if not native_path.is_file():
        raise FileNotFoundError(f"Native DEM raster not found: {native_path}")

    dem_out = Path(dem_metric_tif)
    slope_out = Path(slope_pct_tif)
    aspect_out = Path(aspect_deg_tif)
    if len({dem_out.parent.resolve(), slope_out.parent.resolve(), aspect_out.parent.resolve()}) != 1:
        raise ValueError(
            "All three derived terrain rasters must share the same output directory "
            "for atomic staging."
        )
    dem_out.parent.mkdir(parents=True, exist_ok=True)
    native_sha256 = compute_file_sha256(native_path)
    derive_hash = compute_derive_hash(
        native_content_hash=native_sha256,
        metric_srid=metric_srid,
        resolution_m=resolution_m,
        nodata=nodata,
    )

    if not force and all(p.is_file() for p in (dem_out, slope_out, aspect_out)):
        try:
            loaded = _load_and_validate_aligned_rasters(
                dem_out,
                slope_out,
                aspect_out,
                metric_srid=metric_srid,
                expected_resolution_m=resolution_m,
                expected_native_sha256=native_sha256,
                expected_derive_hash=derive_hash,
                require_batch_metadata=True,
            )
            cached_batch_id = loaded["batch_id"]
        except (FileNotFoundError, ValueError, RuntimeError):
            cached_batch_id = ""
        if bool(cached_batch_id):
            print(
                f"[terrain_metric] Reusing aligned EPSG:{metric_srid} rasters "
                f"(key={derive_hash}, batch={cached_batch_id})",
                flush=True,
            )
            return dem_out, slope_out, aspect_out, False

    gdalwarp_bin = _require_cli("gdalwarp")
    gdaldem_bin = _require_cli("gdaldem")
    batch_id = uuid.uuid4().hex[:12]
    batch_meta = {
        META_DERIVE_HASH: derive_hash,
        META_NATIVE_SHA256: native_sha256,
        META_QUERY_HASH: clip_hash,
        META_BATCH_ID: batch_id,
    }

    with tempfile.TemporaryDirectory(
        dir=str(dem_out.parent),
        prefix=f".{dem_out.stem}.tmp.",
    ) as tmp_dir:
        tmp_root = Path(tmp_dir)
        tmp_dem = tmp_root / dem_out.name
        tmp_slope = tmp_root / slope_out.name
        tmp_aspect = tmp_root / aspect_out.name

        warp_cmd = build_metric_warp_command(
            native_tif=native_path,
            out_tif=tmp_dem,
            metric_srid=metric_srid,
            resolution_m=resolution_m,
            nodata=nodata,
            gdalwarp_bin=gdalwarp_bin,
        )
        _run_gdal_cmd(warp_cmd)
        _set_geotiff_metadata(tmp_dem, batch_meta)

        _run_gdal_cmd(build_slope_command(tmp_dem, tmp_slope, gdaldem_bin=gdaldem_bin))
        _set_geotiff_metadata(tmp_slope, batch_meta)

        _run_gdal_cmd(build_aspect_command(tmp_dem, tmp_aspect, gdaldem_bin=gdaldem_bin))
        _set_geotiff_metadata(tmp_aspect, batch_meta)

        # Validate all three rasters, grid alignment, and matching batch metadata before publish.
        _load_and_validate_aligned_rasters(
            tmp_dem,
            tmp_slope,
            tmp_aspect,
            metric_srid=metric_srid,
            expected_resolution_m=resolution_m,
            expected_native_sha256=native_sha256,
            expected_derive_hash=derive_hash,
            require_batch_metadata=True,
        )

        _publish_raster_batch(
            [(tmp_dem, dem_out), (tmp_slope, slope_out), (tmp_aspect, aspect_out)],
            backup_dir=tmp_root / ".backup",
        )

    print(
        f"[terrain_metric] Derived aligned EPSG:{metric_srid} ({resolution_m:g} m) DEM, "
        f"slope %, and aspect (key={derive_hash}, batch={batch_id}) -> {dem_out.parent}",
        flush=True,
    )
    return dem_out, slope_out, aspect_out, True


def summarize_terrain_rasters(
    *,
    region_slug: str,
    source: str,
    bbox_7844: tuple[float, float, float, float],
    native_dem_path: Path,
    dem_metric_tif: Path,
    slope_pct_tif: Path,
    aspect_deg_tif: Path,
    metric_srid: int = DEFAULT_METRIC_SR,
    resolution_m: float = DEFAULT_RESOLUTION_M,
    nodata: float = DEFAULT_NODATA,
    flat_slope_threshold_pct: float = DEFAULT_FLAT_SLOPE_PCT,
    spatial_scope: str | None = None,
) -> TerrainSummary:
    """Compute aligned elevation, percent-slope, and Southern-Hemisphere aspect statistics."""
    _require_osgeo_and_numpy()
    if not math.isfinite(flat_slope_threshold_pct) or flat_slope_threshold_pct < 0.0:
        raise ValueError(
            f"flat_slope_threshold_pct must be non-negative finite, got {flat_slope_threshold_pct!r}"
        )
    native_path = Path(native_dem_path)
    if not native_path.is_file():
        raise FileNotFoundError(
            f"Native DEM raster required for provenance verification not found: {native_path}"
        )

    actual_native_sha256 = compute_file_sha256(native_path)
    expected_derive_hash = compute_derive_hash(
        native_content_hash=actual_native_sha256,
        metric_srid=metric_srid,
        resolution_m=resolution_m,
        nodata=nodata,
    )
    loaded = _load_and_validate_aligned_rasters(
        dem_metric_tif,
        slope_pct_tif,
        aspect_deg_tif,
        metric_srid=metric_srid,
        expected_resolution_m=resolution_m,
        expected_native_sha256=actual_native_sha256,
        expected_derive_hash=expected_derive_hash,
        require_batch_metadata=True,
    )

    width = loaded["width"]
    height = loaded["height"]
    derive_hash = loaded["derive_hash"]
    batch_id = loaded["batch_id"]
    dem_arr = loaded["dem_arr"]
    dem_valid = loaded["dem_valid"]
    slope_arr = loaded["slope_arr"]
    slope_valid = loaded["slope_valid"]
    aspect_arr = loaded["aspect_arr"]
    aspect_valid = loaded["aspect_valid"]

    common_valid = dem_valid & slope_valid
    total_pixels = int(dem_arr.size)
    valid_pixels = int(np.count_nonzero(common_valid))
    if valid_pixels == 0:
        raise ValueError("No overlapping valid pixels found across DEM and slope rasters.")

    elev = dem_arr[common_valid]
    slope = slope_arr[common_valid]
    aspect = aspect_arr[common_valid]
    aspect_ok = aspect_valid[common_valid]

    if float(np.min(slope)) < -1e-6:
        raise ValueError(f"Invalid negative slope detected: {float(np.min(slope))}")

    if np.any(aspect_ok):
        valid_aspects = aspect[aspect_ok]
        min_asp = float(np.min(valid_aspects))
        max_asp = float(np.max(valid_aspects))
        if min_asp < 0.0 or max_asp > 360.0:
            raise ValueError(
                f"Aspect values out of valid [0, 360] degree range: [{min_asp}, {max_asp}]"
            )

    pct_le_3 = 100.0 * float(np.mean(slope <= 3.0))
    pct_le_5 = 100.0 * float(np.mean(slope <= 5.0))
    pct_gt_10 = 100.0 * float(np.mean(slope > 10.0))

    # Flat terrain is determined strictly by slope (including true 0% planes where
    # gdaldem aspect legitimately outputs NoData even when flat_slope_threshold_pct == 0).
    # Non-flat pixels with missing/NoData aspect must fail DQ instead of being counted as flat.
    flat_mask = (slope < flat_slope_threshold_pct) | (slope <= 1e-6)
    missing_sloped_aspect = int(np.count_nonzero((~flat_mask) & (~aspect_ok)))
    if missing_sloped_aspect > 0:
        raise ValueError(
            f"Data quality failure: {missing_sloped_aspect} non-flat pixel(s) have "
            "missing/NoData aspect values."
        )

    north_mask = (~flat_mask) & ((aspect >= 315.0) | (aspect <= 45.0))
    south_mask = (~flat_mask) & (aspect >= 135.0) & (aspect <= 225.0)
    ew_mask = (~flat_mask) & (~north_mask) & (~south_mask)

    pct_flat = 100.0 * float(np.mean(flat_mask))
    pct_north = 100.0 * float(np.mean(north_mask))
    pct_south = 100.0 * float(np.mean(south_mask))
    pct_ew = 100.0 * float(np.mean(ew_mask))

    resolved_scope = spatial_scope or (
        "Study bounding box terrain baseline (regional raster extent; "
        "not candidate-site buildable area)"
    )
    return TerrainSummary(
        region_slug=region_slug,
        spatial_scope=resolved_scope,
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        source=normalize_dem_source(source),
        bbox_7844=bbox_7844,
        metric_srid=metric_srid,
        resolution_m=resolution_m,
        native_dem_sha256=actual_native_sha256,
        derive_hash=derive_hash,
        batch_id=batch_id,
        native_dem_path=str(native_path),
        metric_dem_path=str(dem_metric_tif),
        slope_pct_path=str(slope_pct_tif),
        aspect_deg_path=str(aspect_deg_tif),
        width=width,
        height=height,
        valid_pixels=valid_pixels,
        total_pixels=total_pixels,
        valid_ratio=round(valid_pixels / total_pixels, 6),
        elev_min_m=round(float(np.min(elev)), 2),
        elev_mean_m=round(float(np.mean(elev)), 2),
        elev_p90_m=round(float(np.percentile(elev, 90)), 2),
        elev_max_m=round(float(np.max(elev)), 2),
        slope_min_pct=round(float(np.min(slope)), 3),
        slope_mean_pct=round(float(np.mean(slope)), 3),
        slope_p50_pct=round(float(np.percentile(slope, 50)), 3),
        slope_p90_pct=round(float(np.percentile(slope, 90)), 3),
        slope_max_pct=round(float(np.max(slope)), 3),
        pct_slope_le_3=round(pct_le_3, 2),
        pct_slope_le_5=round(pct_le_5, 2),
        pct_slope_gt_10=round(pct_gt_10, 2),
        flat_slope_threshold_pct=flat_slope_threshold_pct,
        pct_flat=round(pct_flat, 2),
        pct_north_sloped=round(pct_north, 2),
        pct_south_sloped=round(pct_south, 2),
        pct_east_west_sloped=round(pct_ew, 2),
        pct_favorable_flat_or_north=round(pct_flat + pct_north, 2),
    )


def _atomic_write_text(path: Path, content: str) -> None:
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
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for DEA 1s DEM-S clipping and metric terrain derivation."""
    parser = argparse.ArgumentParser(
        description=(
            "Clip Digital Earth Australia 1s Smoothed DEM (DEM-S) COG over a metric-padded "
            "study envelope and derive EPSG:7855 elevation, percent slope, and aspect rasters."
        )
    )
    parser.add_argument(
        "--source",
        default=DEA_DEMS_COG_URL,
        help=(
            "DEM source COG HTTPS URL, /vsicurl/ path, or local GeoTIFF path "
            f"(default: {DEA_DEMS_COG_URL})"
        ),
    )
    parser.add_argument(
        "--region-slug",
        default="bendigo",
        help="Output filename prefix slug (default: bendigo)",
    )
    parser.add_argument(
        "--zones-gpkg",
        type=Path,
        default=DEFAULT_ZONES_GPKG,
        help=(
            "Reference EPSG:7844 zones GeoPackage for dynamic bounding envelope "
            f"(default: {DEFAULT_ZONES_GPKG})"
        ),
    )
    parser.add_argument(
        "--buffer-km",
        type=float,
        default=DEFAULT_DEM_BUFFER_KM,
        help=(
            "Metric expansion in km applied to the reference zones bounding envelope "
            f"in --metric-srid (default: {DEFAULT_DEM_BUFFER_KM:g})"
        ),
    )
    parser.add_argument(
        "--metric-srid",
        type=int,
        default=DEFAULT_METRIC_SR,
        help=f"Projected metre CRS for warping and terrain derivatives (default: {DEFAULT_METRIC_SR})",
    )
    parser.add_argument(
        "--resolution-m",
        type=float,
        default=DEFAULT_RESOLUTION_M,
        help=f"Target metric pixel size in metres (default: {DEFAULT_RESOLUTION_M:g})",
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
        "--raw-dir",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help=f"Directory for cached native DEM clip (default: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--processed-dir",
        type=Path,
        default=DEFAULT_PROCESSED_DIR,
        help=f"Directory for derived metric rasters and summary JSON (default: {DEFAULT_PROCESSED_DIR})",
    )
    parser.add_argument(
        "--cache-ttl-hours",
        type=float,
        default=DEFAULT_CACHE_TTL_HOURS,
        help=(
            "Maximum age in hours before the cached native DEM clip is refreshed; "
            f"set 0 to disable cache reuse (default: {DEFAULT_CACHE_TTL_HOURS:g})"
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force re-clipping from source and re-deriving all metric terrain rasters",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved bbox, output paths, and GDAL commands without network or disk writes",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on success and 1 on error."""
    args = parse_args(argv)
    region_slug = re.sub(r"[^a-z0-9]+", "_", args.region_slug.lower()).strip("_") or "vic"

    try:
        _make_validated_metric_srs(args.metric_srid)
        if not math.isfinite(args.resolution_m) or args.resolution_m <= 0.0:
            raise ValueError(f"--resolution-m must be positive finite, got {args.resolution_m!r}.")
        if not math.isfinite(args.cache_ttl_hours) or args.cache_ttl_hours < 0.0:
            raise ValueError(
                f"--cache-ttl-hours must be non-negative finite, got {args.cache_ttl_hours!r}."
            )

        if args.bbox is not None:
            bbox = parse_bbox(args.bbox)
            scope_desc = (
                "Explicit --bbox bounding rectangle (regional raster extent; "
                "not candidate-site buildable area)"
            )
        elif args.zones_gpkg.is_file():
            bbox = compute_buffered_bbox_7844(
                zones_gpkg=args.zones_gpkg,
                buffer_km=args.buffer_km,
                metric_srid=args.metric_srid,
            )
            scope_desc = (
                f"Reference zones bounding envelope expanded by {args.buffer_km:g} km "
                f"in EPSG:{args.metric_srid} (regional terrain baseline; "
                "not candidate-site buildable area)"
            )
        elif args.dry_run:
            bbox = buffer_extent_7844(
                DEFAULT_BENDIGO_EXTENT_7844,
                buffer_km=args.buffer_km,
                metric_srid=args.metric_srid,
            )
            scope_desc = (
                f"Fallback Greater Bendigo envelope expanded by {args.buffer_km:g} km "
                f"in EPSG:{args.metric_srid} (regional terrain baseline; "
                "not candidate-site buildable area)"
            )
        else:
            raise FileNotFoundError(
                f"Reference zones GeoPackage not found ({args.zones_gpkg}) "
                "and --bbox was not provided."
            )

        native_tif = args.raw_dir / f"{region_slug}_dem_s_native.tif"
        dem_metric_tif = args.processed_dir / f"{region_slug}_dem_{args.metric_srid}.tif"
        slope_tif = args.processed_dir / f"{region_slug}_slope_pct_{args.metric_srid}.tif"
        aspect_tif = args.processed_dir / f"{region_slug}_aspect_deg_{args.metric_srid}.tif"
        summary_json = args.processed_dir / f"{region_slug}_dem_summary.json"

        if args.dry_run:
            warp_cmd = build_metric_warp_command(
                native_tif=native_tif,
                out_tif=dem_metric_tif,
                metric_srid=args.metric_srid,
                resolution_m=args.resolution_m,
            )
            print(f"[DRY-RUN] Region slug: {region_slug}")
            print(f"[DRY-RUN] Resolved EPSG:{STORAGE_SR} bbox: {bbox}")
            print(f"[DRY-RUN] Source: {normalize_dem_source(args.source)}")
            print(
                "[DRY-RUN] Clip CMD: "
                + shlex.join(build_clip_command(args.source, bbox, native_tif))
            )
            print(f"[DRY-RUN] Warp CMD: {shlex.join(warp_cmd)}")
            print(
                f"[DRY-RUN] Slope CMD: {shlex.join(build_slope_command(dem_metric_tif, slope_tif))}"
            )
            print(
                f"[DRY-RUN] Aspect CMD: {shlex.join(build_aspect_command(dem_metric_tif, aspect_tif))}"
            )
            print(f"[DRY-RUN] Summary JSON: {summary_json}")
            return 0

        native_path, actual_clip_hash, native_refreshed = clip_dem_native(
            source=args.source,
            bbox_7844=bbox,
            out_tif=native_tif,
            force=args.force,
            cache_ttl_hours=args.cache_ttl_hours,
        )
        dem_path, slope_path, aspect_path, _ = derive_metric_terrain_rasters(
            native_tif=native_path,
            dem_metric_tif=dem_metric_tif,
            slope_pct_tif=slope_tif,
            aspect_deg_tif=aspect_tif,
            clip_hash=actual_clip_hash,
            metric_srid=args.metric_srid,
            resolution_m=args.resolution_m,
            force=args.force or native_refreshed,
        )
        summary = summarize_terrain_rasters(
            region_slug=region_slug,
            source=args.source,
            bbox_7844=bbox,
            native_dem_path=native_path,
            dem_metric_tif=dem_path,
            slope_pct_tif=slope_path,
            aspect_deg_tif=aspect_path,
            metric_srid=args.metric_srid,
            resolution_m=args.resolution_m,
            spatial_scope=scope_desc,
        )
        _atomic_write_text(summary_json, json.dumps(asdict(summary), indent=2) + "\n")
        print(
            f"[SUMMARY] {region_slug}: elev=[{summary.elev_min_m}, {summary.elev_max_m}] m "
            f"(mean={summary.elev_mean_m} m), slope_mean={summary.slope_mean_pct}%, "
            f"p90={summary.slope_p90_pct}%, <=5%={summary.pct_slope_le_5}%, "
            f"flat_or_north={summary.pct_favorable_flat_or_north}% -> {summary_json}",
            flush=True,
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
