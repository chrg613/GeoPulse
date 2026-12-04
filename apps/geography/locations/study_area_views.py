"""API views for StudyArea creation, lifecycle management, and preparation (Phase 2F)."""

from __future__ import annotations

import json
from typing import Any

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from apps.accessibility.models import GridCell, PopulationDataset
from apps.geography.locations.study_area_service import (
    DuplicateStudyAreaError,
    create_study_area,
)
from apps.geography.locations.validators import BoundaryValidationError
from apps.geography.models import (
    OSMFeature,
    RegionalDataArtifact,
    StudyArea,
    StudyAreaDatasetLink,
    StudyAreaPreparation,
)
from apps.geography.preparation.service import (
    cancel_study_area_preparation,
    enqueue_study_area_preparation,
    retry_study_area_preparation,
)


def _error_response(message: str, status: int = 400, code: str = "bad_request", extra: dict[str, Any] | None = None) -> JsonResponse:
    payload: dict[str, Any] = {"error": message, "code": code}
    if extra:
        payload.update(extra)
    return JsonResponse(payload, status=status)


def _check_study_area_access(request: HttpRequest, study_area: StudyArea, need_write: bool = False) -> bool:
    """Owner check: Public areas (owner=None) readable by all; write requires owner or superuser."""
    if study_area.owner is None:
        return True
    if not request.user.is_authenticated:
        return False
    if request.user.is_superuser or request.user.is_staff:
        return True
    return study_area.owner_id == request.user.id


@csrf_exempt
@require_http_methods(["GET", "POST"])
def study_areas_collection(request: HttpRequest) -> JsonResponse:
    """GET /api/v1/study-areas/ — list accessible study areas with readiness metadata.
    POST /api/v1/study-areas/ — create a new StudyArea with boundary validation.
    """
    if request.method == "POST":
        return _study_area_create(request)

    # GET: List accessible StudyAreas
    qs = StudyArea.objects.all().order_by("name")
    if request.user.is_authenticated and not (request.user.is_staff or request.user.is_superuser):
        from django.db.models import Q
        qs = qs.filter(Q(owner__isnull=True) | Q(owner=request.user))
    elif not request.user.is_authenticated:
        qs = qs.filter(owner__isnull=True)

    data = []
    for sa in qs:
        bbox = list(sa.boundary.extent) if sa.boundary else None
        meta = sa.metadata or {}
        is_query_bbox = bool(meta.get("is_query_bbox") or "pilot" in (sa.slug or "").lower())

        pop_dataset = (
            PopulationDataset.objects.filter(cells__study_area=sa)
            .order_by("-reference_epoch")
            .first()
        )
        pop_count = GridCell.objects.filter(study_area=sa).count()
        osm_count = OSMFeature.objects.filter(geometry__intersects=sa.boundary).count()
        runs_count = sa.analysis_runs.filter(status="succeeded").count()

        latest_prep = sa.preparations.order_by("-created_at").first()

        data.append({
            "id": sa.pk,
            "name": sa.name,
            "slug": sa.slug,
            "city": sa.city,
            "state": sa.state,
            "country_code": sa.country_code,
            "status": sa.status,
            "boundary_kind": sa.boundary_kind,
            "boundary_source_ref": sa.boundary_source_ref,
            "area_km2": sa.area_km2,
            "bbox": bbox,
            "is_query_bounding_box": is_query_bbox,
            "boundary_caveat": (
                "Rectangular query window / pilot bounds, not an official administrative boundary."
                if is_query_bbox
                else None
            ),
            "grid_cells_count": pop_count,
            "osm_features_count": osm_count,
            "population_dataset": (
                {
                    "id": pop_dataset.pk,
                    "name": pop_dataset.name,
                    "product": pop_dataset.product,
                    "epoch": pop_dataset.reference_epoch,
                    "epoch_kind": pop_dataset.epoch_kind,
                }
                if pop_dataset
                else None
            ),
            "successful_runs_count": runs_count,
            "is_ready": sa.status == StudyArea.Status.READY,
            "is_owner": (sa.owner_id == request.user.id) if request.user.is_authenticated else False,
            "is_public": sa.owner is None,
            "latest_preparation": {
                "id": latest_prep.id,
                "status": latest_prep.status,
                "stage": latest_prep.stage,
                "progress_pct": latest_prep.progress_pct,
            } if latest_prep else None,
        })

    return JsonResponse({"study_areas": data, "count": len(data)})


def _study_area_create(request: HttpRequest) -> JsonResponse:
    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _error_response("Malformed JSON body.", status=400, code="invalid_json")

    name = body.get("name", "").strip()
    boundary_input = body.get("boundary")
    boundary_kind = body.get("boundary_kind", StudyArea.BoundaryKind.ADMINISTRATIVE)
    boundary_source_ref = body.get("boundary_source_ref", "").strip()
    city = body.get("city", "").strip()
    state = body.get("state", "").strip()
    country_code = body.get("country_code", "IN").strip()
    metadata = body.get("metadata", {})
    allow_duplicate = bool(body.get("allow_duplicate", False))
    slug = body.get("slug", "").strip() or None

    if not name:
        return _error_response("Field 'name' is required.", status=400, code="missing_name")
    if not boundary_input:
        return _error_response("Field 'boundary' is required.", status=400, code="missing_boundary")

    try:
        sa, meta = create_study_area(
            name=name,
            boundary_input=boundary_input,
            user=request.user,
            boundary_kind=boundary_kind,
            boundary_source_ref=boundary_source_ref,
            city=city,
            state=state,
            country_code=country_code,
            metadata=metadata,
            allow_duplicate=allow_duplicate,
            slug=slug,
        )
    except BoundaryValidationError as bve:
        return _error_response(str(bve), status=400, code="invalid_boundary")
    except DuplicateStudyAreaError as dse:
        return _error_response(
            str(dse),
            status=409,
            code="duplicate_study_area",
            extra={
                "existing_slug": dse.existing_slug,
                "existing_id": dse.existing_study_area.id if dse.existing_study_area else None,
            },
        )
    except Exception as exc:
        return _error_response(f"Failed to create StudyArea: {exc}", status=500, code="server_error")

    # Set newly created area as the active StudyArea in the session
    request.session["active_study_area_slug"] = sa.slug
    request.session.modified = True

    return JsonResponse(
        {
            "id": sa.id,
            "name": sa.name,
            "slug": sa.slug,
            "city": sa.city,
            "state": sa.state,
            "country_code": sa.country_code,
            "status": sa.status,
            "boundary_kind": sa.boundary_kind,
            "boundary_source_ref": sa.boundary_source_ref,
            "area_km2": sa.area_km2,
            "bbox": list(sa.boundary.extent),
            "created_at": sa.created_at.isoformat(),
            "validation": meta,
        },
        status=201,
    )


@require_http_methods(["GET"])
def study_area_detail(request: HttpRequest, slug: str) -> JsonResponse:
    """GET /api/v1/study-areas/<slug>/ — detail view with boundary geometry, dataset links, and status."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea '{slug}' not found.", status=404, code="not_found")

    if not _check_study_area_access(request, sa):
        return _error_response("You do not have permission to view this StudyArea.", status=403, code="forbidden")

    dataset_links = []
    for link in sa.dataset_links.select_related("artifact").all():
        art = link.artifact
        dataset_links.append({
            "id": link.id,
            "role": link.role,
            "coverage_status": link.coverage_status,
            "is_active": link.is_active,
            "artifact": {
                "id": art.id,
                "name": art.name,
                "artifact_type": art.artifact_type,
                "status": art.status,
                "source_version": art.source_version,
                "license_name": art.license_name,
                "attribution": art.attribution,
                "file_size_bytes": art.file_size_bytes,
            },
        })

    latest_prep = sa.preparations.order_by("-created_at").first()

    geojson_geom = json.loads(sa.boundary.geojson) if sa.boundary else None

    return JsonResponse({
        "id": sa.id,
        "name": sa.name,
        "slug": sa.slug,
        "city": sa.city,
        "state": sa.state,
        "country_code": sa.country_code,
        "status": sa.status,
        "boundary_kind": sa.boundary_kind,
        "boundary_source_ref": sa.boundary_source_ref,
        "area_km2": sa.area_km2,
        "bbox": list(sa.boundary.extent) if sa.boundary else None,
        "geometry": geojson_geom,
        "dataset_links": dataset_links,
        "latest_preparation": {
            "id": latest_prep.id,
            "status": latest_prep.status,
            "stage": latest_prep.stage,
            "progress_pct": latest_prep.progress_pct,
            "osm_status": latest_prep.osm_status,
            "population_status": latest_prep.population_status,
            "routing_status": latest_prep.routing_status,
            "created_at": latest_prep.created_at.isoformat(),
        } if latest_prep else None,
        "created_at": sa.created_at.isoformat(),
        "updated_at": sa.updated_at.isoformat(),
    })


@csrf_exempt
@require_http_methods(["POST"])
def study_area_prepare(request: HttpRequest, slug: str) -> JsonResponse:
    """POST /api/v1/study-areas/<slug>/prepare/ — enqueue data preparation for a StudyArea."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea '{slug}' not found.", status=404, code="not_found")

    if not _check_study_area_access(request, sa, need_write=True):
        return _error_response("You do not have permission to prepare this StudyArea.", status=403, code="forbidden")

    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = {}

    options = body.get("options", {})
    force = bool(body.get("force", False))

    prep = enqueue_study_area_preparation(
        study_area=sa,
        user=request.user,
        requested_options=options,
        force=force,
    )

    return JsonResponse(
        {
            "status": prep.status,
            "preparation_id": prep.id,
            "stage": prep.stage,
            "progress_pct": prep.progress_pct,
            "osm_status": prep.osm_status,
            "population_status": prep.population_status,
            "routing_status": prep.routing_status,
            "created_at": prep.created_at.isoformat(),
        },
        status=202,
    )


@require_http_methods(["GET"])
def study_area_preparation_status(request: HttpRequest, slug: str) -> JsonResponse:
    """GET /api/v1/study-areas/<slug>/preparation/ — poll preparation status and logs."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea '{slug}' not found.", status=404, code="not_found")

    prep = sa.preparations.order_by("-created_at").first()
    if not prep:
        return JsonResponse({
            "preparation": None,
            "study_area_status": sa.status,
            "message": "No preparation job has been queued for this StudyArea.",
        })

    return JsonResponse({
        "preparation": {
            "id": prep.id,
            "status": prep.status,
            "stage": prep.stage,
            "progress_pct": prep.progress_pct,
            "osm_status": prep.osm_status,
            "population_status": prep.population_status,
            "routing_status": prep.routing_status,
            "retry_count": prep.retry_count,
            "celery_task_id": prep.celery_task_id,
            "error_message": prep.error_message,
            "log_entries": prep.log_entries,
            "started_at": prep.started_at.isoformat() if prep.started_at else None,
            "finished_at": prep.finished_at.isoformat() if prep.finished_at else None,
            "created_at": prep.created_at.isoformat(),
        },
        "study_area_status": sa.status,
    })


@csrf_exempt
@require_http_methods(["POST"])
def study_area_preparation_retry(request: HttpRequest, slug: str) -> JsonResponse:
    """POST /api/v1/study-areas/<slug>/preparation/retry/ — retry a failed/partial preparation job."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea '{slug}' not found.", status=404, code="not_found")

    if not _check_study_area_access(request, sa, need_write=True):
        return _error_response("You do not have permission to retry preparation for this StudyArea.", status=403, code="forbidden")

    prep = sa.preparations.order_by("-created_at").first()
    if not prep:
        return _error_response("No existing preparation found to retry. Call /prepare/ instead.", status=400, code="no_prep")

    if prep.status in [StudyAreaPreparation.Status.RUNNING, StudyAreaPreparation.Status.PENDING]:
        return _error_response("Preparation is already running.", status=409, code="already_running")

    new_prep = retry_study_area_preparation(prep, user=request.user)
    return JsonResponse(
        {
            "status": new_prep.status,
            "preparation_id": new_prep.id,
            "stage": new_prep.stage,
            "progress_pct": new_prep.progress_pct,
            "retry_count": new_prep.retry_count,
        },
        status=202,
    )


@csrf_exempt
@require_http_methods(["POST"])
def study_area_preparation_cancel(request: HttpRequest, slug: str) -> JsonResponse:
    """POST /api/v1/study-areas/<slug>/preparation/cancel/ — cancel an active preparation job."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea '{slug}' not found.", status=404, code="not_found")

    if not _check_study_area_access(request, sa, need_write=True):
        return _error_response("You do not have permission to cancel preparation for this StudyArea.", status=403, code="forbidden")

    prep = sa.preparations.order_by("-created_at").first()
    if not prep or prep.status not in [StudyAreaPreparation.Status.PENDING, StudyAreaPreparation.Status.RUNNING]:
        return _error_response("No active preparation job to cancel.", status=400, code="not_running")

    cancelled = cancel_study_area_preparation(prep, user=request.user)
    return JsonResponse({"cancelled": cancelled, "preparation_id": prep.id, "status": prep.status})
