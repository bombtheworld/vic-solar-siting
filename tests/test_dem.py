"""Offline analytical, contract, and local parity tests for DEM-S ingestion and terrain derivatives."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from osgeo import gdal, osr

from src.fetch_dem import (
    DEFAULT_BENDIGO_EXTENT_7844,
    DEFAULT_NODATA,
    DEFAULT_PROCESSED_DIR,
    DEFAULT_RAW_DIR,
    DEFAULT_ZONES_GPKG,
    META_BATCH_ID,
    META_DERIVE_HASH,
    META_NATIVE_SHA256,
    buffer_extent_7844,
    clip_dem_native,
    compute_buffered_bbox_7844,
    compute_derive_hash,
    compute_file_sha256,
    derive_metric_terrain_rasters,
    normalize_dem_source,
    parse_bbox,
    summarize_terrain_rasters,
    validate_raster,
)

gdal.UseExceptions()
osr.UseExceptions()

REPO_ROOT = Path(__file__).resolve().parent.parent
FETCH_DEM_SCRIPT = REPO_ROOT / "src" / "fetch_dem.py"
REAL_NATIVE_DEM = DEFAULT_RAW_DIR / "bendigo_dem_s_native.tif"
REAL_METRIC_DEM = DEFAULT_PROCESSED_DIR / "bendigo_dem_7855.tif"
REAL_SLOPE_TIF = DEFAULT_PROCESSED_DIR / "bendigo_slope_pct_7855.tif"
REAL_ASPECT_TIF = DEFAULT_PROCESSED_DIR / "bendigo_aspect_deg_7855.tif"
REAL_SUMMARY_JSON = DEFAULT_PROCESSED_DIR / "bendigo_dem_summary.json"


def _make_srs(epsg: int) -> osr.SpatialReference:
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _write_synthetic_tif(
    path: Path,
    arr: np.ndarray,
    *,
    epsg: int,
    geotransform: tuple[float, float, float, float, float, float],
    nodata: float = DEFAULT_NODATA,
) -> Path:
    driver = gdal.GetDriverByName("GTiff")
    rows, cols = arr.shape
    ds = driver.Create(
        str(path),
        cols,
        rows,
        1,
        gdal.GDT_Float32,
        options=["COMPRESS=DEFLATE", "TILED=YES"],
    )
    band = None
    try:
        ds.SetGeoTransform(geotransform)
        ds.SetSpatialRef(_make_srs(epsg))
        band = ds.GetRasterBand(1)
        band.SetNoDataValue(nodata)
        band.WriteArray(arr.astype(np.float32))
        band.FlushCache()
        ds.FlushCache()
    finally:
        band = None
        ds = None
    return path


def _make_geographic_dem_4326(
    path: Path,
    *,
    slope_ns_pct: float = 0.0,
    base_elev_m: float = 200.0,
) -> Path:
    """Create a synthetic EPSG:4326 DEM over central Bendigo (~144.2..144.4, -36.8..-36.6).

    `slope_ns_pct`: elevation rise per 100 m moving NORTHWARD (projected in EPSG:7855).
      - Positive (`+5.0`): higher in the North -> surface faces SOUTH (`aspect ~ 180°`).
      - Negative (`-5.0`): higher in the South -> surface faces NORTH (`aspect ~ 0°/360°`).
      - Zero (`0.0`): perfectly flat plane (`slope == 0%`, `aspect == NoData`).
    """
    cols, rows = 80, 80
    px = 0.0025  # ~220-275 m pixels over 0.2 deg x 0.2 deg
    min_lon, max_lat = 144.20, -36.60
    gt = (min_lon, px, 0.0, max_lat, 0.0, -px)

    geo_srs = _make_srs(4326)
    metric_srs = _make_srs(7855)
    tx = osr.CoordinateTransformation(geo_srs, metric_srs)

    lons = min_lon + (np.arange(cols) + 0.5) * px
    lats = max_lat - (np.arange(rows) + 0.5) * px
    arr = np.empty((rows, cols), dtype=np.float32)

    _, y0 = tx.TransformPoint(float(lons[0]), float(lats[-1]))[:2]
    for r, lat in enumerate(lats):
        for c, lon in enumerate(lons):
            _, y = tx.TransformPoint(float(lon), float(lat))[:2]
            arr[r, c] = np.float32(base_elev_m + (slope_ns_pct / 100.0) * (y - y0))

    return _write_synthetic_tif(path, arr, epsg=4326, geotransform=gt, nodata=-3.4028235e38)


class TestDemHelpersAndValidation(unittest.TestCase):
    def test_source_normalization_and_bbox_crs_guards(self) -> None:
        self.assertEqual(
            normalize_dem_source("https://example.com/dem.tif"),
            "/vsicurl/https://example.com/dem.tif",
        )
        self.assertEqual(
            normalize_dem_source("/vsicurl/https://example.com/dem.tif"),
            "/vsicurl/https://example.com/dem.tif",
        )
        self.assertEqual(normalize_dem_source("/tmp/local.tif"), "/tmp/local.tif")
        with self.assertRaises(ValueError):
            normalize_dem_source("   ")

        self.assertEqual(parse_bbox("144.0,-37.1,144.9,-36.3"), (144.0, -37.1, 144.9, -36.3))
        for bad in ("144.9,-37.1,144.0,-36.3", "144.0,-37.1,nan,-36.3"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_bbox(bad)

        # Reject geographic CRSs as metric_srid.
        for bad_srid in (7844, 4326):
            with self.subTest(bad_srid=bad_srid):
                with self.assertRaises(ValueError):
                    buffer_extent_7844(
                        DEFAULT_BENDIGO_EXTENT_7844, buffer_km=2.0, metric_srid=bad_srid
                    )

    def test_validate_raster_rejects_wrong_srid_and_all_nodata(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            tif_4326 = _write_synthetic_tif(
                tmp / "geo.tif",
                np.full((10, 10), 200.0, dtype=np.float32),
                epsg=4326,
                geotransform=(144.2, 0.001, 0.0, -36.6, 0.0, -0.001),
            )
            with self.assertRaises(ValueError):
                validate_raster(tif_4326, expected_srid=7855, require_projected_metres=True)

            all_nodata = _write_synthetic_tif(
                tmp / "empty.tif",
                np.full((10, 10), DEFAULT_NODATA, dtype=np.float32),
                epsg=7855,
                geotransform=(250000.0, 30.0, 0.0, 5930000.0, 0.0, -30.0),
            )
            with self.assertRaises(ValueError):
                validate_raster(all_nodata, expected_srid=7855, require_projected_metres=True)


class TestAnalyticalSlopeAspectAndTransactions(unittest.TestCase):
    def test_analytical_tilted_planes_and_flat_plane_no_zero_for_flat_trap(self) -> None:
        """Prove exact percent slope, N vs S aspect polarity, and flat-vs-north separation."""
        bbox = (144.24, -36.76, 144.36, -36.64)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)

            # Case 1: +5% rise northward -> surface faces SOUTH (180°), slope = 5.0%.
            src_south = _make_geographic_dem_4326(tmp / "src_south.tif", slope_ns_pct=5.0)
            native_s, hash_s, refreshed_s = clip_dem_native(
                str(src_south), bbox, tmp / "native_s.tif"
            )
            self.assertTrue(refreshed_s)
            dem_s, slope_s, aspect_s, _ = derive_metric_terrain_rasters(
                native_s,
                tmp / "dem_s.tif",
                tmp / "slope_s.tif",
                tmp / "aspect_s.tif",
                clip_hash=hash_s,
                metric_srid=7855,
                resolution_m=100.0,
            )
            summary_s = summarize_terrain_rasters(
                region_slug="syn_south",
                source=str(src_south),
                bbox_7844=bbox,
                native_dem_path=native_s,
                dem_metric_tif=dem_s,
                slope_pct_tif=slope_s,
                aspect_deg_tif=aspect_s,
                metric_srid=7855,
                resolution_m=100.0,
            )
            self.assertAlmostEqual(summary_s.slope_mean_pct, 5.0, delta=0.15)
            self.assertGreater(summary_s.pct_south_sloped, 98.0)
            self.assertLess(summary_s.pct_north_sloped, 1.0)

            # Case 2: -5% rise northward (higher in South) -> faces NORTH (0°/360°), optimal in AU!
            src_north = _make_geographic_dem_4326(tmp / "src_north.tif", slope_ns_pct=-5.0)
            native_n, hash_n, _ = clip_dem_native(str(src_north), bbox, tmp / "native_n.tif")
            dem_n, slope_n, aspect_n, _ = derive_metric_terrain_rasters(
                native_n,
                tmp / "dem_n.tif",
                tmp / "slope_n.tif",
                tmp / "aspect_n.tif",
                clip_hash=hash_n,
                metric_srid=7855,
                resolution_m=100.0,
            )
            summary_n = summarize_terrain_rasters(
                region_slug="syn_north",
                source=str(src_north),
                bbox_7844=bbox,
                native_dem_path=native_n,
                dem_metric_tif=dem_n,
                slope_pct_tif=slope_n,
                aspect_deg_tif=aspect_n,
                metric_srid=7855,
                resolution_m=100.0,
            )
            self.assertAlmostEqual(summary_n.slope_mean_pct, 5.0, delta=0.15)
            self.assertGreater(summary_n.pct_north_sloped, 98.0)
            self.assertLess(summary_n.pct_south_sloped, 1.0)
            self.assertGreater(summary_n.pct_favorable_flat_or_north, 98.0)

            # Case 3: Perfectly flat plane -> slope == 0%, aspect is NoData -> 100% flat, 0% north!
            src_flat = _make_geographic_dem_4326(tmp / "src_flat.tif", slope_ns_pct=0.0)
            native_f, hash_f, _ = clip_dem_native(str(src_flat), bbox, tmp / "native_f.tif")
            dem_f, slope_f, aspect_f, _ = derive_metric_terrain_rasters(
                native_f,
                tmp / "dem_f.tif",
                tmp / "slope_f.tif",
                tmp / "aspect_f.tif",
                clip_hash=hash_f,
                metric_srid=7855,
                resolution_m=100.0,
            )
            summary_f = summarize_terrain_rasters(
                region_slug="syn_flat",
                source=str(src_flat),
                bbox_7844=bbox,
                native_dem_path=native_f,
                dem_metric_tif=dem_f,
                slope_pct_tif=slope_f,
                aspect_deg_tif=aspect_f,
                metric_srid=7855,
                resolution_m=100.0,
            )
            self.assertAlmostEqual(summary_f.slope_mean_pct, 0.0, delta=1e-4)
            self.assertEqual(summary_f.pct_flat, 100.0)
            self.assertEqual(summary_f.pct_north_sloped, 0.0)
            self.assertEqual(summary_f.pct_favorable_flat_or_north, 100.0)
            self.assertEqual(summary_f.pct_slope_le_5, 100.0)

    def test_clip_cache_query_hash_ttl_and_atomic_preservation_on_failure(self) -> None:
        bbox_a = (144.24, -36.76, 144.36, -36.64)
        bbox_b = (144.25, -36.75, 144.35, -36.65)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_tif = _make_geographic_dem_4326(tmp / "src.tif", slope_ns_pct=2.0, base_elev_m=150.0)
            out_native = tmp / "bendigo_dem_s_native.tif"

            # 1. Initial clip populates cache; second call with same bbox hits cache.
            _, hash_a, ref1 = clip_dem_native(str(src_tif), bbox_a, out_native, cache_ttl_hours=24.0)
            self.assertTrue(ref1)
            _, hash_a2, ref2 = clip_dem_native(str(src_tif), bbox_a, out_native, cache_ttl_hours=24.0)
            self.assertFalse(ref2)
            self.assertEqual(hash_a, hash_a2)

            # 2. Aging the cached clip past TTL triggers re-clip automatically.
            old_ts = time.time() - 30 * 3600
            os.utime(out_native, (old_ts, old_ts))
            _, _, ref_expired = clip_dem_native(str(src_tif), bbox_a, out_native, cache_ttl_hours=24.0)
            self.assertTrue(ref_expired)

            # 3. Changing bbox busts cache even when fresh (embedded query hash mismatch).
            _, hash_b, ref_bbox = clip_dem_native(
                str(src_tif), bbox_b, out_native, cache_ttl_hours=24.0
            )
            self.assertTrue(ref_bbox)
            self.assertNotEqual(hash_a, hash_b)

            # 4. Failed re-clip (e.g., bbox outside source extent) preserves existing GeoTIFF untouched.
            original_bytes = out_native.read_bytes()
            outside_bbox = (120.0, -30.0, 120.1, -29.9)
            with self.assertRaises((RuntimeError, ValueError)):
                clip_dem_native(str(src_tif), outside_bbox, out_native, force=True)
            self.assertEqual(out_native.read_bytes(), original_bytes)
            leftovers = [p.name for p in tmp.iterdir() if ".tmp." in p.name]
            self.assertEqual(leftovers, [])

    def test_derive_transaction_preserves_existing_rasters_when_aspect_step_fails(self) -> None:
        bbox = (144.24, -36.76, 144.36, -36.64)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_tif = _make_geographic_dem_4326(tmp / "src.tif", slope_ns_pct=3.0)
            native, clip_hash, _ = clip_dem_native(str(src_tif), bbox, tmp / "native.tif")
            proc_dir = tmp / "processed"
            dem_p = proc_dir / "dem.tif"
            slope_p = proc_dir / "slope.tif"
            aspect_p = proc_dir / "aspect.tif"

            derive_metric_terrain_rasters(
                native, dem_p, slope_p, aspect_p, clip_hash=clip_hash, resolution_m=100.0
            )
            orig_dem = dem_p.read_bytes()
            orig_slope = slope_p.read_bytes()
            orig_aspect = aspect_p.read_bytes()

            real_run = subprocess.run

            def fail_on_aspect(cmd: list[str], *args: object, **kwargs: object) -> object:
                if len(cmd) > 1 and cmd[1] == "aspect":
                    raise subprocess.CalledProcessError(1, cmd, stderr="simulated aspect failure")
                return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch("subprocess.run", side_effect=fail_on_aspect):
                with self.assertRaisesRegex(RuntimeError, "simulated aspect failure"):
                    derive_metric_terrain_rasters(
                        native,
                        dem_p,
                        slope_p,
                        aspect_p,
                        clip_hash=clip_hash,
                        resolution_m=50.0,
                        force=True,
                    )

            # All three previously published rasters must remain intact with zero temp dirs left.
            self.assertEqual(dem_p.read_bytes(), orig_dem)
            self.assertEqual(slope_p.read_bytes(), orig_slope)
            self.assertEqual(aspect_p.read_bytes(), orig_aspect)
            leftovers = [p.name for p in proc_dir.iterdir() if ".tmp." in p.name]
            self.assertEqual(leftovers, [])

    def test_dem1_refresh_derive_failure_then_normal_retry_recomputes_from_new_clip(self) -> None:
        """DEM-1 regression: same source path/bbox + updated elevation must not reuse stale terrain."""
        bbox = (144.24, -36.76, 144.36, -36.64)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_tif = tmp / "source_dem.tif"
            native_tif = tmp / "native.tif"
            proc_dir = tmp / "processed"
            dem_p = proc_dir / "dem.tif"
            slope_p = proc_dir / "slope.tif"
            aspect_p = proc_dir / "aspect.tif"

            # 1. Initial batch at base_elev_m=200.0.
            _make_geographic_dem_4326(src_tif, slope_ns_pct=2.0, base_elev_m=200.0)
            _, clip_hash_1, _ = clip_dem_native(str(src_tif), bbox, native_tif)
            _, _, _, derived_1 = derive_metric_terrain_rasters(
                native_tif, dem_p, slope_p, aspect_p, clip_hash=clip_hash_1, resolution_m=100.0
            )
            self.assertTrue(derived_1)
            summary_1 = summarize_terrain_rasters(
                region_slug="dem1",
                source=str(src_tif),
                bbox_7844=bbox,
                native_dem_path=native_tif,
                dem_metric_tif=dem_p,
                slope_pct_tif=slope_p,
                aspect_deg_tif=aspect_p,
                resolution_m=100.0,
            )

            # 2. Overwrite SAME source path +150 m with identical bbox, force re-clip, fail derive.
            _make_geographic_dem_4326(src_tif, slope_ns_pct=2.0, base_elev_m=350.0)
            _, clip_hash_2, ref_2 = clip_dem_native(str(src_tif), bbox, native_tif, force=True)
            self.assertTrue(ref_2)
            self.assertEqual(clip_hash_1, clip_hash_2)

            real_run = subprocess.run

            def fail_on_slope(cmd: list[str], *args: object, **kwargs: object) -> object:
                if len(cmd) > 1 and cmd[1] == "slope":
                    raise subprocess.CalledProcessError(1, cmd, stderr="simulated slope fail")
                return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch("subprocess.run", side_effect=fail_on_slope):
                with self.assertRaisesRegex(RuntimeError, "simulated slope fail"):
                    derive_metric_terrain_rasters(
                        native_tif,
                        dem_p,
                        slope_p,
                        aspect_p,
                        clip_hash=clip_hash_2,
                        resolution_m=100.0,
                        force=True,
                    )

            # 2b. DEM-2b check: before retry, summarizing old Batch A against updated native B MUST fail!
            with self.assertRaisesRegex(ValueError, "native DEM content digest"):
                summarize_terrain_rasters(
                    region_slug="dem1_stale_mix",
                    source=str(src_tif),
                    bbox_7844=bbox,
                    native_dem_path=native_tif,
                    dem_metric_tif=dem_p,
                    slope_pct_tif=slope_p,
                    aspect_deg_tif=aspect_p,
                    resolution_m=100.0,
                )

            # 3. Normal non-force retry: native clip hits cache, but derive MUST recompute!
            _, clip_hash_3, ref_3 = clip_dem_native(str(src_tif), bbox, native_tif, force=False)
            self.assertFalse(ref_3)
            _, _, _, derived_3 = derive_metric_terrain_rasters(
                native_tif,
                dem_p,
                slope_p,
                aspect_p,
                clip_hash=clip_hash_3,
                resolution_m=100.0,
                force=False,
            )
            self.assertTrue(derived_3)
            summary_3 = summarize_terrain_rasters(
                region_slug="dem1",
                source=str(src_tif),
                bbox_7844=bbox,
                native_dem_path=native_tif,
                dem_metric_tif=dem_p,
                slope_pct_tif=slope_p,
                aspect_deg_tif=aspect_p,
                resolution_m=100.0,
            )
            self.assertAlmostEqual(summary_3.elev_mean_m - summary_1.elev_mean_m, 150.0, delta=0.5)
            self.assertNotEqual(summary_3.derive_hash, summary_1.derive_hash)

            # 4. Subsequent unchanged run without force hits cache cleanly.
            _, _, _, derived_4 = derive_metric_terrain_rasters(
                native_tif,
                dem_p,
                slope_p,
                aspect_p,
                clip_hash=clip_hash_3,
                resolution_m=100.0,
                force=False,
            )
            self.assertFalse(derived_4)

    def test_dem2_publish_replace_failure_rolls_back_and_rejects_mixed_batch(self) -> None:
        """DEM-2 regression: 2nd/3rd os.replace failure restores old batch; reader rejects mix."""
        bbox = (144.24, -36.76, 144.36, -36.64)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_tif = tmp / "source_dem.tif"
            native_tif = tmp / "native.tif"
            proc_dir = tmp / "processed"
            dem_p = proc_dir / "dem.tif"
            slope_p = proc_dir / "slope.tif"
            aspect_p = proc_dir / "aspect.tif"

            # 1. Publish coherent Batch A (200 m, +2% south-facing).
            _make_geographic_dem_4326(src_tif, slope_ns_pct=2.0, base_elev_m=200.0)
            _, clip_hash, _ = clip_dem_native(str(src_tif), bbox, native_tif)
            derive_metric_terrain_rasters(
                native_tif, dem_p, slope_p, aspect_p, clip_hash=clip_hash, resolution_m=100.0
            )
            batch_a_dem = dem_p.read_bytes()
            batch_a_slope = slope_p.read_bytes()
            batch_a_aspect = aspect_p.read_bytes()
            batch_a_id = validate_raster(dem_p).metadata[META_BATCH_ID]
            batch_a_aspect_copy = tmp / "batch_a_aspect.tif"
            shutil.copy2(aspect_p, batch_a_aspect_copy)

            # 2. Update native source to Batch B (350 m, -6% north-facing).
            _make_geographic_dem_4326(src_tif, slope_ns_pct=-6.0, base_elev_m=350.0)
            _, clip_hash_b, _ = clip_dem_native(str(src_tif), bbox, native_tif, force=True)

            # 3. Inject OSError on 2nd (slope) and 3rd (aspect) publish replacements separately.
            real_replace = os.replace
            for fail_on_call in (2, 3):
                with self.subTest(fail_on_call=fail_on_call):
                    call_counter = {"n": 0}

                    def flaky_replace(src: object, dst: object) -> None:
                        call_counter["n"] += 1
                        if call_counter["n"] == fail_on_call:
                            raise OSError(f"simulated replace failure #{fail_on_call}")
                        real_replace(src, dst)  # type: ignore[arg-type]

                    with mock.patch("src.fetch_dem.os.replace", side_effect=flaky_replace):
                        with self.assertRaisesRegex(OSError, f"failure #{fail_on_call}"):
                            derive_metric_terrain_rasters(
                                native_tif,
                                dem_p,
                                slope_p,
                                aspect_p,
                                clip_hash=clip_hash_b,
                                resolution_m=100.0,
                            )

                    # Full previous batch must be restored intact with zero leftover temp dirs.
                    self.assertEqual(dem_p.read_bytes(), batch_a_dem)
                    self.assertEqual(slope_p.read_bytes(), batch_a_slope)
                    self.assertEqual(aspect_p.read_bytes(), batch_a_aspect)
                    self.assertEqual(validate_raster(dem_p).metadata[META_BATCH_ID], batch_a_id)
                    leftovers = [p.name for p in proc_dir.iterdir() if ".tmp." in p.name]
                    self.assertEqual(leftovers, [])

            # 4. Normal retry succeeds and publishes coherent Batch B.
            _, _, _, derived_b = derive_metric_terrain_rasters(
                native_tif, dem_p, slope_p, aspect_p, clip_hash=clip_hash_b, resolution_m=100.0
            )
            self.assertTrue(derived_b)
            dem_meta = validate_raster(dem_p).metadata
            slope_meta = validate_raster(slope_p).metadata
            aspect_meta = validate_raster(aspect_p, min_valid_pixels=0).metadata
            self.assertEqual(dem_meta[META_BATCH_ID], slope_meta[META_BATCH_ID])
            self.assertEqual(dem_meta[META_BATCH_ID], aspect_meta[META_BATCH_ID])
            self.assertNotEqual(dem_meta[META_BATCH_ID], batch_a_id)
            self.assertEqual(dem_meta[META_DERIVE_HASH], slope_meta[META_DERIVE_HASH])

            summary_b = summarize_terrain_rasters(
                region_slug="dem2",
                source=str(src_tif),
                bbox_7844=bbox,
                native_dem_path=native_tif,
                dem_metric_tif=dem_p,
                slope_pct_tif=slope_p,
                aspect_deg_tif=aspect_p,
                resolution_m=100.0,
            )
            self.assertAlmostEqual(summary_b.slope_p50_pct, 6.0, delta=0.05)
            self.assertAlmostEqual(summary_b.slope_mean_pct, 6.0, delta=0.25)
            self.assertGreater(summary_b.pct_north_sloped, 98.0)
            self.assertEqual(summary_b.batch_id, dem_meta[META_BATCH_ID])

            # 5. Simulate an externally corrupted mixed batch: reader MUST reject it loudly.
            shutil.copy2(batch_a_aspect_copy, aspect_p)
            with self.assertRaisesRegex(ValueError, "mismatched"):
                summarize_terrain_rasters(
                    region_slug="dem2_mix",
                    source=str(src_tif),
                    bbox_7844=bbox,
                    native_dem_path=native_tif,
                    dem_metric_tif=dem_p,
                    slope_pct_tif=slope_p,
                    aspect_deg_tif=aspect_p,
                    resolution_m=100.0,
                )

    def test_dem2a_summary_rejects_untagged_or_mismatched_metadata_rasters(self) -> None:
        """DEM-2a regression: summarize_terrain_rasters must reject missing batch/derive metadata."""
        bbox = (144.24, -36.76, 144.36, -36.64)
        gt = (250000.0, 100.0, 0.0, 5930000.0, 0.0, -100.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            native = _make_geographic_dem_4326(tmp / "native.tif", slope_ns_pct=0.0)
            native_sha = compute_file_sha256(native)
            good_hash = compute_derive_hash(native_sha, 7855, 100.0)

            dem_p = _write_synthetic_tif(
                tmp / "dem.tif", np.full((8, 8), 200.0, dtype=np.float32), epsg=7855, geotransform=gt
            )
            slope_p = _write_synthetic_tif(
                tmp / "slope.tif", np.full((8, 8), 0.0, dtype=np.float32), epsg=7855, geotransform=gt
            )
            aspect_p = _write_synthetic_tif(
                tmp / "aspect.tif",
                np.full((8, 8), DEFAULT_NODATA, dtype=np.float32),
                epsg=7855,
                geotransform=gt,
            )

            def _tag(path: Path, meta: dict[str, str]) -> None:
                ds = gdal.Open(str(path), gdal.GA_Update)
                try:
                    for k, v in meta.items():
                        ds.SetMetadataItem(k, v)
                    ds.FlushCache()
                finally:
                    ds = None

            # Case 1: all three rasters missing batch_id & derive_hash -> rejected.
            with self.assertRaisesRegex(ValueError, "missing or mismatched"):
                summarize_terrain_rasters(
                    region_slug="untagged",
                    source=str(native),
                    bbox_7844=bbox,
                    native_dem_path=native,
                    dem_metric_tif=dem_p,
                    slope_pct_tif=slope_p,
                    aspect_deg_tif=aspect_p,
                    resolution_m=100.0,
                )

            # Case 2: all three have batch_id and native_sha, but missing derive_hash -> rejected.
            for p in (dem_p, slope_p, aspect_p):
                _tag(p, {META_BATCH_ID: "batch1234567", META_NATIVE_SHA256: native_sha})
            with self.assertRaisesRegex(ValueError, "derivation hashes"):
                summarize_terrain_rasters(
                    region_slug="no_hash",
                    source=str(native),
                    bbox_7844=bbox,
                    native_dem_path=native,
                    dem_metric_tif=dem_p,
                    slope_pct_tif=slope_p,
                    aspect_deg_tif=aspect_p,
                    resolution_m=100.0,
                )

            # Case 3: same batch_id, but aspect has different derive_hash -> rejected.
            _tag(dem_p, {META_DERIVE_HASH: good_hash})
            _tag(slope_p, {META_DERIVE_HASH: good_hash})
            _tag(aspect_p, {META_DERIVE_HASH: "deadbeef0000"})
            with self.assertRaisesRegex(ValueError, "derivation hashes"):
                summarize_terrain_rasters(
                    region_slug="bad_hash",
                    source=str(native),
                    bbox_7844=bbox,
                    native_dem_path=native,
                    dem_metric_tif=dem_p,
                    slope_pct_tif=slope_p,
                    aspect_deg_tif=aspect_p,
                    resolution_m=100.0,
                )

            # Case 4: complete consistent tags matching native SHA-256 -> accepted cleanly.
            _tag(aspect_p, {META_DERIVE_HASH: good_hash})
            ok_summary = summarize_terrain_rasters(
                region_slug="valid_tagged",
                source=str(native),
                bbox_7844=bbox,
                native_dem_path=native,
                dem_metric_tif=dem_p,
                slope_pct_tif=slope_p,
                aspect_deg_tif=aspect_p,
                resolution_m=100.0,
            )
            self.assertEqual(ok_summary.batch_id, "batch1234567")
            self.assertEqual(ok_summary.native_dem_sha256, native_sha)
            self.assertEqual(len(ok_summary.native_dem_sha256), 64)

    def test_dem3_sloped_nodata_aspect_and_out_of_range_aspect_are_rejected(self) -> None:
        """DEM-3 regression: 0%/0.5% flat accepted; 6% sloped NoData or >360 deg aspect rejected."""
        bbox = (144.24, -36.76, 144.36, -36.64)
        gt = (250000.0, 100.0, 0.0, 5930000.0, 0.0, -100.0)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            native = _make_geographic_dem_4326(tmp / "native.tif", slope_ns_pct=0.0)
            native_sha = compute_file_sha256(native)
            dhash = compute_derive_hash(native_sha, 7855, 100.0)
            meta = {
                META_BATCH_ID: "dem3batch001",
                META_DERIVE_HASH: dhash,
                META_NATIVE_SHA256: native_sha,
            }

            def _make_triplet(name: str, slope_val: float, aspect_val: float) -> tuple[Path, Path, Path]:
                d = _write_synthetic_tif(
                    tmp / f"{name}_d.tif",
                    np.full((8, 8), 200.0, dtype=np.float32),
                    epsg=7855,
                    geotransform=gt,
                )
                s = _write_synthetic_tif(
                    tmp / f"{name}_s.tif",
                    np.full((8, 8), slope_val, dtype=np.float32),
                    epsg=7855,
                    geotransform=gt,
                )
                a = _write_synthetic_tif(
                    tmp / f"{name}_a.tif",
                    np.full((8, 8), aspect_val, dtype=np.float32),
                    epsg=7855,
                    geotransform=gt,
                )
                for p in (d, s, a):
                    ds = gdal.Open(str(p), gdal.GA_Update)
                    try:
                        for k, v in meta.items():
                            ds.SetMetadataItem(k, v)
                        ds.FlushCache()
                    finally:
                        ds = None
                return d, s, a

            # 1. 0% slope + NoData aspect -> 100% flat even when flat_slope_threshold_pct == 0.0.
            d0, s0, a0 = _make_triplet("flat0", 0.0, DEFAULT_NODATA)
            sum0 = summarize_terrain_rasters(
                region_slug="flat0",
                source=str(native),
                bbox_7844=bbox,
                native_dem_path=native,
                dem_metric_tif=d0,
                slope_pct_tif=s0,
                aspect_deg_tif=a0,
                resolution_m=100.0,
                flat_slope_threshold_pct=0.0,
            )
            self.assertEqual(sum0.pct_flat, 100.0)

            # 2. 0.5% slope under default 1.0% threshold -> 100% flat.
            d05, s05, a05 = _make_triplet("flat05", 0.5, 180.0)
            sum05 = summarize_terrain_rasters(
                region_slug="flat05",
                source=str(native),
                bbox_7844=bbox,
                native_dem_path=native,
                dem_metric_tif=d05,
                slope_pct_tif=s05,
                aspect_deg_tif=a05,
                resolution_m=100.0,
            )
            self.assertEqual(sum05.pct_flat, 100.0)
            self.assertEqual(sum05.pct_south_sloped, 0.0)

            # 3. 6% slope + NoData aspect -> MUST fail DQ (never counted as flat/favorable!).
            d6, s6, a6 = _make_triplet("sloped_nodata", 6.0, DEFAULT_NODATA)
            with self.assertRaisesRegex(ValueError, "non-flat pixel"):
                summarize_terrain_rasters(
                    region_slug="sloped_nodata",
                    source=str(native),
                    bbox_7844=bbox,
                    native_dem_path=native,
                    dem_metric_tif=d6,
                    slope_pct_tif=s6,
                    aspect_deg_tif=a6,
                    resolution_m=100.0,
                )

            # 4. Out-of-range aspect (400 deg) -> MUST fail DQ.
            d_bad, s_bad, a_bad = _make_triplet("bad_aspect", 6.0, 400.0)
            with self.assertRaisesRegex(ValueError, r"\[0, 360\]"):
                summarize_terrain_rasters(
                    region_slug="bad_aspect",
                    source=str(native),
                    bbox_7844=bbox,
                    native_dem_path=native,
                    dem_metric_tif=d_bad,
                    slope_pct_tif=s_bad,
                    aspect_deg_tif=a_bad,
                    resolution_m=100.0,
                )


class TestDemCliDryRunAndLocalRun(unittest.TestCase):
    def test_cli_dry_run_works_without_real_data_or_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_zones = Path(tmpdir) / "no_zones.gpkg"
            res = subprocess.run(
                [
                    sys.executable,
                    str(FETCH_DEM_SCRIPT),
                    "--zones-gpkg",
                    str(missing_zones),
                    "--buffer-km",
                    "2",
                    "--dry-run",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            combined = f"{res.stdout}\n{res.stderr}"
            self.assertEqual(res.returncode, 0, f"--dry-run failed:\n{combined}")
            self.assertIn("/vsicurl/https://dea-public-data.s3-ap-southeast-2.amazonaws.com/", combined)
            self.assertIn("EPSG:7855", combined)
            self.assertIn("-alg Horn", combined)
            self.assertNotIn("-zero_for_flat", combined)
            # Guard exact 2 km Bendigo envelope fallback bounds (covers southern Bendigo ~ -37.06).
            self.assertIn("(143.976581, -37.096677, 144.895045, -36.348911)", combined)

    def test_cli_end_to_end_against_local_synthetic_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_tif = _make_geographic_dem_4326(tmp / "local_dem.tif", slope_ns_pct=-4.0)
            raw_dir = tmp / "raw"
            proc_dir = tmp / "processed"
            res = subprocess.run(
                [
                    sys.executable,
                    str(FETCH_DEM_SCRIPT),
                    "--source",
                    str(src_tif),
                    "--region-slug",
                    "syn",
                    "--bbox",
                    "144.24,-36.76,144.36,-36.64",
                    "--resolution-m",
                    "100",
                    "--raw-dir",
                    str(raw_dir),
                    "--processed-dir",
                    str(proc_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            combined = f"{res.stdout}\n{res.stderr}"
            self.assertEqual(res.returncode, 0, f"CLI local E2E failed:\n{combined}")
            summary_path = proc_dir / "syn_dem_summary.json"
            self.assertTrue(summary_path.is_file())
            payload = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["metric_srid"], 7855)
            self.assertEqual(len(payload["native_dem_sha256"]), 64)
            self.assertIn("Explicit --bbox", payload["spatial_scope"])
            self.assertAlmostEqual(payload["slope_mean_pct"], 4.0, delta=0.15)
            self.assertGreater(payload["pct_north_sloped"], 98.0)


@unittest.skipUnless(
    REAL_NATIVE_DEM.is_file()
    and REAL_METRIC_DEM.is_file()
    and REAL_SLOPE_TIF.is_file()
    and REAL_ASPECT_TIF.is_file()
    and REAL_SUMMARY_JSON.is_file(),
    "Real Greater Bendigo DEM-S artifacts not present locally",
)
class TestRealBendigoDemParity(unittest.TestCase):
    def test_real_bendigo_dem_rasters_and_summary_are_valid(self) -> None:
        if DEFAULT_ZONES_GPKG.is_file():
            self.assertEqual(
                buffer_extent_7844(DEFAULT_BENDIGO_EXTENT_7844, buffer_km=2.0),
                compute_buffered_bbox_7844(DEFAULT_ZONES_GPKG, buffer_km=2.0),
            )

        native = validate_raster(REAL_NATIVE_DEM, expected_srid=4326)
        self.assertGreater(native.valid_ratio, 0.99)

        metric = validate_raster(
            REAL_METRIC_DEM,
            expected_srid=7855,
            require_projected_metres=True,
            expected_resolution_m=30.0,
        )
        # Reprojecting an EPSG:4326 rectangle into MGA Zone 55 (147°E CM vs ~144.4°E Bendigo)
        # introduces ~5% rotated corner nodata wedges outside the 2 km metric buffer.
        self.assertGreater(metric.valid_ratio, 0.90)
        # Greater Bendigo elevation sits roughly ~100 m (northern plains) to ~750 m (Mt Alexander/ranges).
        self.assertGreater(metric.min_value, 50.0)
        self.assertLess(metric.max_value, 1000.0)

        slope = validate_raster(
            REAL_SLOPE_TIF,
            expected_srid=7855,
            require_projected_metres=True,
            expected_resolution_m=30.0,
        )
        self.assertGreaterEqual(slope.min_value, 0.0)
        self.assertLess(slope.mean_value, 15.0)

        payload = json.loads(REAL_SUMMARY_JSON.read_text(encoding="utf-8"))
        self.assertEqual(payload["metric_srid"], 7855)
        self.assertGreater(payload["pct_slope_le_5"], 50.0)
        partition_sum = (
            payload["pct_flat"]
            + payload["pct_north_sloped"]
            + payload["pct_south_sloped"]
            + payload["pct_east_west_sloped"]
        )
        self.assertAlmostEqual(partition_sum, 100.0, delta=0.1)


if __name__ == "__main__":
    unittest.main()
