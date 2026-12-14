"""Read-only FastAPI service for Greater Bendigo Phase 1 solar siting & DQ outputs."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi import Path as FastAPIPath
from pydantic import BaseModel, ConfigDict, Field, ValidationError

try:
    from osgeo import gdal, ogr, osr
except ImportError:  # pragma: no cover - surfaced with actionable error at runtime
    gdal = None  # type: ignore[assignment]
    ogr = None  # type: ignore[assignment]
    osr = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SITES_GPKG = PROJECT_ROOT / "data" / "processed" / "bendigo_phase1_outputs.gpkg"
DEFAULT_DQ_JSON = PROJECT_ROOT / "data" / "processed" / "dq_report_phase1.json"

ENV_SITES_GPKG = "VIC_SITES_GPKG"
ENV_DQ_JSON = "VIC_DQ_JSON"

SERVICE_NAME = "vic-solar-siting-api"
EXPECTED_SRID = 7844
CRS_STORAGE = "EPSG:7844"
CRS_METRIC = "EPSG:7855"
LAYER_CANDIDATE_SITES = "candidate_solar_sites"

REQUIRED_SITE_FIELDS: frozenset[str] = frozenset(
    {
        "site_id",
        "source_zone_pfis",
        "source_zone_codes",
        "lga",
        "area_ha",
        "perimeter_m",
        "compactness_pp",
        "soft_overlay_codes",
        "soft_overlay_overlap_ha",
        "centroid_lon",
        "centroid_lat",
        "created_at",
    }
)

CheckStatus = Literal["PASS", "FAIL", "WARN", "INFO"]
CheckSeverity = Literal["CRITICAL", "WARN", "INFO"]
OverallStatus = Literal["PASS", "FAIL"]


class DataUnavailableError(RuntimeError):
    """Raised when a required Phase 1 artifact is missing, unreadable, or invalid."""


class HealthResponse(BaseModel):
    """Service liveness, CRS contract, and processed artifact availability."""

    status: Literal["ok"] = "ok"
    service: str = SERVICE_NAME
    crs_storage: str = CRS_STORAGE
    crs_metric: str = CRS_METRIC
    sites_data_available: bool
    dq_report_available: bool


class SiteSummary(BaseModel):
    """Attribute and provenance summary for a single candidate solar site."""

    model_config = ConfigDict(allow_inf_nan=False)

    site_id: int = Field(ge=1)
    source_zone_pfis: list[int]
    source_zone_codes: list[str]
    lga: str
    area_ha: float = Field(ge=0.0)
    perimeter_m: float = Field(ge=0.0)
    compactness_pp: float = Field(ge=0.0, le=1.0)
    has_soft_overlay: bool
    soft_overlay_codes: list[str]
    soft_overlay_overlap_ha: float = Field(ge=0.0)
    centroid_lon: float = Field(ge=-180.0, le=180.0)
    centroid_lat: float = Field(ge=-90.0, le=90.0)
    created_at: str


class SiteListResponse(BaseModel):
    """Paginated list of candidate solar sites ordered by area descending, site ID ascending."""

    total_matching: int = Field(ge=0)
    returned: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)
    crs_storage: str = CRS_STORAGE
    crs_metric: str = CRS_METRIC
    sites: list[SiteSummary]


class DqCheckItem(BaseModel):
    """Individual geospatial data quality check outcome."""

    dataset: str
    check_name: str
    severity: CheckSeverity
    status: CheckStatus
    metric_value: str
    threshold: str
    details: str


class _RawDqReport(BaseModel):
    """Internal schema matching the on-disk JSON produced by `src/run_dq.py`."""

    model_config = ConfigDict(extra="ignore")

    run_id: str = Field(min_length=1)
    run_ts: str = Field(min_length=1)
    target_env: str = Field(min_length=1)
    overall_status: OverallStatus
    critical_failures: int = Field(ge=0)
    warnings: int = Field(ge=0)
    checks: list[DqCheckItem]


class DqReportResponse(BaseModel):
    """Latest DQ run summary along with the (optionally filtered) check records."""

    run_id: str
    run_ts: str
    target_env: str
    overall_status: OverallStatus
    critical_failures: int = Field(ge=0)
    warnings: int = Field(ge=0)
    total_checks: int = Field(ge=0)
    returned_checks: int = Field(ge=0)
    checks: list[DqCheckItem]


def _require_osgeo() -> None:
    if gdal is None or ogr is None or osr is None:
        raise DataUnavailableError("Geospatial GDAL/OGR runtime is not available.")
    gdal.UseExceptions()
    ogr.UseExceptions()
    osr.UseExceptions()


def resolve_artifact_paths(
    sites_gpkg: Path | None = None,
    dq_json: Path | None = None,
) -> tuple[Path, Path]:
    """Resolve artifact paths from explicit arguments, environment variables, or defaults."""
    resolved_sites = (
        Path(sites_gpkg)
        if sites_gpkg is not None
        else Path(os.environ.get(ENV_SITES_GPKG, "").strip() or DEFAULT_SITES_GPKG)
    )
    resolved_dq = (
        Path(dq_json)
        if dq_json is not None
        else Path(os.environ.get(ENV_DQ_JSON, "").strip() or DEFAULT_DQ_JSON)
    )
    return resolved_sites, resolved_dq


def _parse_csv_strings(raw: object) -> list[str]:
    """Split a comma-separated attribute into stripped non-empty strings."""
    if raw is None:
        return []
    return [token.strip() for token in str(raw).split(",") if token.strip()]


def _parse_csv_ints(raw: object) -> list[int]:
    """Split a comma-separated integer attribute into a list of ints."""
    return [int(token) for token in _parse_csv_strings(raw)]


def _validate_layer_contract(layer: ogr.Layer) -> None:
    """Enforce the EPSG:7844 storage CRS invariant and required attribute columns."""
    srs = layer.GetSpatialRef()
    if srs is None:
        raise DataUnavailableError(
            f"Layer '{LAYER_CANDIDATE_SITES}' has no spatial reference system; "
            f"expected {CRS_STORAGE}."
        )

    srs_check = srs.Clone()
    srs_check.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    try:
        srs_check.AutoIdentifyEPSG()
    except RuntimeError:
        pass
    auth_name = srs_check.GetAuthorityName(None)
    auth_code = srs_check.GetAuthorityCode(None)
    if auth_name != "EPSG" or auth_code != str(EXPECTED_SRID):
        detected = f"{auth_name}:{auth_code}" if auth_name and auth_code else "UNKNOWN"
        raise DataUnavailableError(
            f"Layer '{LAYER_CANDIDATE_SITES}' uses unsupported CRS {detected}; "
            f"expected {CRS_STORAGE}."
        )

    layer_defn = layer.GetLayerDefn()
    field_names = {
        layer_defn.GetFieldDefn(idx).GetName() for idx in range(layer_defn.GetFieldCount())
    }
    missing_fields = sorted(REQUIRED_SITE_FIELDS - field_names)
    if missing_fields:
        raise DataUnavailableError(
            f"Layer '{LAYER_CANDIDATE_SITES}' is missing required fields: "
            f"{', '.join(missing_fields)}."
        )


def _feature_to_site_summary(feature: ogr.Feature) -> SiteSummary:
    """Convert an OGR feature from `candidate_solar_sites` into a validated `SiteSummary`."""
    soft_codes = _parse_csv_strings(feature.GetField("soft_overlay_codes"))
    return SiteSummary(
        site_id=feature.GetField("site_id"),
        source_zone_pfis=_parse_csv_ints(feature.GetField("source_zone_pfis")),
        source_zone_codes=_parse_csv_strings(feature.GetField("source_zone_codes")),
        lga=feature.GetField("lga"),
        area_ha=feature.GetField("area_ha"),
        perimeter_m=feature.GetField("perimeter_m"),
        compactness_pp=feature.GetField("compactness_pp"),
        has_soft_overlay=bool(soft_codes),
        soft_overlay_codes=soft_codes,
        soft_overlay_overlap_ha=feature.GetField("soft_overlay_overlap_ha"),
        centroid_lon=feature.GetField("centroid_lon"),
        centroid_lat=feature.GetField("centroid_lat"),
        created_at=feature.GetField("created_at"),
    )


def load_candidate_sites(gpkg_path: Path) -> list[SiteSummary]:
    """Read, validate, and deterministically sort candidate solar sites from a GeoPackage."""
    _require_osgeo()
    if not gpkg_path.is_file():
        raise DataUnavailableError("Candidate solar sites GeoPackage is not available.")

    try:
        ds = ogr.Open(str(gpkg_path), 0)
    except (RuntimeError, OSError) as exc:
        raise DataUnavailableError(
            "Candidate solar sites GeoPackage could not be opened."
        ) from exc

    if ds is None:
        raise DataUnavailableError("Candidate solar sites GeoPackage could not be opened.")

    layer = None
    feature = None
    try:
        layer = ds.GetLayerByName(LAYER_CANDIDATE_SITES)
        if layer is None:
            raise DataUnavailableError(
                f"Expected layer '{LAYER_CANDIDATE_SITES}' was not found in GeoPackage."
            )

        _validate_layer_contract(layer)

        sites: list[SiteSummary] = []
        layer.ResetReading()
        for feature in layer:
            try:
                sites.append(_feature_to_site_summary(feature))
            except (TypeError, ValueError, ValidationError) as exc:
                raise DataUnavailableError(
                    "Candidate solar sites layer contains malformed attribute values."
                ) from exc
    except DataUnavailableError:
        raise
    except RuntimeError as exc:
        raise DataUnavailableError(
            "Failed while reading candidate solar sites GeoPackage."
        ) from exc
    finally:
        feature = None
        layer = None
        ds = None

    sites.sort(key=lambda site: (-site.area_ha, site.site_id))
    return sites


def _is_sites_gpkg_available(gpkg_path: Path) -> bool:
    """Return True iff the sites GeoPackage exists and passes layer, CRS, and schema checks."""
    if not gpkg_path.is_file():
        return False
    try:
        _require_osgeo()
        ds = ogr.Open(str(gpkg_path), 0)
    except (DataUnavailableError, RuntimeError, OSError):
        return False
    if ds is None:
        return False

    layer = None
    try:
        layer = ds.GetLayerByName(LAYER_CANDIDATE_SITES)
        if layer is None:
            return False
        _validate_layer_contract(layer)
        return True
    except (DataUnavailableError, RuntimeError):
        return False
    finally:
        layer = None
        ds = None


def load_dq_report(dq_json_path: Path) -> _RawDqReport:
    """Read and schema-validate the Phase 1 DQ JSON report."""
    if not dq_json_path.is_file():
        raise DataUnavailableError("DQ report artifact is not available.")

    try:
        raw_text = dq_json_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DataUnavailableError("DQ report artifact could not be read.") from exc

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise DataUnavailableError("DQ report artifact is not valid JSON.") from exc

    try:
        return _RawDqReport.model_validate(payload)
    except ValidationError as exc:
        raise DataUnavailableError("DQ report artifact failed schema validation.") from exc


def _is_dq_report_available(dq_json_path: Path) -> bool:
    """Return True iff the DQ JSON report exists and passes schema validation."""
    try:
        load_dq_report(dq_json_path)
        return True
    except DataUnavailableError:
        return False


def create_app(
    sites_gpkg: Path | None = None,
    dq_json: Path | None = None,
) -> FastAPI:
    """Create a configured FastAPI application bound to Phase 1 processed artifacts."""
    resolved_sites_gpkg, resolved_dq_json = resolve_artifact_paths(
        sites_gpkg=sites_gpkg,
        dq_json=dq_json,
    )

    api = FastAPI(
        title="Victoria Solar Siting API",
        description=(
            "Read-only geospatial API serving Greater Bendigo Phase 1 candidate utility-scale "
            "solar sites (stored in EPSG:7844, metric calculations in EPSG:7855) and automated "
            "data quality run reports."
        ),
        version="0.1.0",
    )
    api.state.sites_gpkg = resolved_sites_gpkg
    api.state.dq_json = resolved_dq_json

    @api.get(
        "/health",
        response_model=HealthResponse,
        tags=["health"],
        summary="Service health and artifact readiness",
    )
    def get_health() -> HealthResponse:
        return HealthResponse(
            sites_data_available=_is_sites_gpkg_available(resolved_sites_gpkg),
            dq_report_available=_is_dq_report_available(resolved_dq_json),
        )

    @api.get(
        "/sites",
        response_model=SiteListResponse,
        tags=["sites"],
        summary="List and filter candidate utility-scale solar sites",
        responses={
            422: {"description": "Invalid query parameter or area range."},
            503: {"description": "Candidate sites GeoPackage is unavailable or invalid."},
        },
    )
    def list_sites(
        min_area_ha: Annotated[
            float,
            Query(
                ge=0.0,
                allow_inf_nan=False,
                description="Minimum contiguous site area in hectares (EPSG:7855).",
            ),
        ] = 50.0,
        max_area_ha: Annotated[
            float | None,
            Query(
                ge=0.0,
                allow_inf_nan=False,
                description="Optional maximum contiguous site area in hectares (EPSG:7855).",
            ),
        ] = None,
        has_soft_overlay: Annotated[
            bool | None,
            Query(description="Filter by presence of advisory (soft) planning overlays."),
        ] = None,
        min_compactness: Annotated[
            float | None,
            Query(
                ge=0.0,
                le=1.0,
                allow_inf_nan=False,
                description="Minimum Polsby-Popper compactness score in [0, 1].",
            ),
        ] = None,
        limit: Annotated[
            int,
            Query(ge=1, le=200, description="Maximum number of sites returned per page."),
        ] = 20,
        offset: Annotated[
            int,
            Query(ge=0, description="Number of matching sites to skip."),
        ] = 0,
    ) -> SiteListResponse:
        if max_area_ha is not None and max_area_ha < min_area_ha:
            raise HTTPException(
                status_code=422,
                detail="max_area_ha must be greater than or equal to min_area_ha.",
            )

        try:
            sites = load_candidate_sites(resolved_sites_gpkg)
        except DataUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        filtered = [
            site
            for site in sites
            if site.area_ha >= min_area_ha
            and (max_area_ha is None or site.area_ha <= max_area_ha)
            and (has_soft_overlay is None or site.has_soft_overlay == has_soft_overlay)
            and (min_compactness is None or site.compactness_pp >= min_compactness)
        ]
        page = filtered[offset : offset + limit]

        return SiteListResponse(
            total_matching=len(filtered),
            returned=len(page),
            limit=limit,
            offset=offset,
            sites=page,
        )

    @api.get(
        "/sites/{site_id}",
        response_model=SiteSummary,
        tags=["sites"],
        summary="Fetch a single candidate solar site by ID",
        responses={
            404: {"description": "Candidate site not found."},
            503: {"description": "Candidate sites GeoPackage is unavailable or invalid."},
        },
    )
    def get_site(
        site_id: Annotated[int, FastAPIPath(ge=1, description="Candidate site identifier.")],
    ) -> SiteSummary:
        try:
            sites = load_candidate_sites(resolved_sites_gpkg)
        except DataUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        for site in sites:
            if site.site_id == site_id:
                return site

        raise HTTPException(status_code=404, detail=f"Candidate site {site_id} not found.")

    @api.get(
        "/dq/latest",
        response_model=DqReportResponse,
        tags=["dq"],
        summary="Fetch the latest Phase 1 geospatial DQ report",
        responses={
            503: {"description": "DQ report JSON is unavailable or malformed."},
        },
    )
    def get_latest_dq_report(
        status: Annotated[
            CheckStatus | None,
            Query(description="Filter DQ checks by outcome status."),
        ] = None,
        severity: Annotated[
            CheckSeverity | None,
            Query(description="Filter DQ checks by severity level."),
        ] = None,
    ) -> DqReportResponse:
        try:
            report = load_dq_report(resolved_dq_json)
        except DataUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        filtered_checks = [
            chk
            for chk in report.checks
            if (status is None or chk.status == status)
            and (severity is None or chk.severity == severity)
        ]

        return DqReportResponse(
            run_id=report.run_id,
            run_ts=report.run_ts,
            target_env=report.target_env,
            overall_status=report.overall_status,
            critical_failures=report.critical_failures,
            warnings=report.warnings,
            total_checks=len(report.checks),
            returned_checks=len(filtered_checks),
            checks=filtered_checks,
        )

    return api


app = create_app()
