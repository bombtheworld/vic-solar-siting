"""Phase 1 solar siting suitability engine (offline GDAL/OGR parity + PostGIS SQL runner)."""

from __future__ import annotations

import argparse
import importlib
import math
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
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
DEFAULT_OUT_GPKG = PROJECT_ROOT / "data" / "processed" / "bendigo_phase1_outputs.gpkg"
DEFAULT_SQL_PATH = PROJECT_ROOT / "sql" / "02_suitability_phase1.sql"
DEFAULT_PG_DSN = "postgresql://gis:gis@localhost:5432/vicgis"
ENV_PG_DSN = "VICGIS_DSN"
HOMEBREW_PSQL_PATH = Path("/opt/homebrew/opt/libpq/bin/psql")

EXPECTED_SRID = 7844
METRIC_SRID = 7855
DEFAULT_MIN_AREA_HA = 50.0

LAYER_ZONES_RAW = "planning_zones"
LAYER_OVERLAYS_RAW = "planning_overlays"
LAYER_ZONES_CLEAN = "planning_zones_clean"
LAYER_OVERLAYS_CLEAN = "planning_overlays_clean"
LAYER_CANDIDATE_SITES = "candidate_solar_sites"

CANDIDATE_ZONE_CODES: frozenset[str] = frozenset({"FZ1", "FZ2", "FZ3"})
HARD_EXCLUSION_SCHEMES: frozenset[str] = frozenset(
    {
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
    }
)


@dataclass(frozen=True)
class CleanZoneRecord:
    """Cleaned planning zone feature stored in EPSG:7844 with EPSG:7855 area."""

    id: int
    pfi: int
    scheme_code: str | None
    lga: str | None
    zone_code: str
    zone_description: str | None
    gaz_begin_date: str | None
    ufi_created: str | None
    was_repaired: bool
    area_ha: float
    geom_7844: Any
    geom_7855: Any
    bbox_7855: tuple[float, float, float, float]


@dataclass(frozen=True)
class CleanOverlayRecord:
    """Cleaned planning overlay feature stored in EPSG:7844 with EPSG:7855 area."""

    id: int
    pfi: int
    scheme_code: str | None
    lga: str | None
    zone_code: str
    zone_description: str | None
    gaz_begin_date: str | None
    ufi_created: str | None
    was_repaired: bool
    is_hard_exclusion: bool
    area_ha: float
    geom_7844: Any
    geom_7855: Any
    bbox_7855: tuple[float, float, float, float]


@dataclass(frozen=True)
class CandidateSiteRecord:
    """Contiguous utility-scale solar candidate site polygon (>= min_area_ha)."""

    site_id: int
    source_zone_pfis: str
    source_zone_codes: str
    lga: str
    area_ha: float
    perimeter_m: float
    compactness_pp: float
    soft_overlay_codes: str
    soft_overlay_overlap_ha: float
    centroid_lon: float
    centroid_lat: float
    created_at: str
    geom_7844: Any


@dataclass(frozen=True)
class SuitabilitySummary:
    """Execution summary returned by `run_suitability_local`."""

    out_gpkg: Path
    zones_clean_count: int
    zones_repaired_count: int
    overlays_clean_count: int
    overlays_repaired_count: int
    hard_exclusion_count: int
    candidate_site_count: int
    total_candidate_area_ha: float
    sites_with_soft_overlays: int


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


def create_transform(src_epsg: int, dst_epsg: int) -> osr.CoordinateTransformation:
    """Build an axis-order-safe OSR CoordinateTransformation between two EPSG codes."""
    return osr.CoordinateTransformation(create_srs(src_epsg), create_srs(dst_epsg))


def extract_polygons(geom: ogr.Geometry | None) -> ogr.Geometry | None:
    """Extract all polygonal components into a `wkbMultiPolygon`, or `None` if empty."""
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
            sub = extract_polygons(geom.GetGeometryRef(idx))
            if sub is not None:
                for sub_idx in range(sub.GetGeometryCount()):
                    mp.AddGeometry(sub.GetGeometryRef(sub_idx).Clone())
        return mp if mp.GetGeometryCount() > 0 else None

    return None


def repair_to_multipolygon(geom: ogr.Geometry | None) -> tuple[ogr.Geometry | None, bool]:
    """Validate and repair an OGR geometry into a non-empty `wkbMultiPolygon`."""
    if geom is None or geom.IsEmpty():
        return None, False

    was_repaired = not bool(geom.IsValid())
    working = geom.MakeValid() if was_repaired else geom
    mp = extract_polygons(working)
    if mp is None or mp.IsEmpty():
        return None, was_repaired
    return mp, was_repaired


def union_multipolygons(geoms: list[ogr.Geometry]) -> ogr.Geometry | None:
    """Cascaded union of polygonal geometries; returns `None` if input list is empty."""
    if not geoms:
        return None

    collection = ogr.Geometry(ogr.wkbMultiPolygon)
    for geom in geoms:
        mp = extract_polygons(geom)
        if mp is None:
            continue
        for idx in range(mp.GetGeometryCount()):
            part = mp.GetGeometryRef(idx)
            if part is not None and not part.IsEmpty():
                collection.AddGeometry(part.Clone())

    if collection.GetGeometryCount() == 0:
        return None

    unioned = collection.UnionCascaded()
    return extract_polygons(unioned)


def _bboxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> bool:
    """Check 2D envelope overlap (`(minx, maxx, miny, maxy)`)."""
    return a[0] <= b[1] and a[1] >= b[0] and a[2] <= b[3] and a[3] >= b[2]


def _read_optional_str(feat: ogr.Feature, field_name: str) -> str | None:
    idx = feat.GetFieldIndex(field_name)
    if idx < 0 or feat.IsFieldNull(idx):
        return None
    val = feat.GetFieldAsString(idx)
    return val if val != "" else None


def _read_optional_datetime_str(feat: ogr.Feature, field_name: str) -> str | None:
    idx = feat.GetFieldIndex(field_name)
    if idx < 0 or feat.IsFieldNull(idx):
        return None
    val = feat.GetField(idx)
    if val is None:
        return None
    return str(val)


def _ensure_layer_to_7844_transform(
    layer: ogr.Layer,
    srs_7844: osr.SpatialReference,
) -> osr.CoordinateTransformation | None:
    layer_srs = layer.GetSpatialRef()
    if layer_srs is None:
        raise ValueError(f"Layer {layer.GetName()!r} has no spatial reference system.")

    src = layer_srs.Clone()
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    src.AutoIdentifyEPSG()
    if src.GetAuthorityName(None) == "EPSG" and src.GetAuthorityCode(None) == str(EXPECTED_SRID):
        return None
    return osr.CoordinateTransformation(src, srs_7844)


def _load_clean_zones(
    zones_gpkg: Path,
    srs_7844: osr.SpatialReference,
    tx_to_7855: osr.CoordinateTransformation,
) -> list[CleanZoneRecord]:
    path = Path(zones_gpkg)
    if not path.is_file():
        raise FileNotFoundError(f"Planning zones GeoPackage not found: {path}")

    ds = ogr.Open(str(path), 0)
    if ds is None:
        raise ValueError(f"Failed to open GeoPackage: {path}")

    try:
        layer = ds.GetLayerByName(LAYER_ZONES_RAW)
        if layer is None:
            raise ValueError(f"Layer {LAYER_ZONES_RAW!r} not found in {path}")
        tx_src_to_7844 = _ensure_layer_to_7844_transform(layer, srs_7844)

        records: list[CleanZoneRecord] = []
        for feat in layer:
            raw_geom = feat.GetGeometryRef()
            if raw_geom is None or raw_geom.IsEmpty():
                continue

            geom_work = raw_geom.Clone()
            if tx_src_to_7844 is not None:
                geom_work.Transform(tx_src_to_7844)

            clean_7844, was_repaired = repair_to_multipolygon(geom_work)
            if clean_7844 is None or clean_7844.IsEmpty():
                continue

            geom_7855 = clean_7844.Clone()
            geom_7855.Transform(tx_to_7855)
            area_m2 = float(geom_7855.GetArea())
            if area_m2 <= 0.0:
                continue

            zone_code = _read_optional_str(feat, "zone_code") or ""
            pfi_idx = feat.GetFieldIndex("pfi")
            pfi = int(feat.GetField(pfi_idx)) if pfi_idx >= 0 and not feat.IsFieldNull(pfi_idx) else int(feat.GetFID())
            fid = int(feat.GetFID())
            if fid < 0:
                fid = len(records) + 1

            records.append(
                CleanZoneRecord(
                    id=fid,
                    pfi=pfi,
                    scheme_code=_read_optional_str(feat, "scheme_code"),
                    lga=_read_optional_str(feat, "lga"),
                    zone_code=zone_code,
                    zone_description=_read_optional_str(feat, "zone_description"),
                    gaz_begin_date=_read_optional_datetime_str(feat, "gaz_begin_date"),
                    ufi_created=_read_optional_datetime_str(feat, "ufi_created"),
                    was_repaired=was_repaired,
                    area_ha=round(area_m2 / 10000.0, 4),
                    geom_7844=clean_7844,
                    geom_7855=geom_7855,
                    bbox_7855=geom_7855.GetEnvelope(),
                )
            )
        return records
    finally:
        ds = None


def _load_clean_overlays(
    overlays_gpkg: Path,
    srs_7844: osr.SpatialReference,
    tx_to_7855: osr.CoordinateTransformation,
) -> list[CleanOverlayRecord]:
    path = Path(overlays_gpkg)
    if not path.is_file():
        raise FileNotFoundError(f"Planning overlays GeoPackage not found: {path}")

    ds = ogr.Open(str(path), 0)
    if ds is None:
        raise ValueError(f"Failed to open GeoPackage: {path}")

    try:
        layer = ds.GetLayerByName(LAYER_OVERLAYS_RAW)
        if layer is None:
            raise ValueError(f"Layer {LAYER_OVERLAYS_RAW!r} not found in {path}")
        tx_src_to_7844 = _ensure_layer_to_7844_transform(layer, srs_7844)

        records: list[CleanOverlayRecord] = []
        for feat in layer:
            raw_geom = feat.GetGeometryRef()
            if raw_geom is None or raw_geom.IsEmpty():
                continue

            geom_work = raw_geom.Clone()
            if tx_src_to_7844 is not None:
                geom_work.Transform(tx_src_to_7844)

            clean_7844, was_repaired = repair_to_multipolygon(geom_work)
            if clean_7844 is None or clean_7844.IsEmpty():
                continue

            geom_7855 = clean_7844.Clone()
            geom_7855.Transform(tx_to_7855)
            area_m2 = float(geom_7855.GetArea())
            if area_m2 <= 0.0:
                continue

            scheme_code = _read_optional_str(feat, "scheme_code")
            zone_code = _read_optional_str(feat, "zone_code") or ""
            pfi_idx = feat.GetFieldIndex("pfi")
            pfi = int(feat.GetField(pfi_idx)) if pfi_idx >= 0 and not feat.IsFieldNull(pfi_idx) else int(feat.GetFID())
            fid = int(feat.GetFID())
            if fid < 0:
                fid = len(records) + 1

            records.append(
                CleanOverlayRecord(
                    id=fid,
                    pfi=pfi,
                    scheme_code=scheme_code,
                    lga=_read_optional_str(feat, "lga"),
                    zone_code=zone_code,
                    zone_description=_read_optional_str(feat, "zone_description"),
                    gaz_begin_date=_read_optional_datetime_str(feat, "gaz_begin_date"),
                    ufi_created=_read_optional_datetime_str(feat, "ufi_created"),
                    was_repaired=was_repaired,
                    is_hard_exclusion=(scheme_code or "") in HARD_EXCLUSION_SCHEMES,
                    area_ha=round(area_m2 / 10000.0, 4),
                    geom_7844=clean_7844,
                    geom_7855=geom_7855,
                    bbox_7855=geom_7855.GetEnvelope(),
                )
            )
        return records
    finally:
        ds = None


def _derive_candidate_sites(
    zones: list[CleanZoneRecord],
    overlays: list[CleanOverlayRecord],
    tx_to_7844: osr.CoordinateTransformation,
    tx_to_7855: osr.CoordinateTransformation,
    min_area_ha: float,
) -> list[CandidateSiteRecord]:
    fz_zones = [z for z in zones if z.zone_code in CANDIDATE_ZONE_CODES]
    if not fz_zones:
        return []

    fz_dissolved = union_multipolygons([z.geom_7855 for z in fz_zones])
    if fz_dissolved is None or fz_dissolved.IsEmpty():
        return []

    hard_overlays = [o.geom_7855 for o in overlays if o.is_hard_exclusion]
    hard_excl_union = union_multipolygons(hard_overlays)

    # Empty hard-exclusion guard: if no hard exclusions exist, keep full dissolved FZ land.
    if hard_excl_union is None or hard_excl_union.IsEmpty():
        net_fz = fz_dissolved
    else:
        net_fz = fz_dissolved.Difference(hard_excl_union)

    net_mp = extract_polygons(net_fz)
    if net_mp is None or net_mp.IsEmpty():
        return []

    soft_overlays = [o for o in overlays if not o.is_hard_exclusion]
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    raw_sites: list[tuple[float, float, float, CandidateSiteRecord]] = []
    for idx in range(net_mp.GetGeometryCount()):
        poly_7855 = net_mp.GetGeometryRef(idx)
        if poly_7855 is None or poly_7855.IsEmpty():
            continue
        if (float(poly_7855.GetArea()) / 10000.0) < min_area_ha:
            continue

        cand_7844 = poly_7855.Clone()
        cand_7844.Transform(tx_to_7844)
        if not cand_7844.IsValid():
            cand_7844 = cand_7844.MakeValid()

        repaired_mp_7844 = extract_polygons(cand_7844)
        if repaired_mp_7844 is None:
            continue

        for part_idx in range(repaired_mp_7844.GetGeometryCount()):
            part_7844 = repaired_mp_7844.GetGeometryRef(part_idx).Clone()
            if part_7844.IsEmpty() or not part_7844.IsValid():
                continue

            part_7855 = part_7844.Clone()
            part_7855.Transform(tx_to_7855)
            area_m2 = float(part_7855.GetArea())
            area_ha_raw = area_m2 / 10000.0
            if area_ha_raw < min_area_ha:
                continue

            area_ha = round(area_ha_raw, 4)
            perimeter_m = round(float(part_7855.Boundary().Length()), 2)
            if perimeter_m > 0.0:
                pp_raw = (4.0 * math.pi * area_m2) / (perimeter_m * perimeter_m)
                compactness_pp = round(min(1.0, pp_raw), 4)
            else:
                compactness_pp = 0.0

            centroid = part_7844.Centroid()
            centroid_lon = round(float(centroid.GetX()), 6)
            centroid_lat = round(float(centroid.GetY()), 6)
            site_bbox = part_7855.GetEnvelope()

            # Provenance: source Farming Zone PFIs, codes, and LGAs.
            zone_pfis: set[int] = set()
            zone_codes: set[str] = set()
            zone_lgas: set[str] = set()
            for z in fz_zones:
                if not _bboxes_overlap(site_bbox, z.bbox_7855):
                    continue
                if part_7855.Intersects(z.geom_7855):
                    inter = part_7855.Intersection(z.geom_7855)
                    if inter is not None and float(inter.GetArea()) > 0.0:
                        zone_pfis.add(z.pfi)
                        zone_codes.add(z.zone_code)
                        if z.lga:
                            zone_lgas.add(z.lga)

            # Soft / advisory overlays: sorted codes + net unioned overlap area.
            soft_codes: set[str] = set()
            soft_inter_geoms: list[ogr.Geometry] = []
            for ov in soft_overlays:
                if not _bboxes_overlap(site_bbox, ov.bbox_7855):
                    continue
                if part_7855.Intersects(ov.geom_7855):
                    inter = part_7855.Intersection(ov.geom_7855)
                    if inter is not None and float(inter.GetArea()) > 0.0:
                        if ov.scheme_code:
                            soft_codes.add(ov.scheme_code)
                        soft_inter_geoms.append(inter)

            if soft_inter_geoms:
                soft_union = union_multipolygons(soft_inter_geoms)
                soft_area_ha = (
                    round(float(soft_union.GetArea()) / 10000.0, 4)
                    if soft_union is not None
                    else 0.0
                )
                soft_area_ha = min(area_ha, soft_area_ha)
            else:
                soft_area_ha = 0.0

            record = CandidateSiteRecord(
                site_id=0,
                source_zone_pfis=",".join(str(p) for p in sorted(zone_pfis)),
                source_zone_codes=",".join(sorted(zone_codes)),
                lga=", ".join(sorted(zone_lgas)) if zone_lgas else "UNKNOWN",
                area_ha=area_ha,
                perimeter_m=perimeter_m,
                compactness_pp=compactness_pp,
                soft_overlay_codes=",".join(sorted(soft_codes)),
                soft_overlay_overlap_ha=soft_area_ha,
                centroid_lon=centroid_lon,
                centroid_lat=centroid_lat,
                created_at=created_at,
                geom_7844=part_7844,
            )
            raw_sites.append((-area_ha, centroid_lon, centroid_lat, record))

    raw_sites.sort(key=lambda item: (item[0], item[1], item[2]))
    final_sites: list[CandidateSiteRecord] = []
    for site_id, (_, _, _, rec) in enumerate(raw_sites, start=1):
        final_sites.append(
            CandidateSiteRecord(
                site_id=site_id,
                source_zone_pfis=rec.source_zone_pfis,
                source_zone_codes=rec.source_zone_codes,
                lga=rec.lga,
                area_ha=rec.area_ha,
                perimeter_m=rec.perimeter_m,
                compactness_pp=rec.compactness_pp,
                soft_overlay_codes=rec.soft_overlay_codes,
                soft_overlay_overlap_ha=rec.soft_overlay_overlap_ha,
                centroid_lon=rec.centroid_lon,
                centroid_lat=rec.centroid_lat,
                created_at=rec.created_at,
                geom_7844=rec.geom_7844,
            )
        )
    return final_sites


def _create_bool_field(name: str) -> ogr.FieldDefn:
    fld = ogr.FieldDefn(name, ogr.OFTInteger)
    fld.SetSubType(ogr.OFSTBoolean)
    return fld


def _write_outputs_gpkg(
    out_gpkg: Path,
    srs_7844: osr.SpatialReference,
    zones: list[CleanZoneRecord],
    overlays: list[CleanOverlayRecord],
    sites: list[CandidateSiteRecord],
) -> None:
    out_path = Path(out_gpkg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for sidecar in (
        out_path,
        Path(f"{out_path}-wal"),
        Path(f"{out_path}-shm"),
    ):
        if sidecar.exists():
            sidecar.unlink()

    driver = ogr.GetDriverByName("GPKG")
    ds = driver.CreateDataSource(str(out_path))
    try:
        # 1. planning_zones_clean
        z_layer = ds.CreateLayer(LAYER_ZONES_CLEAN, srs=srs_7844, geom_type=ogr.wkbMultiPolygon)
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
        for z in zones:
            feat = ogr.Feature(z_defn)
            feat.SetField("id", z.id)
            feat.SetField("pfi", z.pfi)
            if z.scheme_code is not None:
                feat.SetField("scheme_code", z.scheme_code)
            if z.lga is not None:
                feat.SetField("lga", z.lga)
            feat.SetField("zone_code", z.zone_code)
            if z.zone_description is not None:
                feat.SetField("zone_description", z.zone_description)
            if z.gaz_begin_date is not None:
                feat.SetField("gaz_begin_date", z.gaz_begin_date)
            if z.ufi_created is not None:
                feat.SetField("ufi_created", z.ufi_created)
            feat.SetField("was_repaired", 1 if z.was_repaired else 0)
            feat.SetField("area_ha", z.area_ha)
            feat.SetGeometry(z.geom_7844)
            z_layer.CreateFeature(feat)

        # 2. planning_overlays_clean
        o_layer = ds.CreateLayer(LAYER_OVERLAYS_CLEAN, srs=srs_7844, geom_type=ogr.wkbMultiPolygon)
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
        for ov in overlays:
            feat = ogr.Feature(o_defn)
            feat.SetField("id", ov.id)
            feat.SetField("pfi", ov.pfi)
            if ov.scheme_code is not None:
                feat.SetField("scheme_code", ov.scheme_code)
            if ov.lga is not None:
                feat.SetField("lga", ov.lga)
            feat.SetField("zone_code", ov.zone_code)
            if ov.zone_description is not None:
                feat.SetField("zone_description", ov.zone_description)
            if ov.gaz_begin_date is not None:
                feat.SetField("gaz_begin_date", ov.gaz_begin_date)
            if ov.ufi_created is not None:
                feat.SetField("ufi_created", ov.ufi_created)
            feat.SetField("was_repaired", 1 if ov.was_repaired else 0)
            feat.SetField("is_hard_exclusion", 1 if ov.is_hard_exclusion else 0)
            feat.SetField("area_ha", ov.area_ha)
            feat.SetGeometry(ov.geom_7844)
            o_layer.CreateFeature(feat)

        # 3. candidate_solar_sites
        s_layer = ds.CreateLayer(LAYER_CANDIDATE_SITES, srs=srs_7844, geom_type=ogr.wkbPolygon)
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
        for site in sites:
            feat = ogr.Feature(s_defn)
            feat.SetField("site_id", site.site_id)
            feat.SetField("source_zone_pfis", site.source_zone_pfis)
            feat.SetField("source_zone_codes", site.source_zone_codes)
            feat.SetField("lga", site.lga)
            feat.SetField("area_ha", site.area_ha)
            feat.SetField("perimeter_m", site.perimeter_m)
            feat.SetField("compactness_pp", site.compactness_pp)
            feat.SetField("soft_overlay_codes", site.soft_overlay_codes)
            feat.SetField("soft_overlay_overlap_ha", site.soft_overlay_overlap_ha)
            feat.SetField("centroid_lon", site.centroid_lon)
            feat.SetField("centroid_lat", site.centroid_lat)
            feat.SetField("created_at", site.created_at)
            feat.SetGeometry(site.geom_7844)
            s_layer.CreateFeature(feat)
    finally:
        ds = None


def run_suitability_local(
    zones_gpkg: Path = DEFAULT_ZONES_GPKG,
    overlays_gpkg: Path = DEFAULT_OVERLAYS_GPKG,
    out_gpkg: Path = DEFAULT_OUT_GPKG,
    min_area_ha: float = DEFAULT_MIN_AREA_HA,
) -> SuitabilitySummary:
    """Execute Phase 1 suitability offline via GDAL/OGR and write a 3-layer GeoPackage."""
    _require_osgeo()
    if min_area_ha <= 0:
        raise ValueError(f"--min-area-ha must be > 0, got {min_area_ha}")

    srs_7844 = create_srs(EXPECTED_SRID)
    tx_to_7855 = create_transform(EXPECTED_SRID, METRIC_SRID)
    tx_to_7844 = create_transform(METRIC_SRID, EXPECTED_SRID)

    zones = _load_clean_zones(zones_gpkg, srs_7844, tx_to_7855)
    overlays = _load_clean_overlays(overlays_gpkg, srs_7844, tx_to_7855)
    sites = _derive_candidate_sites(
        zones=zones,
        overlays=overlays,
        tx_to_7844=tx_to_7844,
        tx_to_7855=tx_to_7855,
        min_area_ha=min_area_ha,
    )
    _write_outputs_gpkg(out_gpkg, srs_7844, zones, overlays, sites)

    return SuitabilitySummary(
        out_gpkg=Path(out_gpkg),
        zones_clean_count=len(zones),
        zones_repaired_count=sum(1 for z in zones if z.was_repaired),
        overlays_clean_count=len(overlays),
        overlays_repaired_count=sum(1 for o in overlays if o.was_repaired),
        hard_exclusion_count=sum(1 for o in overlays if o.is_hard_exclusion),
        candidate_site_count=len(sites),
        total_candidate_area_ha=round(sum(s.area_ha for s in sites), 4),
        sites_with_soft_overlays=sum(1 for s in sites if s.soft_overlay_codes != ""),
    )


def _resolve_pg_dsn(pg_dsn: str | None = None) -> str:
    if pg_dsn is not None and pg_dsn.strip():
        return pg_dsn.strip()
    env_dsn = os.environ.get(ENV_PG_DSN, "").strip()
    if env_dsn:
        return env_dsn
    return DEFAULT_PG_DSN


def _mask_dsn(dsn: str) -> str:
    """Redact passwords from PostgreSQL URI connection strings."""
    return re.sub(r"(postgres(?:ql)?://[^:/@]+:)([^@]+)(@)", r"\1***\3", dsn)


def _find_psql_executable() -> str | None:
    on_path = shutil.which("psql")
    if on_path:
        return on_path
    if HOMEBREW_PSQL_PATH.is_file() and os.access(HOMEBREW_PSQL_PATH, os.X_OK):
        return str(HOMEBREW_PSQL_PATH)
    return None


def run_suitability_postgis(
    sql_path: Path = DEFAULT_SQL_PATH,
    pg_dsn: str | None = None,
) -> str:
    """Execute `sql/02_suitability_phase1.sql` against a PostgreSQL/PostGIS database."""
    path = Path(sql_path)
    if not path.is_file():
        raise FileNotFoundError(f"Suitability SQL script not found: {path}")

    sql_text = path.read_text(encoding="utf-8")
    resolved_dsn = _resolve_pg_dsn(pg_dsn)

    try:
        psycopg = importlib.import_module("psycopg")
    except ImportError:
        psycopg = None

    if psycopg is not None:
        try:
            with psycopg.connect(resolved_dsn, autocommit=False) as conn:
                conn.execute(sql_text)
                conn.commit()
            return "psycopg"
        except Exception as exc:
            raise RuntimeError(
                f"Failed to execute {path} via psycopg ({_mask_dsn(resolved_dsn)}): {exc}"
            ) from exc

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
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise RuntimeError(
            f"Failed to execute {path} via psql ({_mask_dsn(resolved_dsn)}): "
            f"{stderr or f'exit code {exc.returncode}'}"
        ) from exc
    return f"psql ({psql_bin})"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the Phase 1 suitability engine."""
    parser = argparse.ArgumentParser(
        description="Run Phase 1 Greater Bendigo solar siting suitability pipeline."
    )
    parser.add_argument(
        "--mode",
        choices=("local", "postgis"),
        default="local",
        help="Execution mode: offline GDAL/OGR GeoPackage ('local', default) or PostGIS SQL ('postgis').",
    )
    parser.add_argument(
        "--zones-gpkg",
        type=Path,
        default=DEFAULT_ZONES_GPKG,
        help=f"Input planning zones GeoPackage (default: {DEFAULT_ZONES_GPKG})",
    )
    parser.add_argument(
        "--overlays-gpkg",
        type=Path,
        default=DEFAULT_OVERLAYS_GPKG,
        help=f"Input planning overlays GeoPackage (default: {DEFAULT_OVERLAYS_GPKG})",
    )
    parser.add_argument(
        "--out-gpkg",
        type=Path,
        default=DEFAULT_OUT_GPKG,
        help=f"Output multi-layer GeoPackage (default: {DEFAULT_OUT_GPKG})",
    )
    parser.add_argument(
        "--min-area-ha",
        type=float,
        default=DEFAULT_MIN_AREA_HA,
        help=f"Minimum contiguous candidate site area in ha (default: {DEFAULT_MIN_AREA_HA})",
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
        help=f"Path to PostGIS suitability SQL for --mode postgis (default: {DEFAULT_SQL_PATH})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on success and 1 on error."""
    args = parse_args(argv)
    try:
        if args.mode == "postgis":
            method = run_suitability_postgis(sql_path=args.sql_path, pg_dsn=args.pg_dsn)
            print(f"[POSTGIS OK] Executed {args.sql_path} via {method}")
            return 0

        summary = run_suitability_local(
            zones_gpkg=args.zones_gpkg,
            overlays_gpkg=args.overlays_gpkg,
            out_gpkg=args.out_gpkg,
            min_area_ha=args.min_area_ha,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"[LOCAL OK] Wrote {summary.out_gpkg}")
    print(
        f"  planning_zones_clean:    {summary.zones_clean_count} features "
        f"(repaired: {summary.zones_repaired_count})"
    )
    print(
        f"  planning_overlays_clean: {summary.overlays_clean_count} features "
        f"(repaired: {summary.overlays_repaired_count}, hard exclusions: {summary.hard_exclusion_count})"
    )
    print(
        f"  candidate_solar_sites:   {summary.candidate_site_count} sites, "
        f"total {summary.total_candidate_area_ha:.4f} ha "
        f"(with soft overlays: {summary.sites_with_soft_overlays})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
