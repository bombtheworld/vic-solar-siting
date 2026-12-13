"""Automated geospatial data quality and topology checks (local GDAL/OGR + PostGIS)."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from osgeo import gdal, ogr, osr
except ImportError:  # pragma: no cover - surfaced with actionable error at runtime
    gdal = None  # type: ignore[assignment]
    ogr = None  # type: ignore[assignment]
    osr = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ZONES_GPKG = PROJECT_ROOT / "data" / "raw" / "bendigo_planning_zones.gpkg"
DEFAULT_OVERLAYS_GPKG = PROJECT_ROOT / "data" / "raw" / "bendigo_planning_overlays.gpkg"
DEFAULT_PROCESSED_GPKG = PROJECT_ROOT / "data" / "processed" / "bendigo_phase1_outputs.gpkg"
DEFAULT_OUT_JSON = PROJECT_ROOT / "data" / "processed" / "dq_report_phase1.json"
DEFAULT_SQL_PATH = PROJECT_ROOT / "sql" / "03_dq_checks.sql"
DEFAULT_PG_DSN = "postgresql://gis:gis@localhost:5432/vicgis"
ENV_PG_DSN = "VICGIS_DSN"
HOMEBREW_PSQL_PATH = Path("/opt/homebrew/opt/libpq/bin/psql")

EXPECTED_SRID = 7844
METRIC_SRID = 7855
OVERLAP_AREA_THRESHOLD_M2 = 1.0
MIN_SITE_AREA_HA = 50.0
GAZ_NULL_WARN_THRESHOLD_PCT = 60.0

LAYER_ZONES_RAW = "planning_zones"
LAYER_OVERLAYS_RAW = "planning_overlays"
LAYER_ZONES_CLEAN = "planning_zones_clean"
LAYER_OVERLAYS_CLEAN = "planning_overlays_clean"
LAYER_CANDIDATE_SITES = "candidate_solar_sites"

REQUIRED_RAW_ATTRIBUTES: tuple[str, ...] = (
    "pfi",
    "ufi",
    "scheme_code",
    "lga",
    "zone_code",
    "zone_description",
    "zone_status",
    "pfi_created",
    "ufi_created",
)

_DT_RE = re.compile(
    r"^(\d{4})[-/](\d{2})[-/](\d{2})(?:[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?)?$"
)


@dataclass(frozen=True)
class DqCheckResult:
    """Single data quality check outcome matching `qa.dq_check_results`."""

    dataset: str
    check_name: str
    severity: str
    status: str
    metric_value: str
    threshold: str
    details: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DqRunReport:
    """Complete DQ run report matching `qa.dq_runs` + `qa.dq_check_results`."""

    run_id: str
    run_ts: str
    target_env: str
    overall_status: str
    critical_failures: int
    warnings: int
    checks: tuple[DqCheckResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "run_ts": self.run_ts,
            "target_env": self.target_env,
            "overall_status": self.overall_status,
            "critical_failures": self.critical_failures,
            "warnings": self.warnings,
            "checks": [chk.to_dict() for chk in self.checks],
        }


def _require_osgeo() -> None:
    if gdal is None or ogr is None or osr is None:
        raise RuntimeError(
            "Python GDAL bindings (`osgeo.ogr` / `osgeo.osr`) are not available. "
            "Run with the system/Homebrew Python that includes GDAL."
        )
    gdal.UseExceptions()
    ogr.UseExceptions()
    osr.UseExceptions()


def create_srs(epsg_code: int) -> osr.SpatialReference:
    """Create an OSR SpatialReference with traditional GIS (lon/lat or x/y) axis order."""
    _require_osgeo()
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg_code)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _identify_epsg(srs: osr.SpatialReference | None) -> int | None:
    if srs is None:
        return None
    cloned = srs.Clone()
    cloned.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    cloned.AutoIdentifyEPSG()
    if cloned.GetAuthorityName(None) == "EPSG":
        code = cloned.GetAuthorityCode(None)
        if code is not None and str(code).isdigit():
            return int(code)
    return None


def _build_to_7855_transform(
    layer_srs: osr.SpatialReference | None,
    srs_7855: osr.SpatialReference,
) -> osr.CoordinateTransformation:
    if layer_srs is None:
        return osr.CoordinateTransformation(create_srs(EXPECTED_SRID), srs_7855)
    src = layer_srs.Clone()
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return osr.CoordinateTransformation(src, srs_7855)


def _extract_polygons(geom: ogr.Geometry | None) -> ogr.Geometry | None:
    if geom is None or geom.IsEmpty():
        return None

    flat_type = ogr.GT_Flatten(geom.GetGeometryType())
    if flat_type == ogr.wkbPolygon:
        mp = ogr.Geometry(ogr.wkbMultiPolygon)
        mp.AddGeometry(geom.Clone())
        return mp if mp.GetGeometryCount() > 0 else None

    if flat_type == ogr.wkbMultiPolygon:
        mp = ogr.Geometry(ogr.wkbMultiPolygon)
        for idx in range(geom.GetGeometryCount()):
            part = geom.GetGeometryRef(idx)
            if part is not None and not part.IsEmpty():
                mp.AddGeometry(part.Clone())
        return mp if mp.GetGeometryCount() > 0 else None

    if flat_type == ogr.wkbGeometryCollection:
        mp = ogr.Geometry(ogr.wkbMultiPolygon)
        for idx in range(geom.GetGeometryCount()):
            sub = _extract_polygons(geom.GetGeometryRef(idx))
            if sub is not None:
                for sub_idx in range(sub.GetGeometryCount()):
                    mp.AddGeometry(sub.GetGeometryRef(sub_idx).Clone())
        return mp if mp.GetGeometryCount() > 0 else None

    return None


def _surface_area_m2(geom: ogr.Geometry | None) -> float:
    """Compute polygonal area safely without triggering OGR warnings on points/lines."""
    if geom is None or geom.IsEmpty():
        return 0.0
    flat_type = ogr.GT_Flatten(geom.GetGeometryType())
    if flat_type in (ogr.wkbPolygon, ogr.wkbMultiPolygon):
        return float(geom.GetArea())
    if flat_type == ogr.wkbGeometryCollection:
        total = 0.0
        for idx in range(geom.GetGeometryCount()):
            total += _surface_area_m2(geom.GetGeometryRef(idx))
        return total
    return 0.0


def _repair_for_metric(geom: ogr.Geometry) -> ogr.Geometry | None:
    """Return a valid polygonal geometry suitable for GEOS intersection checks."""
    working = geom.Clone()
    if not _is_geom_valid(working):
        working = working.MakeValid()
    return _extract_polygons(working)


def _is_geom_valid(geom: ogr.Geometry) -> bool:
    """Check OGC geometry validity while silencing GEOS stderr warnings on invalid rings."""
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        return bool(geom.IsValid())
    finally:
        gdal.PopErrorHandler()


def _bboxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> bool:
    """Check 2D envelope overlap (`(minx, maxx, miny, maxy)`)."""
    return a[0] <= b[1] and a[1] >= b[0] and a[2] <= b[3] and a[3] >= b[2]


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "t", "yes", "y"}
    return bool(value)


def _parse_datetime(raw_val: Any) -> datetime | None:
    if raw_val is None:
        return None
    text = str(raw_val).strip()
    if not text:
        return None
    match = _DT_RE.match(text)
    if not match:
        return None
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    micros_raw = match.group(7) or "0"
    micros = int(micros_raw[:6].ljust(6, "0"))
    tz_str = match.group(8)
    tz: timezone = timezone.utc
    if tz_str and tz_str != "Z":
        sign = 1 if tz_str[0] == "+" else -1
        digits = tz_str[1:].replace(":", "")
        tz_hours = int(digits[:2])
        tz_mins = int(digits[2:4]) if len(digits) >= 4 else 0
        tz = timezone(sign * timedelta(hours=tz_hours, minutes=tz_mins))
    return datetime(year, month, day, hour, minute, second, micros, tzinfo=tz).astimezone(
        timezone.utc
    )


def _field_is_missing_or_blank(feat: ogr.Feature, field_idx: int) -> bool:
    if field_idx < 0 or feat.IsFieldNull(field_idx):
        return True
    val_str = feat.GetFieldAsString(field_idx)
    return val_str is None or val_str.strip() == ""


def _open_gpkg_layer(gpkg_path: Path, layer_name: str) -> tuple[Any, ogr.Layer]:
    path = Path(gpkg_path)
    if not path.is_file():
        raise FileNotFoundError(f"GeoPackage file not found: {path}")
    ds = ogr.Open(str(path), 0)
    if ds is None:
        raise ValueError(f"Failed to open GeoPackage: {path}")
    layer = ds.GetLayerByName(layer_name)
    if layer is None:
        available = [ds.GetLayerByIndex(i).GetName() for i in range(ds.GetLayerCount())]
        ds = None
        raise ValueError(
            f"Layer {layer_name!r} not found in {path}; available layers: {available}"
        )
    return ds, layer


def _pairwise_overlap_metrics(
    items: list[tuple[int, ogr.Geometry, tuple[float, float, float, float]]],
) -> tuple[int, float, list[tuple[int, int, float]]]:
    """Sweep-and-prune pairwise overlap check (> 1.0 m2) in EPSG:7855."""
    ordered = sorted(items, key=lambda rec: rec[2][0])
    n = len(ordered)
    overlap_pairs = 0
    total_overlap_m2 = 0.0
    sample_pairs: list[tuple[int, int, float]] = []

    for i in range(n):
        id_a, geom_a, bbox_a = ordered[i]
        for j in range(i + 1, n):
            id_b, geom_b, bbox_b = ordered[j]
            if bbox_b[0] > bbox_a[1]:
                break
            if bbox_a[2] <= bbox_b[3] and bbox_a[3] >= bbox_b[2]:
                if geom_a.Intersects(geom_b):
                    inter = geom_a.Intersection(geom_b)
                    area_m2 = _surface_area_m2(inter)
                    if area_m2 > OVERLAP_AREA_THRESHOLD_M2:
                        overlap_pairs += 1
                        total_overlap_m2 += area_m2
                        sample_pairs.append((id_a, id_b, area_m2))

    sample_pairs.sort(key=lambda item: item[2], reverse=True)
    return overlap_pairs, total_overlap_m2, sample_pairs[:10]


def _check_raw_layer(
    gpkg_path: Path,
    layer_name: str,
    dataset_label: str,
    *,
    is_overlays: bool,
    srs_7855: osr.SpatialReference,
) -> list[DqCheckResult]:
    ds, layer = _open_gpkg_layer(gpkg_path, layer_name)
    try:
        layer_srs = layer.GetSpatialRef()
        layer_epsg = _identify_epsg(layer_srs)
        layer_srid_ok = layer_epsg == EXPECTED_SRID
        tx_to_7855 = _build_to_7855_transform(layer_srs, srs_7855)

        defn = layer.GetLayerDefn()
        field_indices = {
            defn.GetFieldDefn(idx).GetName().lower(): idx
            for idx in range(defn.GetFieldCount())
        }
        req_indices = {col: field_indices.get(col, -1) for col in REQUIRED_RAW_ATTRIBUTES}
        gaz_idx = field_indices.get("gaz_begin_date", -1)
        pfi_created_idx = field_indices.get("pfi_created", -1)
        ufi_created_idx = field_indices.get("ufi_created", -1)
        pfi_idx = field_indices.get("pfi", -1)
        zone_code_idx = field_indices.get("zone_code", -1)

        total_rows = 0
        ok_srid_rows = 0
        null_or_empty_rows = 0
        invalid_geoms: list[str] = []
        incomplete_rows = 0
        missing_col_counts: Counter[str] = Counter()
        gaz_null_rows = 0
        null_pfi_rows = 0
        pfi_counts: Counter[int] = Counter()
        gaz_dates: list[datetime] = []
        pfi_created_dates: list[datetime] = []
        ufi_created_dates: list[datetime] = []
        metric_geoms: list[tuple[int, ogr.Geometry, tuple[float, float, float, float]]] = []

        for feat in layer:
            total_rows += 1
            fid = int(feat.GetFID())
            pfi_val: int | None = None
            if pfi_idx >= 0 and not feat.IsFieldNull(pfi_idx):
                pfi_val = int(feat.GetField(pfi_idx))
                pfi_counts[pfi_val] += 1
            else:
                null_pfi_rows += 1

            zone_code_str = (
                feat.GetFieldAsString(zone_code_idx)
                if zone_code_idx >= 0 and not feat.IsFieldNull(zone_code_idx)
                else ""
            )

            # Required attribute completeness
            row_incomplete = False
            for col, idx in req_indices.items():
                if _field_is_missing_or_blank(feat, idx):
                    missing_col_counts[col] += 1
                    row_incomplete = True
            if row_incomplete:
                incomplete_rows += 1

            # Gazette begin date & freshness provenance
            if _field_is_missing_or_blank(feat, gaz_idx):
                gaz_null_rows += 1
            else:
                dt_gaz = _parse_datetime(feat.GetField(gaz_idx))
                if dt_gaz is not None:
                    gaz_dates.append(dt_gaz)

            if not _field_is_missing_or_blank(feat, pfi_created_idx):
                dt_pfi = _parse_datetime(feat.GetField(pfi_created_idx))
                if dt_pfi is not None:
                    pfi_created_dates.append(dt_pfi)

            if not _field_is_missing_or_blank(feat, ufi_created_idx):
                dt_ufi = _parse_datetime(feat.GetField(ufi_created_idx))
                if dt_ufi is not None:
                    ufi_created_dates.append(dt_ufi)

            # Geometry checks
            geom = feat.GetGeometryRef()
            if geom is None or geom.IsEmpty():
                null_or_empty_rows += 1
                continue

            geom_srs = geom.GetSpatialReference()
            geom_epsg = _identify_epsg(geom_srs) if geom_srs is not None else layer_epsg
            if layer_srid_ok and geom_epsg == EXPECTED_SRID:
                ok_srid_rows += 1

            if not _is_geom_valid(geom):
                label = str(pfi_val if pfi_val is not None else fid)
                if zone_code_str:
                    label = f"{label} ({zone_code_str})"
                invalid_geoms.append(label)

            # Prepare EPSG:7855 geometry for overlap check (repairing invalid inputs safely)
            repaired_src = _repair_for_metric(geom)
            if repaired_src is not None:
                geom_7855 = repaired_src.Clone()
                geom_7855.Transform(tx_to_7855)
                if not _is_geom_valid(geom_7855):
                    geom_7855 = _repair_for_metric(geom_7855)
                if geom_7855 is not None and not geom_7855.IsEmpty():
                    ident = pfi_val if pfi_val is not None else fid
                    metric_geoms.append((ident, geom_7855, geom_7855.GetEnvelope()))

        results: list[DqCheckResult] = []

        # 1. srid_consistency
        if total_rows == 0:
            srid_ok = is_overlays and layer_srid_ok
            srid_metric = "0/0 (empty)" if is_overlays else "0/0 (0.00%)"
            srid_details = (
                f"Layer {layer_name!r} is empty (0 rows), layer SRS EPSG:{layer_epsg}."
            )
        else:
            srid_ok = layer_srid_ok and (ok_srid_rows == total_rows)
            srid_pct = 100.0 * ok_srid_rows / total_rows
            srid_metric = f"{ok_srid_rows}/{total_rows} ({srid_pct:.2f}%)"
            srid_details = (
                f"Layer SRS=EPSG:{layer_epsg}; rows with non-7844 or NULL geom SRID: "
                f"{total_rows - ok_srid_rows}"
            )
        results.append(
            DqCheckResult(
                dataset=dataset_label,
                check_name="srid_consistency",
                severity="CRITICAL",
                status="PASS" if srid_ok else "FAIL",
                metric_value=srid_metric,
                threshold="100% rows ST_SRID = 7844"
                + ("" if is_overlays else " (non-empty)"),
                details=srid_details,
            )
        )

        # 2. null_or_empty_geom
        results.append(
            DqCheckResult(
                dataset=dataset_label,
                check_name="null_or_empty_geom",
                severity="CRITICAL",
                status="PASS" if null_or_empty_rows == 0 else "FAIL",
                metric_value=str(null_or_empty_rows),
                threshold="0 rows",
                details=f"Checked {total_rows} rows for NULL or empty geometries.",
            )
        )

        # 3. geometry_validity
        invalid_count = len(invalid_geoms)
        if is_overlays:
            val_severity = "WARN"
            val_status = "PASS" if invalid_count == 0 else "WARN"
            val_threshold = "0 invalid geometries (WARN; repaired in processed)"
            val_details = (
                "All non-empty geometries are OGC-valid."
                if invalid_count == 0
                else f"Invalid raw overlay PFIs (repaired downstream): {', '.join(invalid_geoms[:20])}"
            )
        else:
            val_severity = "CRITICAL"
            val_status = "PASS" if invalid_count == 0 else "FAIL"
            val_threshold = "0 invalid geometries"
            val_details = (
                "All non-empty geometries are OGC-valid."
                if invalid_count == 0
                else f"Invalid PFIs: {', '.join(invalid_geoms[:20])}"
            )
        results.append(
            DqCheckResult(
                dataset=dataset_label,
                check_name="geometry_validity",
                severity=val_severity,
                status=val_status,
                metric_value=str(invalid_count),
                threshold=val_threshold,
                details=val_details,
            )
        )

        # 4. required_attribute_completeness
        missing_schema_cols = [col for col, idx in req_indices.items() if idx < 0]
        if total_rows == 0:
            attr_ok = is_overlays and not missing_schema_cols
            attr_metric = "0.00% incomplete (0/0)" if is_overlays else "0/0 rows (empty)"
        else:
            attr_ok = incomplete_rows == 0 and not missing_schema_cols
            inc_pct = 100.0 * incomplete_rows / total_rows
            attr_metric = f"{inc_pct:.2f}% incomplete ({incomplete_rows}/{total_rows})"
        col_summary = ", ".join(
            f"{col}={missing_col_counts.get(col, 0)}" for col in REQUIRED_RAW_ATTRIBUTES
        )
        if missing_schema_cols:
            col_summary = f"Missing columns: {missing_schema_cols}; {col_summary}"
        results.append(
            DqCheckResult(
                dataset=dataset_label,
                check_name="required_attribute_completeness",
                severity="CRITICAL",
                status="PASS" if attr_ok else "FAIL",
                metric_value=attr_metric,
                threshold="0% null/blank across 9 required attributes",
                details=f"Null/blank counts: {col_summary}",
            )
        )

        # 5. gaz_begin_date_completeness
        if total_rows == 0:
            gaz_pct = 0.0
            gaz_metric = "0.00% (0/0)"
        else:
            gaz_pct = 100.0 * gaz_null_rows / total_rows
            gaz_metric = f"{gaz_pct:.2f}% ({gaz_null_rows}/{total_rows})"
        results.append(
            DqCheckResult(
                dataset=dataset_label,
                check_name="gaz_begin_date_completeness",
                severity="WARN",
                status="PASS" if gaz_pct <= GAZ_NULL_WARN_THRESHOLD_PCT else "WARN",
                metric_value=gaz_metric,
                threshold=f"Null rate <= {GAZ_NULL_WARN_THRESHOLD_PCT:.2f}%",
                details=f"NULL gaz_begin_date count: {gaz_null_rows} of {total_rows}",
            )
        )

        # 6. unique_pfi_integrity
        distinct_pfis = len(pfi_counts)
        dup_pfis = sorted(p for p, cnt in pfi_counts.items() if cnt > 1)
        pfi_ok = (total_rows == distinct_pfis) and (null_pfi_rows == 0)
        results.append(
            DqCheckResult(
                dataset=dataset_label,
                check_name="unique_pfi_integrity",
                severity="CRITICAL",
                status="PASS" if pfi_ok else "FAIL",
                metric_value=f"{distinct_pfis}/{total_rows} distinct PFIs",
                threshold="COUNT(*) = COUNT(DISTINCT pfi) and 0 NULL PFIs",
                details=(
                    "All PFIs are unique and non-null."
                    if pfi_ok
                    else f"NULL PFIs={null_pfi_rows}; duplicate PFIs: "
                    + (", ".join(map(str, dup_pfis[:20])) or "none")
                ),
            )
        )

        # 7. freshness_provenance
        min_gaz_str = min(gaz_dates).strftime("%Y-%m-%d") if gaz_dates else "N/A"
        max_gaz_str = max(gaz_dates).strftime("%Y-%m-%d") if gaz_dates else "N/A"
        max_ufi_str = (
            max(ufi_created_dates).strftime("%Y-%m-%dT%H:%M:%SZ")
            if ufi_created_dates
            else "N/A"
        )
        max_pfi_str = (
            max(pfi_created_dates).strftime("%Y-%m-%dT%H:%M:%SZ")
            if pfi_created_dates
            else "N/A"
        )
        results.append(
            DqCheckResult(
                dataset=dataset_label,
                check_name="freshness_provenance",
                severity="INFO",
                status="INFO",
                metric_value=(
                    f"gaz_begin=[{min_gaz_str}, {max_gaz_str}], max_ufi_created={max_ufi_str}"
                ),
                threshold="Informational",
                details=f"Total rows: {total_rows}; max_pfi_created={max_pfi_str}",
            )
        )

        # 8. Overlap check (CRITICAL partition check for zones; INFO profile for overlays)
        overlap_pairs, total_overlap_m2, sample_pairs = _pairwise_overlap_metrics(metric_geoms)
        if is_overlays:
            overlap_ha = total_overlap_m2 / 10000.0
            results.append(
                DqCheckResult(
                    dataset=dataset_label,
                    check_name="multilayer_overlap_profile",
                    severity="INFO",
                    status="INFO",
                    metric_value=f"{overlap_pairs} pairs ({overlap_ha:.2f} ha)",
                    threshold="Informational (multi-layer overlay overlap expected)",
                    details=(
                        "Legitimate pairwise overlay intersections > 1.0 m2 in EPSG:7855 "
                        "(repaired invalid geometries prior to intersection)."
                    ),
                )
            )
        else:
            sample_text = ", ".join(
                f"{a}<->{b} ({area:.2f} m2)" for a, b, area in sample_pairs
            )
            results.append(
                DqCheckResult(
                    dataset=dataset_label,
                    check_name="planar_partition_no_overlap",
                    severity="CRITICAL",
                    status="PASS" if overlap_pairs == 0 else "FAIL",
                    metric_value=f"{overlap_pairs} pairs ({total_overlap_m2:.2f} m2)",
                    threshold="0 pairwise overlaps > 1.0 m2 in EPSG:7855",
                    details=(
                        "Clean planar partition: 0 pairwise interior overlaps > 1.0 m2."
                        if overlap_pairs == 0
                        else f"Sample overlapping PFI pairs: {sample_text}"
                    ),
                )
            )

        return results
    finally:
        ds = None


def _check_processed_layers(
    processed_gpkg: Path,
    srs_7855: osr.SpatialReference,
) -> list[DqCheckResult]:
    results: list[DqCheckResult] = []

    # Helper to inspect processed_validity_and_srid on each processed layer
    def inspect_validity_and_srid(
        layer_name: str,
        dataset_label: str,
        *,
        require_non_empty: bool,
    ) -> tuple[list[tuple[int, ogr.Geometry, tuple[float, float, float, float], float | None, bool]], DqCheckResult]:
        ds, layer = _open_gpkg_layer(processed_gpkg, layer_name)
        try:
            layer_srs = layer.GetSpatialRef()
            layer_epsg = _identify_epsg(layer_srs)
            layer_srid_ok = layer_epsg == EXPECTED_SRID
            tx_to_7855 = _build_to_7855_transform(layer_srs, srs_7855)

            defn = layer.GetLayerDefn()
            area_idx = defn.GetFieldIndex("area_ha")
            site_id_idx = defn.GetFieldIndex("site_id")
            pfi_idx = defn.GetFieldIndex("pfi")
            hard_idx = defn.GetFieldIndex("is_hard_exclusion")

            total_rows = 0
            null_or_empty_count = 0
            invalid_count = 0
            bad_srid_count = 0
            features_7855: list[
                tuple[int, ogr.Geometry, tuple[float, float, float, float], float | None, bool]
            ] = []

            for feat in layer:
                total_rows += 1
                ident = int(feat.GetFID())
                if site_id_idx >= 0 and not feat.IsFieldNull(site_id_idx):
                    ident = int(feat.GetField(site_id_idx))
                elif pfi_idx >= 0 and not feat.IsFieldNull(pfi_idx):
                    ident = int(feat.GetField(pfi_idx))

                attr_area_ha: float | None = None
                if area_idx >= 0 and not feat.IsFieldNull(area_idx):
                    attr_area_ha = float(feat.GetField(area_idx))

                is_hard = False
                if hard_idx >= 0 and not feat.IsFieldNull(hard_idx):
                    is_hard = _is_truthy(feat.GetField(hard_idx))

                geom = feat.GetGeometryRef()
                if geom is None or geom.IsEmpty():
                    null_or_empty_count += 1
                    continue

                geom_srs = geom.GetSpatialReference()
                geom_epsg = _identify_epsg(geom_srs) if geom_srs is not None else layer_epsg
                if not layer_srid_ok or geom_epsg != EXPECTED_SRID:
                    bad_srid_count += 1

                if not _is_geom_valid(geom):
                    invalid_count += 1

                repaired_src = _repair_for_metric(geom)
                if repaired_src is not None:
                    geom_7855 = repaired_src.Clone()
                    geom_7855.Transform(tx_to_7855)
                    if not _is_geom_valid(geom_7855):
                        geom_7855 = _repair_for_metric(geom_7855)
                    if geom_7855 is not None and not geom_7855.IsEmpty():
                        features_7855.append(
                            (ident, geom_7855, geom_7855.GetEnvelope(), attr_area_ha, is_hard)
                        )

            passed = (
                null_or_empty_count == 0
                and invalid_count == 0
                and bad_srid_count == 0
                and layer_srid_ok
                and (total_rows > 0 if require_non_empty else True)
            )
            threshold = "0 invalid/null/empty geoms; 100% EPSG:7844" + (
                "; non-empty" if require_non_empty else ""
            )
            check = DqCheckResult(
                dataset=dataset_label,
                check_name="processed_validity_and_srid",
                severity="CRITICAL",
                status="PASS" if passed else "FAIL",
                metric_value=(
                    f"{total_rows} rows (invalid={invalid_count}, "
                    f"null_empty={null_or_empty_count}, bad_srid={bad_srid_count})"
                ),
                threshold=threshold,
                details=(
                    f"Checked {layer_name} geometry validity and EPSG:7844 SRID "
                    f"(layer SRS=EPSG:{layer_epsg})."
                ),
            )
            return features_7855, check
        finally:
            ds = None

    # 3. processed.planning_zones_clean
    _, zones_clean_chk = inspect_validity_and_srid(
        LAYER_ZONES_CLEAN,
        "processed.planning_zones_clean",
        require_non_empty=True,
    )
    results.append(zones_clean_chk)

    # 4. processed.planning_overlays_clean
    overlays_clean_feats, overlays_clean_chk = inspect_validity_and_srid(
        LAYER_OVERLAYS_CLEAN,
        "processed.planning_overlays_clean",
        require_non_empty=False,
    )
    results.append(overlays_clean_chk)

    # 5a. processed.candidate_solar_sites validity & SRID
    sites_feats, sites_chk = inspect_validity_and_srid(
        LAYER_CANDIDATE_SITES,
        "processed.candidate_solar_sites",
        require_non_empty=True,
    )
    results.append(sites_chk)

    # 5b. min_area_threshold
    if not sites_feats:
        results.append(
            DqCheckResult(
                dataset="processed.candidate_solar_sites",
                check_name="min_area_threshold",
                severity="CRITICAL",
                status="FAIL",
                metric_value="0 sites (min N/A)",
                threshold=f"MIN(area_ha) >= {MIN_SITE_AREA_HA:.1f} (EPSG:7855)",
                details="candidate_solar_sites is empty (0 rows).",
            )
        )
    else:
        geom_areas: list[float] = []
        attr_areas: list[float] = []
        effective_areas: list[float] = []
        for _, geom_7855, _, attr_area_ha, _ in sites_feats:
            g_ha = _surface_area_m2(geom_7855) / 10000.0
            geom_areas.append(g_ha)
            if attr_area_ha is not None:
                attr_areas.append(attr_area_ha)
                effective_areas.append(min(attr_area_ha, g_ha))
            else:
                effective_areas.append(g_ha)

        min_eff_ha = min(effective_areas)
        min_geom_ha = min(geom_areas)
        min_attr_ha = min(attr_areas) if attr_areas else min_geom_ha
        below_count = sum(1 for a in effective_areas if a < MIN_SITE_AREA_HA)
        min_ok = min_eff_ha >= MIN_SITE_AREA_HA and below_count == 0
        results.append(
            DqCheckResult(
                dataset="processed.candidate_solar_sites",
                check_name="min_area_threshold",
                severity="CRITICAL",
                status="PASS" if min_ok else "FAIL",
                metric_value=f"{min_eff_ha:.4f} ha",
                threshold=f"MIN(area_ha) >= {MIN_SITE_AREA_HA:.1f} (EPSG:7855)",
                details=(
                    f"Sites={len(sites_feats)}; min_attr_ha={min_attr_ha:.4f}; "
                    f"min_geom_ha={min_geom_ha:.4f}; sites_below_50ha={below_count}"
                ),
            )
        )

    # 5c. no_candidate_self_overlap
    site_metric_items = [(ident, geom_7855, bbox) for ident, geom_7855, bbox, _, _ in sites_feats]
    self_pairs, self_m2, self_samples = _pairwise_overlap_metrics(site_metric_items)
    self_sample_txt = ", ".join(f"{a}<->{b} ({area:.2f} m2)" for a, b, area in self_samples)
    results.append(
        DqCheckResult(
            dataset="processed.candidate_solar_sites",
            check_name="no_candidate_self_overlap",
            severity="CRITICAL",
            status="PASS" if self_pairs == 0 else "FAIL",
            metric_value=f"{self_pairs} pairs ({self_m2:.2f} m2)",
            threshold="0 pairwise overlaps > 1.0 m2 in EPSG:7855",
            details=(
                "0 candidate-to-candidate overlaps > 1.0 m2."
                if self_pairs == 0
                else f"Overlapping site pairs: {self_sample_txt}"
            ),
        )
    )

    # 5d. hard_exclusion_zero_intrusion
    hard_excl_items = sorted(
        (
            (ident, geom_7855, bbox)
            for ident, geom_7855, bbox, _, is_hard in overlays_clean_feats
            if is_hard
        ),
        key=lambda rec: rec[2][0],
    )
    sites_ordered = sorted(site_metric_items, key=lambda rec: rec[2][0])

    intrusion_pairs = 0
    intrusion_m2 = 0.0
    intrusion_samples: list[tuple[int, int, float]] = []

    for site_id, s_geom, s_bbox in sites_ordered:
        for ov_id, o_geom, o_bbox in hard_excl_items:
            if o_bbox[0] > s_bbox[1]:
                break
            if o_bbox[1] < s_bbox[0]:
                continue
            if s_bbox[2] <= o_bbox[3] and s_bbox[3] >= o_bbox[2]:
                if s_geom.Intersects(o_geom):
                    inter = s_geom.Intersection(o_geom)
                    area_m2 = _surface_area_m2(inter)
                    if area_m2 > OVERLAP_AREA_THRESHOLD_M2:
                        intrusion_pairs += 1
                        intrusion_m2 += area_m2
                        intrusion_samples.append((site_id, ov_id, area_m2))

    intrusion_samples.sort(key=lambda item: item[2], reverse=True)
    intrusion_txt = ", ".join(
        f"site={s}/ov={o} ({area:.2f} m2)" for s, o, area in intrusion_samples[:10]
    )
    results.append(
        DqCheckResult(
            dataset="processed.candidate_solar_sites",
            check_name="hard_exclusion_zero_intrusion",
            severity="CRITICAL",
            status="PASS" if intrusion_pairs == 0 else "FAIL",
            metric_value=f"{intrusion_pairs} intrusions ({intrusion_m2:.2f} m2)",
            threshold="0 intersections > 1.0 m2 in EPSG:7855",
            details=(
                "0 hard-exclusion overlay intrusions > 1.0 m2."
                if intrusion_pairs == 0
                else f"Sample intrusions: {intrusion_txt}"
            ),
        )
    )

    return results


def _write_json_report(report: DqRunReport, out_json: Path) -> None:
    out_path = Path(out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")


def run_dq_local(
    zones_gpkg: Path = DEFAULT_ZONES_GPKG,
    overlays_gpkg: Path = DEFAULT_OVERLAYS_GPKG,
    processed_gpkg: Path = DEFAULT_PROCESSED_GPKG,
    out_json: Path = DEFAULT_OUT_JSON,
) -> DqRunReport:
    """Execute all SPEC §3.4 DQ checks offline against raw and processed GeoPackages."""
    _require_osgeo()
    srs_7855 = create_srs(METRIC_SRID)

    now = datetime.now(timezone.utc)
    run_id = f"dq_{now.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"
    run_ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    checks: list[DqCheckResult] = []
    checks.extend(
        _check_raw_layer(
            zones_gpkg,
            LAYER_ZONES_RAW,
            "raw.planning_zones",
            is_overlays=False,
            srs_7855=srs_7855,
        )
    )
    checks.extend(
        _check_raw_layer(
            overlays_gpkg,
            LAYER_OVERLAYS_RAW,
            "raw.planning_overlays",
            is_overlays=True,
            srs_7855=srs_7855,
        )
    )
    checks.extend(_check_processed_layers(processed_gpkg, srs_7855=srs_7855))

    critical_failures = sum(
        1 for chk in checks if chk.severity == "CRITICAL" and chk.status == "FAIL"
    )
    warnings = sum(1 for chk in checks if chk.status == "WARN")
    overall_status = "PASS" if critical_failures == 0 else "FAIL"

    report = DqRunReport(
        run_id=run_id,
        run_ts=run_ts,
        target_env="local_gpkg",
        overall_status=overall_status,
        critical_failures=critical_failures,
        warnings=warnings,
        checks=tuple(checks),
    )
    _write_json_report(report, out_json)
    return report


def _resolve_pg_dsn(pg_dsn: str | None = None) -> str:
    if pg_dsn is not None and pg_dsn.strip():
        return pg_dsn.strip()
    env_dsn = os.environ.get(ENV_PG_DSN, "").strip()
    if env_dsn:
        return env_dsn
    return DEFAULT_PG_DSN


def _find_psql_executable() -> str | None:
    on_path = shutil.which("psql")
    if on_path:
        return on_path
    if HOMEBREW_PSQL_PATH.is_file() and os.access(HOMEBREW_PSQL_PATH, os.X_OK):
        return str(HOMEBREW_PSQL_PATH)
    return None


_FETCH_LATEST_RUN_SQL = """
SELECT json_build_object(
    'run_id', r.run_id,
    'run_ts', TO_CHAR(r.run_ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
    'target_env', r.target_env,
    'overall_status', r.overall_status,
    'critical_failures', r.critical_failures,
    'warnings', r.warnings,
    'checks', COALESCE((
        SELECT json_agg(
            json_build_object(
                'dataset', c.dataset,
                'check_name', c.check_name,
                'severity', c.severity,
                'status', c.status,
                'metric_value', c.metric_value,
                'threshold', c.threshold,
                'details', COALESCE(c.details, '')
            )
            ORDER BY c.check_id
        )
        FROM qa.dq_check_results AS c
        WHERE c.run_id = r.run_id
    ), '[]'::json)
)::TEXT
FROM qa.dq_runs AS r
ORDER BY r.run_ts DESC, r.run_id DESC
LIMIT 1;
""".strip()


def run_dq_postgis(
    sql_path: Path = DEFAULT_SQL_PATH,
    pg_dsn: str | None = None,
    out_json: Path = DEFAULT_OUT_JSON,
) -> DqRunReport:
    """Execute `sql/03_dq_checks.sql` in PostGIS, fetch `qa.*` results, and emit JSON."""
    path = Path(sql_path)
    if not path.is_file():
        raise FileNotFoundError(f"DQ SQL script not found: {path}")

    sql_text = path.read_text(encoding="utf-8")
    resolved_dsn = _resolve_pg_dsn(pg_dsn)

    try:
        psycopg = importlib.import_module("psycopg")
    except ImportError:
        psycopg = None

    raw_payload: str | None = None
    masked_dsn = re.sub(r"(postgres(?:ql)?://[^:/@]+:)([^@]+)(@)", r"\1***\3", resolved_dsn)
    if psycopg is not None:
        try:
            with psycopg.connect(resolved_dsn, autocommit=False) as conn:
                conn.execute(sql_text)
                conn.commit()
                row = conn.execute(_FETCH_LATEST_RUN_SQL).fetchone()
                if row is not None:
                    raw_payload = row[0]
        except Exception as exc:
            raise RuntimeError(
                f"Failed to execute {path} via psycopg ({masked_dsn}): {exc}"
            ) from exc
    else:
        psql_bin = _find_psql_executable()
        if psql_bin is None:
            raise RuntimeError(
                "Neither Python package `psycopg` nor CLI `psql` is available to execute "
                f"{path}."
            )
        try:
            subprocess.run(
                [psql_bin, resolved_dsn, "-v", "ON_ERROR_STOP=1", "-f", str(path)],
                check=True,
                capture_output=True,
                text=True,
            )
            fetch_res = subprocess.run(
                [psql_bin, resolved_dsn, "-v", "ON_ERROR_STOP=1", "-At", "-c", _FETCH_LATEST_RUN_SQL],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise RuntimeError(
                f"Failed to execute {path} via psql ({masked_dsn}): "
                f"{stderr or f'exit code {exc.returncode}'}"
            ) from exc
        raw_payload = fetch_res.stdout.strip()

    if not raw_payload:
        raise RuntimeError("No DQ run record found in `qa.dq_runs` after SQL execution.")

    data = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    checks = tuple(
        DqCheckResult(
            dataset=str(c["dataset"]),
            check_name=str(c["check_name"]),
            severity=str(c["severity"]),
            status=str(c["status"]),
            metric_value=str(c["metric_value"]),
            threshold=str(c["threshold"]),
            details=str(c.get("details") or ""),
        )
        for c in data.get("checks", [])
    )
    report = DqRunReport(
        run_id=str(data["run_id"]),
        run_ts=str(data["run_ts"]),
        target_env=str(data["target_env"]),
        overall_status=str(data["overall_status"]),
        critical_failures=int(data["critical_failures"]),
        warnings=int(data["warnings"]),
        checks=checks,
    )
    _write_json_report(report, out_json)
    return report


def format_summary_table(report: DqRunReport) -> str:
    """Format a readable summary table for stdout."""
    lines = [
        f"DQ Run ID: {report.run_id} | Env: {report.target_env} | Timestamp: {report.run_ts}",
        (
            f"Overall Status: {report.overall_status} "
            f"(critical_failures={report.critical_failures}, warnings={report.warnings}, "
            f"checks={len(report.checks)})"
        ),
        "-" * 118,
        f"{'DATASET':<34} {'CHECK':<32} {'SEV':<9} {'STATUS':<7} {'METRIC'}",
        "-" * 118,
    ]
    for chk in report.checks:
        lines.append(
            f"{chk.dataset:<34} {chk.check_name:<32} {chk.severity:<9} "
            f"{chk.status:<7} {chk.metric_value}"
        )
    lines.append("-" * 118)
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the automated DQ runner."""
    parser = argparse.ArgumentParser(
        description="Run automated geospatial data quality and topology checks."
    )
    parser.add_argument(
        "--mode",
        choices=("local", "postgis"),
        default="local",
        help="Execution mode: offline GeoPackage ('local', default) or PostGIS SQL ('postgis').",
    )
    parser.add_argument(
        "--zones-gpkg",
        type=Path,
        default=DEFAULT_ZONES_GPKG,
        help=f"Raw planning zones GeoPackage (default: {DEFAULT_ZONES_GPKG})",
    )
    parser.add_argument(
        "--overlays-gpkg",
        type=Path,
        default=DEFAULT_OVERLAYS_GPKG,
        help=f"Raw planning overlays GeoPackage (default: {DEFAULT_OVERLAYS_GPKG})",
    )
    parser.add_argument(
        "--processed-gpkg",
        type=Path,
        default=DEFAULT_PROCESSED_GPKG,
        help=f"Processed 3-layer GeoPackage (default: {DEFAULT_PROCESSED_GPKG})",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=DEFAULT_OUT_JSON,
        help=f"Output JSON DQ report path (default: {DEFAULT_OUT_JSON})",
    )
    parser.add_argument(
        "--pg-dsn",
        default=None,
        help=f"PostgreSQL DSN for --mode postgis (default: ${ENV_PG_DSN} or {DEFAULT_PG_DSN})",
    )
    parser.add_argument(
        "--sql-path",
        type=Path,
        default=DEFAULT_SQL_PATH,
        help=f"Path to PostGIS DQ SQL script (default: {DEFAULT_SQL_PATH})",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 when critical_failures > 0 (WARN alone keeps PASS and exits 0).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on PASS and 1 on FAIL or runtime error."""
    args = parse_args(argv)
    try:
        if args.mode == "postgis":
            report = run_dq_postgis(
                sql_path=args.sql_path,
                pg_dsn=args.pg_dsn,
                out_json=args.out_json,
            )
        else:
            report = run_dq_local(
                zones_gpkg=args.zones_gpkg,
                overlays_gpkg=args.overlays_gpkg,
                processed_gpkg=args.processed_gpkg,
                out_json=args.out_json,
            )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(format_summary_table(report))
    print(f"JSON report written to: {args.out_json}")

    if report.overall_status == "FAIL" or (args.strict and report.critical_failures > 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
