"""Versioned REST API views (v1) for GeoPulse spatial analytics platform."""

from __future__ import annotations

import csv
import json
import math
from typing import Any

from django.contrib.gis.geos import Point, Polygon
from django.core.paginator import Paginator
from django.db.models import Count, Prefetch, Q
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accessibility.analysis.engine import AccessibilityAnalysisEngine
from apps.accessibility.analysis.gaps import (
    compute_coverage_summary,
    compute_marginal_bands,
    compute_cell_deprivation,
    compute_study_area_summary,
    validate_gap_request,
)
from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    GridCell,
    PopulationDataset,
)
from apps.geography.audit import OSMImportAuditor
from apps.geography.accessibility import extract_station_access_candidates
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea
from apps.geography.routing import (
    ValhallaConnectionError,
    ValhallaHTTPError,
    ValhallaInvalidCoordinateError,
    ValhallaMissingConfigError,
    ValhallaResponseError,
    ValhallaTimeoutError,
    pedestrian_isochrone,
)

MAX_GEOJSON_LIMIT = 1000
DEFAULT_GEOJSON_LIMIT = 500


def _parse_bbox(bbox_str: str | None) -> Polygon | None:
    """Parse 'min_lon,min_lat,max_lon,max_lat' into a Polygon, or return None."""
    if not bbox_str:
        return None
    try:
        parts = [float(p.strip()) for p in bbox_str.split(",")]
        if len(parts) != 4:
            return None
        min_lon, min_lat, max_lon, max_lat = parts
        if min_lon >= max_lon or min_lat >= max_lat:
            return None
        return Polygon.from_bbox((min_lon, min_lat, max_lon, max_lat))
    except (ValueError, TypeError):
        return None


def _error_response(message: str, status: int = 400, code: str = "bad_request") -> JsonResponse:
    """Standardized error JSON."""
    return JsonResponse(
        {
            "error": {
                "code": code,
                "message": message,
                "timestamp": timezone.now().isoformat(),
            }
        },
        status=status,
    )


def _can_access_run(user, run: AnalysisRun) -> bool:
    """Return True if user can access run. Null owner = shared demo run."""
    if run.owner is None:
        return True
    if not user.is_authenticated:
        return False
    return run.owner_id == user.pk or user.is_staff


def _can_access_scenario(user, scenario) -> bool:
    """Return True if user can access scenario."""
    if scenario.owner is None:
        return _can_access_run(user, scenario.baseline_run)
    if not user.is_authenticated:
        return False
    return scenario.owner_id == user.pk or user.is_staff


def _can_access_profile(user, profile: AnalysisProfile) -> bool:
    """Return True if user can access profile."""
    if profile.owner is None or profile.is_default:
        return True
    if not user.is_authenticated:
        return False
    return profile.owner_id == user.pk or user.is_staff


# ---------------------------------------------------------------------------
# 1. Study Areas
# ---------------------------------------------------------------------------


@require_GET
def study_areas_list(request: HttpRequest) -> JsonResponse:
    """GET /api/v1/study-areas/ — list available study areas and metadata."""
    areas = StudyArea.objects.all().order_by("name")
    data = []
    for sa in areas:
        bbox = list(sa.boundary.extent) if sa.boundary else None
        meta = sa.metadata or {}
        is_query_bbox = bool(meta.get("is_query_bbox") or "pilot" in (sa.slug or "").lower())

        pop_dataset = (
            PopulationDataset.objects.filter(cells__study_area=sa)
            .order_by("-reference_epoch")
            .first()
        )
        pop_count = (
            GridCell.objects.filter(study_area=sa).count()
        )
        runs_count = sa.analysis_runs.filter(status=AnalysisRun.Status.SUCCEEDED).count()

        data.append(
            {
                "id": sa.pk,
                "name": sa.name,
                "slug": sa.slug,
                "bbox": bbox,
                "is_query_bounding_box": is_query_bbox,
                "boundary_caveat": (
                    "Rectangular query window / pilot bounds, not an official administrative boundary."
                    if is_query_bbox
                    else None
                ),
                "grid_cells_count": pop_count,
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
            }
        )

    return JsonResponse({"study_areas": data, "count": len(data)})


@require_GET
def study_area_summary(request: HttpRequest, slug: str) -> JsonResponse:
    """GET /api/v1/study-areas/<slug>/summary/ — complete overview and data quality summary."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea with slug '{slug}' not found.", status=404, code="not_found")

    meta = sa.metadata or {}
    is_query_bbox = bool(meta.get("is_query_bbox") or "pilot" in (sa.slug or "").lower())

    # OSM features counts by category
    cat_counts = dict(
        OSMFeature.objects.values("category")
        .annotate(cnt=Count("id"))
        .values_list("category", "cnt")
    )

    # Latest import batch
    latest_batch = ImportBatch.objects.order_by("-retrieved_at").first()
    audit_summary: dict[str, Any] = {}
    if latest_batch:
        try:
            auditor = OSMImportAuditor(batch_id=latest_batch.pk)
            rep = auditor.run()
            audit_summary = {
                "batch_id": latest_batch.pk,
                "retrieved_at": latest_batch.retrieved_at.isoformat() if latest_batch.retrieved_at else None,
                "status": latest_batch.status,
                "verdict_status": rep.verdict_status,
                "verdict_summary": rep.verdict_summary,
                "advisories": rep.verdict_advisories,
                "issues": rep.verdict_issues,
            }
        except Exception:
            audit_summary = {
                "batch_id": latest_batch.pk,
                "retrieved_at": latest_batch.retrieved_at.isoformat() if latest_batch.retrieved_at else None,
                "status": latest_batch.status,
            }

    # Transit summary (logical stations vs standalone)
    stations_count = OSMFeature.objects.filter(
        osm_type=OSMFeature.OSMType.RELATION,
        tags__public_transport__in=["stop_area", "stop_area_group"],
    ).count()
    members_count = OSMRelationMember.objects.count()

    # Population dataset
    pop_dataset = (
        PopulationDataset.objects.filter(cells__study_area=sa)
        .order_by("-reference_epoch")
        .first()
    )
    pop_cells_qs = GridCell.objects.filter(study_area=sa)
    total_pop = sum(c.population_count for c in pop_cells_qs if c.population_count > 0.0)

    # Latest successful analysis run
    latest_run = (
        AnalysisRun.objects.filter(study_area=sa, status=AnalysisRun.Status.SUCCEEDED)
        .order_by("-completed_at")
        .first()
    )

    summary_data = {
        "study_area": {
            "id": sa.pk,
            "name": sa.name,
            "slug": sa.slug,
            "bbox": list(sa.boundary.extent) if sa.boundary else None,
            "boundary_geojson": json.loads(sa.boundary.geojson) if sa.boundary else None,
            "is_query_bounding_box": is_query_bbox,
            "caveat": (
                "The study area is a rectangular query window used for pilot data acquisition. "
                "It does not represent official municipal boundaries."
                if is_query_bbox
                else None
            ),
        },
        "osm_data": {
            "total_features": sum(cat_counts.values()),
            "category_counts": cat_counts,
            "latest_import": audit_summary,
            "transit": {
                "logical_stations_count": stations_count,
                "relation_members_count": members_count,
            },
        },
        "population": {
            "dataset": (
                {
                    "id": pop_dataset.pk,
                    "name": pop_dataset.name,
                    "product": pop_dataset.product,
                    "publisher": pop_dataset.publisher,
                    "reference_epoch": pop_dataset.reference_epoch,
                    "epoch_kind": pop_dataset.epoch_kind,
                    "citation": pop_dataset.citation,
                    "license": pop_dataset.license_name,
                }
                if pop_dataset
                else None
            ),
            "total_population_represented": round(total_pop, 1),
            "total_cells_count": pop_cells_qs.count(),
            "disclosure": (
                "Population figures are modelled estimates derived from GHS-POP R2023A "
                "calibrated to UN 2025 projections. Values for pixels partially intersecting "
                "the study boundary are allocated by area weighting under a uniform-within-cell assumption."
            ),
        },
        "latest_analysis": (
            {
                "id": latest_run.pk,
                "completed_at": latest_run.completed_at.isoformat() if latest_run.completed_at else None,
                "eligible_population": latest_run.summary_metrics.get("eligible_population"),
                "composite_mean_15m": latest_run.summary_metrics.get("composite_scores", {}).get("mean_score_15"),
                "gini_coefficient_15m": latest_run.summary_metrics.get("composite_scores", {}).get("gini_coefficient_15"),
            }
            if latest_run
            else None
        ),
    }

    return JsonResponse(summary_data)


# ---------------------------------------------------------------------------
# 2. Features GeoJSON
# ---------------------------------------------------------------------------


@require_GET
def study_area_features_geojson(request: HttpRequest, slug: str) -> JsonResponse:
    """GET /api/v1/study-areas/<slug>/features/ — GeoJSON FeatureCollection with category/access/bbox filters."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea with slug '{slug}' not found.", status=404, code="not_found")

    # Category filter (supports comma-separated list or single category)
    category_param = request.GET.get("category")
    selected_categories: list[str] | None = None
    if category_param:
        selected_categories = [c.strip().lower() for c in category_param.split(",") if c.strip()]

    # Access filter (supports comma-separated or single)
    access_param = request.GET.get("access")
    allowed_access: set[str] | None = None
    if access_param:
        allowed_access = {a.strip().lower() for a in access_param.split(",") if a.strip()}

    # Base query for features with geometry
    qs = OSMFeature.objects.filter(geometry__isnull=False).select_related("source_batch")

    if selected_categories is not None:
        qs = qs.filter(category__in=selected_categories)

    # Bounding box filter
    bbox_poly = _parse_bbox(request.GET.get("bbox"))
    if bbox_poly:
        qs = qs.filter(geometry__intersects=bbox_poly)
    elif sa.boundary:
        qs = qs.filter(geometry__intersects=sa.boundary)

    # Limit and cap
    try:
        limit = min(int(request.GET.get("limit", DEFAULT_GEOJSON_LIMIT)), MAX_GEOJSON_LIMIT)
    except (ValueError, TypeError):
        limit = DEFAULT_GEOJSON_LIMIT

    # Logical Transit Station Handling (Phase 4 / Phase 5)
    # Stop-area relations represent logical stations. We extract their entrance candidates
    # to form one logical station destination and avoid double-counting stations and entrances.
    include_transit = selected_categories is None or "transit" in selected_categories
    subsumed_member_pks: set[int] = set()
    subsumed_member_elements: set[tuple[str, int]] = set()
    logical_station_features: list[dict[str, Any]] = []

    if include_transit:
        stop_area_relations = list(
            OSMFeature.objects.filter(
                osm_type=OSMFeature.OSMType.RELATION,
                category=OSMFeature.Category.TRANSIT,
            ).select_related("source_batch")
        )
        # Filter for public_transport stop_area relations
        stop_area_relations = [
            r for r in stop_area_relations
            if (r.tags or {}).get("public_transport") in ("stop_area", "stop_area_group")
            or (r.tags or {}).get("type") in ("public_transport", "stop_area")
        ]

        if stop_area_relations:
            members_qs = (
                OSMRelationMember.objects.filter(relation__in=stop_area_relations)
                .select_related("member_feature")
                .order_by("sequence")
            )
            members_by_rel: dict[int, list[OSMRelationMember]] = {}
            for m in members_qs:
                members_by_rel.setdefault(m.relation_id, []).append(m)
                if m.member_feature_id:
                    subsumed_member_pks.add(m.member_feature_id)
                subsumed_member_elements.add((m.member_type, m.member_ref))

            for rel in stop_area_relations:
                rel_members = members_by_rel.get(rel.pk, [])
                candidates, excluded = extract_station_access_candidates(rel_members)
                if not candidates:
                    continue

                # Derived representative point (centroid of pedestrian entrances)
                rep_lon = sum(c.coordinate[0] for c in candidates) / len(candidates)
                rep_lat = sum(c.coordinate[1] for c in candidates) / len(candidates)
                rep_pt = Point(rep_lon, rep_lat, srid=4326)

                # Spatial filter for logical station
                if bbox_poly and not bbox_poly.contains(rep_pt):
                    continue
                elif sa.boundary and not sa.boundary.buffer(0.005).contains(rep_pt):
                    continue

                # Access filter
                if allowed_access is not None and rel.access_level not in allowed_access:
                    continue

                station_name = rel.name or (rel.tags or {}).get("name") or f"Metro Station (relation/{rel.osm_id})"
                logical_station_features.append(
                    {
                        "type": "Feature",
                        "id": rel.pk,
                        "geometry": {
                            "type": "Point",
                            "coordinates": [round(rep_lon, 7), round(rep_lat, 7)],
                        },
                        "properties": {
                            "osm_type": rel.osm_type,
                            "osm_id": rel.osm_id,
                            "name": station_name,
                            "category": rel.category,
                            "feature_class": rel.feature_class,
                            "access_level": rel.access_level,
                            "is_logical_station": True,
                            "members_count": len(rel_members),
                            "entrance_count": len(candidates),
                            "entrances": [
                                {
                                    "osm_type": c.osm_type,
                                    "osm_id": c.osm_id,
                                    "name": c.name or f"Entrance ({c.candidate_type})",
                                    "candidate_type": c.candidate_type,
                                    "role": c.role,
                                    "coordinates": list(c.coordinate),
                                }
                                for c in candidates
                            ],
                            "excluded_members": [
                                {
                                    "osm_type": e.osm_type,
                                    "osm_id": e.osm_id,
                                    "role": e.role,
                                    "reason": e.reason,
                                }
                                for e in excluded
                            ],
                            "tags": {k: v for k, v in (rel.tags or {}).items() if k not in ("geometry", "members")},
                        },
                    }
                )

    raw_features = list(qs[:limit])

    geojson_features = list(logical_station_features)
    for f in raw_features:
        # Exclude member features of logical stations to avoid double-counting
        if f.pk in subsumed_member_pks or (f.osm_type, f.osm_id) in subsumed_member_elements:
            continue
        if allowed_access is not None and f.access_level not in allowed_access:
            continue

        geojson_features.append(
            {
                "type": "Feature",
                "id": f.pk,
                "geometry": json.loads(f.geometry.geojson),
                "properties": {
                    "osm_type": f.osm_type,
                    "osm_id": f.osm_id,
                    "name": f.name or f"{f.osm_type}/{f.osm_id}",
                    "category": f.category,
                    "feature_class": f.feature_class,
                    "access_level": f.access_level,
                    "is_logical_station": False,
                    "tags": {k: v for k, v in (f.tags or {}).items() if k not in ("geometry", "members")},
                },
            }
        )

    # Calculate category counts across visible destination features
    visible_cat_counts: dict[str, int] = {}
    for feat in geojson_features:
        cat = feat["properties"].get("category", "unclassified")
        visible_cat_counts[cat] = visible_cat_counts.get(cat, 0) + 1

    # Routing targets count: for non-transit, 1 per feature; for stations, len(entrances); for standalone transit, 1
    routing_targets_count = 0
    for feat in geojson_features:
        if feat["properties"].get("is_logical_station"):
            routing_targets_count += feat["properties"].get("entrance_count", 1)
        else:
            routing_targets_count += 1

    return JsonResponse(
        {
            "type": "FeatureCollection",
            "features": geojson_features,
            "metadata": {
                "count": len(geojson_features),
                "logical_destinations_count": len(geojson_features),
                "destinations_count": len(geojson_features),
                "routing_targets_count": routing_targets_count,
                "raw_osm_count": len(raw_features) + len(logical_station_features),
                "category_counts": visible_cat_counts,
                "reconciliation_note": (
                    "Logical destinations represent discrete facilities (stop_area relations unified into single stations). "
                    "Routing targets evaluate each physical station entrance separately for pedestrian reachability."
                ),
                "capped": len(geojson_features) >= limit,
                "attribution": "© OpenStreetMap contributors (ODbL)",
            },
        }
    )


@require_GET
def transit_entrances_geojson(request: HttpRequest, slug: str) -> JsonResponse:
    """GET /api/v1/study-areas/<slug>/transit-entrances/ — GeoJSON of pedestrian station entrances."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea with slug '{slug}' not found.", status=404, code="not_found")

    stop_area_relations = [
        f for f in OSMFeature.objects.filter(osm_type=OSMFeature.OSMType.RELATION, category=OSMFeature.Category.TRANSIT)
        if (f.tags or {}).get("public_transport") in ("stop_area", "stop_area_group")
        or (f.tags or {}).get("type") in ("public_transport", "stop_area")
    ]
    members = list(
        OSMRelationMember.objects.filter(relation__in=stop_area_relations)
        .select_related("member_feature", "relation")
        .order_by("sequence")
    )

    members_by_rel: dict[int, list[OSMRelationMember]] = {}
    for m in members:
        members_by_rel.setdefault(m.relation_id, []).append(m)

    features = []
    for rel in stop_area_relations:
        rel_members = members_by_rel.get(rel.pk, [])
        candidates, _ = extract_station_access_candidates(rel_members)
        for c in candidates:
            pt = Point(c.coordinate[0], c.coordinate[1], srid=4326)
            if sa.boundary and not sa.boundary.buffer(0.005).contains(pt):
                continue
            features.append(
                {
                    "type": "Feature",
                    "id": c.member_id,
                    "geometry": {
                        "type": "Point",
                        "coordinates": [c.coordinate[0], c.coordinate[1]],
                    },
                    "properties": {
                        "station_id": rel.pk,
                        "station_name": rel.name or f"Station {rel.osm_id}",
                        "name": c.name or f"{rel.name or 'Station'} ({c.candidate_type})",
                        "osm_type": c.osm_type,
                        "osm_id": c.osm_id,
                        "candidate_type": c.candidate_type,
                        "role": c.role,
                        "category": "transit_entrance",
                    },
                }
            )

    return JsonResponse(
        {
            "type": "FeatureCollection",
            "features": features,
            "metadata": {
                "count": len(features),
                "attribution": "© OpenStreetMap contributors (ODbL)",
            },
        }
    )


@require_GET
def feature_detail_view(request: HttpRequest, slug: str, feature_id: int) -> JsonResponse:
    """GET /api/v1/study-areas/<slug>/features/<id>/ — Detailed inspection of an OSM feature."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea with slug '{slug}' not found.", status=404, code="not_found")

    feat = OSMFeature.objects.filter(pk=feature_id).select_related("source_batch").first()
    if not feat:
        return _error_response(f"OSMFeature with ID {feature_id} not found.", status=404, code="not_found")

    raw_tags = feat.tags or {}
    source_access_tag = raw_tags.get("access")

    geom_geojson = json.loads(feat.geometry.geojson) if feat.geometry else None
    geom_type = feat.geometry.geom_type if feat.geometry else ("Relation" if feat.osm_type == "relation" else "None")

    data: dict[str, Any] = {
        "id": feat.pk,
        "name": feat.name or f"Unnamed {feat.category} ({feat.osm_type}/{feat.osm_id})",
        "category": feat.category,
        "feature_class": feat.feature_class,
        "osm_type": feat.osm_type,
        "osm_id": feat.osm_id,
        "geometry_type": geom_type,
        "geometry": geom_geojson,
        "access_level": feat.access_level,
        "source_access_tag": source_access_tag,
        "tags": {k: v for k, v in raw_tags.items() if k not in ("geometry", "members")},
        "source_batch": (
            {
                "id": feat.source_batch.pk,
                "retrieved_at": feat.source_batch.retrieved_at.isoformat() if feat.source_batch.retrieved_at else None,
                "status": feat.source_batch.status,
            }
            if feat.source_batch
            else None
        ),
        "is_logical_station": False,
    }

    if feat.osm_type == OSMFeature.OSMType.RELATION and (
        raw_tags.get("public_transport") in ("stop_area", "stop_area_group")
        or raw_tags.get("type") in ("public_transport", "stop_area")
    ):
        members = list(OSMRelationMember.objects.filter(relation=feat).select_related("member_feature").order_by("sequence"))
        candidates, excluded = extract_station_access_candidates(members)
        data["is_logical_station"] = True
        data["relation_id"] = feat.osm_id
        data["members_count"] = len(members)
        data["entrances"] = [
            {
                "osm_id": c.osm_id,
                "osm_type": c.osm_type,
                "name": c.name or f"Gate/Entrance ({c.osm_type}/{c.osm_id})",
                "candidate_type": c.candidate_type,
                "role": c.role,
                "coordinates": list(c.coordinate),
            }
            for c in candidates
        ]
        data["excluded_members"] = [
            {
                "osm_id": e.osm_id,
                "osm_type": e.osm_type,
                "role": e.role,
                "reason": e.reason,
            }
            for e in excluded
        ]
        if candidates and not geom_geojson:
            avg_lon = sum(c.coordinate[0] for c in candidates) / len(candidates)
            avg_lat = sum(c.coordinate[1] for c in candidates) / len(candidates)
            data["geometry"] = {"type": "Point", "coordinates": [round(avg_lon, 7), round(avg_lat, 7)]}
            data["geometry_type"] = "Station Centroid (Derived from Entrances)"

    return JsonResponse(data)


@require_GET
def grid_cell_detail_view(request: HttpRequest, slug: str, cell_id: int) -> JsonResponse:
    """GET /api/v1/study-areas/<slug>/grid/<id>/ — Detailed inspection of a population cell."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea with slug '{slug}' not found.", status=404, code="not_found")

    cell = GridCell.objects.filter(pk=cell_id, study_area=sa).select_related("population_source").first()
    if not cell:
        return _error_response(f"GridCell with ID {cell_id} not found in study area '{slug}'.", status=404, code="not_found")

    ds = cell.population_source
    run_id = request.GET.get("run_id")
    result_data = None
    if run_id:
        cr = CellAccessibilityResult.objects.filter(run_id=run_id, grid_cell=cell).first()
        if cr:
            result_data = {
                "run_id": cr.run_id,
                "scores": cr.scores,
                "category_results": cr.category_results,
            }

    data = {
        "id": cell.pk,
        "grid_key": cell.grid_key,
        "population_count": round(cell.population_count, 2),
        "raw_population": round(cell.raw_population, 2) if cell.raw_population is not None else None,
        "area_fraction": round(cell.area_fraction, 4) if cell.area_fraction is not None else None,
        "cell_area_m2": round(cell.cell_area_m2, 1) if cell.cell_area_m2 is not None else None,
        "col": cell.col,
        "row": cell.row,
        "is_zero_population": (cell.population_count == 0.0),
        "is_nodata": False,
        "nodata_explanation": "NoData pixels from raw raster were discarded during ingestion. This cell represents valid land area with 0 or positive population.",
        "dataset": (
            {
                "id": ds.pk,
                "name": ds.name,
                "product": ds.product,
                "publisher": ds.publisher,
                "reference_epoch": ds.reference_epoch,
                "epoch_kind": ds.epoch_kind,
                "citation": ds.citation,
                "license": ds.license_name,
                "disclosure": (
                    "Population figures are modelled estimates derived from GHS-POP R2023A "
                    "calibrated to UN 2025 projections. Values for pixels partially intersecting "
                    "the study boundary are allocated by area weighting under a uniform-within-cell assumption."
                ),
            }
            if ds
            else None
        ),
        "accessibility_result": result_data,
    }
    return JsonResponse(data)


@require_POST
def pedestrian_isochrone_view(request: HttpRequest, slug: str) -> JsonResponse:
    """POST /api/v1/study-areas/<slug>/isochrone/ — Pedestrian isochrone contours via Valhalla."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea with slug '{slug}' not found.", status=404, code="not_found")

    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except Exception:
        return _error_response("Invalid JSON payload.", status=400, code="bad_json")

    origin = body.get("origin")
    if not origin or not isinstance(origin, (list, tuple)) or len(origin) != 2:
        return _error_response("Origin coordinates [lon, lat] are required.", status=400, code="invalid_origin")

    try:
        origin_lon = float(origin[0])
        origin_lat = float(origin[1])
    except (ValueError, TypeError):
        return _error_response("Origin coordinates must be numeric [lon, lat].", status=400, code="invalid_origin")

    if not (-180.0 <= origin_lon <= 180.0 and -90.0 <= origin_lat <= 90.0):
        return _error_response("Origin coordinates out of WGS-84 range.", status=400, code="invalid_coordinate_range")

    # Boundary check with tolerance
    origin_pt = Point(origin_lon, origin_lat, srid=4326)
    if sa.boundary:
        allowed_area = sa.boundary.buffer(0.005)
        if not allowed_area.contains(origin_pt):
            return _error_response(
                f"Origin coordinates ({origin_lon:.5f}, {origin_lat:.5f}) are outside the study area boundary.",
                status=400,
                code="out_of_bounds",
            )

    # Contours validation: must be subset of [5, 10, 15]
    raw_contours = body.get("contours_minutes", [5, 10, 15])
    if isinstance(raw_contours, (int, float)):
        raw_contours = [int(raw_contours)]
    elif not isinstance(raw_contours, list):
        return _error_response("contours_minutes must be an integer or list of integers.", status=400, code="invalid_contours")

    allowed_thresholds = {5, 10, 15}
    try:
        contours = [int(c) for c in raw_contours]
    except (ValueError, TypeError):
        return _error_response("All contour values must be integers.", status=400, code="invalid_contours")

    if not contours or not all(c in allowed_thresholds for c in contours):
        return _error_response(
            "Invalid contours_minutes. Only 5, 10, or 15 minutes are supported.",
            status=400,
            code="invalid_contours",
        )

    # Sort descending so outer polygons render before inner in SVG/Leaflet
    contours = sorted(list(set(contours)), reverse=True)

    try:
        iso_result = pedestrian_isochrone(
            origin=(origin_lon, origin_lat),
            contours_minutes=contours,
            timeout=15.0,
        )
    except (ValhallaConnectionError, ValhallaTimeoutError, ValhallaMissingConfigError) as exc:
        return _error_response(
            f"Pedestrian routing service is temporarily unavailable: {exc}",
            status=503,
            code="service_unavailable",
        )
    except ValhallaInvalidCoordinateError as exc:
        return _error_response(str(exc), status=400, code="invalid_coordinates")
    except (ValhallaHTTPError, ValhallaResponseError) as exc:
        return _error_response(f"Routing computation error: {exc}", status=502, code="routing_error")
    except Exception as exc:
        return _error_response(f"Isochrone generation failed: {exc}", status=500, code="internal_error")

    resp_data = dict(iso_result.geojson)
    resp_data["metadata"] = {
        "origin": [origin_lon, origin_lat],
        "contours_minutes": contours,
        "study_area_slug": slug,
        "costing": "pedestrian",
        "timestamp": timezone.now().isoformat(),
        "disclaimer": (
            "Isochrones are network walking travel-time approximations based on OpenStreetMap "
            "pedestrian ways and do not guarantee sidewalk quality, legal access, safety or "
            "real-world walking conditions."
        ),
    }

    return JsonResponse(resp_data)


# ---------------------------------------------------------------------------
# 3. Population Grid GeoJSON
# ---------------------------------------------------------------------------


@require_GET
def study_area_grid_geojson(request: HttpRequest, slug: str) -> JsonResponse:
    """GET /api/v1/study-areas/<slug>/grid/ — GeoJSON of population grid cells."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea with slug '{slug}' not found.", status=404, code="not_found")

    qs = GridCell.objects.filter(study_area=sa)

    bbox_poly = _parse_bbox(request.GET.get("bbox"))
    if bbox_poly:
        qs = qs.filter(geometry__intersects=bbox_poly)

    try:
        limit = min(int(request.GET.get("limit", DEFAULT_GEOJSON_LIMIT)), MAX_GEOJSON_LIMIT)
    except (ValueError, TypeError):
        limit = DEFAULT_GEOJSON_LIMIT

    cells = list(qs[:limit])

    geojson_features = []
    for c in cells:
        geojson_features.append(
            {
                "type": "Feature",
                "id": c.pk,
                "geometry": json.loads(c.geometry.geojson),
                "properties": {
                    "grid_key": c.grid_key,
                    "population_count": round(c.population_count, 1),
                    "raw_population": round(c.raw_population, 1),
                    "area_fraction": round(c.area_fraction, 3),
                    "col": c.col,
                    "row": c.row,
                },
            }
        )

    return JsonResponse(
        {
            "type": "FeatureCollection",
            "features": geojson_features,
            "metadata": {
                "count": len(geojson_features),
                "capped": len(geojson_features) >= limit,
                "disclosure": "GHS-POP R2023A 2025 modelled projection (JRC, CC BY 4.0).",
            },
        }
    )


# ---------------------------------------------------------------------------
# 4. Analysis Runs CRUD & Trigger
# ---------------------------------------------------------------------------


@require_http_methods(["GET", "POST"])
@csrf_exempt
def analysis_runs_collection(request: HttpRequest) -> JsonResponse:
    """GET (list) or POST (create & execute) analysis runs."""
    if request.method == "GET":
        study_slug = request.GET.get("study_area")
        qs = AnalysisRun.objects.all().order_by("-started_at")
        if request.user.is_authenticated:
            qs = qs.filter(Q(owner__isnull=True) | Q(owner=request.user))
        else:
            qs = qs.filter(owner__isnull=True)

        if study_slug:
            qs = qs.filter(study_area__slug=study_slug)

        runs = list(qs[:50])
        data = [
            {
                "id": r.pk,
                "study_area_slug": r.study_area.slug,
                "study_area_name": r.study_area.name,
                "status": r.status,
                "started_at": r.started_at.isoformat(),
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                "duration_seconds": r.duration_seconds,
                "eligible_population": r.summary_metrics.get("eligible_population"),
                "mean_score_15": r.summary_metrics.get("composite_scores", {}).get("mean_score_15"),
                "gini_15": r.summary_metrics.get("composite_scores", {}).get("gini_coefficient_15"),
            }
            for r in runs
        ]
        return JsonResponse({"runs": data, "count": len(data)})

    # POST: Trigger analysis run
    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except Exception:
        return _error_response("Invalid JSON payload.")

    study_slug = body.get("study_area_slug") or body.get("study_area")
    study_id = body.get("study_area_id") or body.get("study_id")
    if study_id:
        study_area = StudyArea.objects.filter(pk=study_id).first()
        if not study_area:
            return _error_response(f"StudyArea with ID {study_id} not found.", status=404)
    elif study_slug:
        study_area = StudyArea.objects.filter(slug=study_slug).first()
        if not study_area:
            return _error_response(f"StudyArea '{study_slug}' not found.", status=404)
    else:
        session_slug = request.session.get("active_study_area_slug")
        study_area = None
        if session_slug:
            study_area = StudyArea.objects.filter(slug=session_slug).first()
        if not study_area:
            study_area = StudyArea.objects.filter(slug="noida-sector-62").first()
        if not study_area:
            study_area = StudyArea.objects.first()
        if not study_area:
            return _error_response("No StudyArea available for analysis.", status=400)

    dataset_id = body.get("dataset_id")
    pop_dataset = None
    if dataset_id:
        pop_dataset = PopulationDataset.objects.filter(pk=dataset_id).first()
        if not pop_dataset:
            return _error_response(f"PopulationDataset ID {dataset_id} not found.", status=404)

    categories = body.get("categories")
    thresholds = body.get("thresholds_minutes")
    weights = body.get("category_weights")

    try:
        engine = AccessibilityAnalysisEngine(
            study_area=study_area,
            population_dataset=pop_dataset,
            categories=categories,
            thresholds_minutes=thresholds,
            category_weights=weights,
            owner=request.user if request.user.is_authenticated else None,
        )
        run = engine.run(dry_run=False)
        return JsonResponse(
            {
                "id": run.pk,
                "status": run.status,
                "duration_seconds": run.duration_seconds,
                "summary_metrics": run.summary_metrics,
                "source_manifest": run.source_manifest,
            },
            status=201,
        )
    except Exception as exc:
        return _error_response(f"Analysis run execution failed: {exc}", status=400)


@require_GET
def analysis_run_detail(request: HttpRequest, run_id: int) -> JsonResponse:
    """GET /api/v1/analysis-runs/<id>/ — status, summary, and provenance manifest."""
    run = AnalysisRun.objects.filter(pk=run_id).select_related("study_area", "population_dataset", "profile").first()
    if not run or not _can_access_run(request.user, run):
        return _error_response(f"AnalysisRun with ID {run_id} not found.", status=404, code="not_found")

    return JsonResponse(
        {
            "id": run.pk,
            "status": run.status,
            "started_at": run.started_at.isoformat(),
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "duration_seconds": run.duration_seconds,
            "method_version": run.method_version,
            "config_fingerprint": run.config_fingerprint,
            "requested_config": run.requested_config,
            "source_manifest": run.source_manifest,
            "summary_metrics": run.summary_metrics,
            "error_message": run.error_message,
        }
    )


@require_GET
def analysis_run_cells_geojson(request: HttpRequest, run_id: int) -> JsonResponse:
    """GET /api/v1/analysis-runs/<id>/cells/ — per-cell scores and times GeoJSON."""
    run = AnalysisRun.objects.filter(pk=run_id).first()
    if not run or not _can_access_run(request.user, run):
        return _error_response(f"AnalysisRun with ID {run_id} not found.", status=404, code="not_found")

    qs = CellAccessibilityResult.objects.filter(run=run).select_related("grid_cell")

    bbox_poly = _parse_bbox(request.GET.get("bbox"))
    if bbox_poly:
        qs = qs.filter(grid_cell__geometry__intersects=bbox_poly)

    metric = request.GET.get("metric", "score_15")

    try:
        limit = min(int(request.GET.get("limit", DEFAULT_GEOJSON_LIMIT)), MAX_GEOJSON_LIMIT)
    except (ValueError, TypeError):
        limit = DEFAULT_GEOJSON_LIMIT

    cell_results = list(qs[:limit])

    features = []
    for cr in cell_results:
        cell = cr.grid_cell
        score_val = cr.scores.get(metric) if cr.scores else None
        cat_time_val = (
            cr.category_results.get(metric, {}).get("min_duration_minutes")
            if cr.category_results
            else None
        )

        features.append(
            {
                "type": "Feature",
                "id": cr.pk,
                "geometry": json.loads(cell.geometry.geojson),
                "properties": {
                    "grid_key": cell.grid_key,
                    "population_count": round(cell.population_count, 1),
                    "score_5": cr.scores.get("score_5"),
                    "score_10": cr.scores.get("score_10"),
                    "score_15": cr.scores.get("score_15"),
                    "selected_metric": metric,
                    "selected_metric_value": score_val if score_val is not None else cat_time_val,
                    "category_results": cr.category_results,
                },
            }
        )

    return JsonResponse(
        {
            "type": "FeatureCollection",
            "features": features,
            "metadata": {
                "run_id": run.pk,
                "metric": metric,
                "count": len(features),
                "capped": len(features) >= limit,
            },
        }
    )


# ---------------------------------------------------------------------------
# 5. CSV and GeoJSON Exports
# ---------------------------------------------------------------------------


@require_GET
def analysis_run_export_csv(request: HttpRequest, run_id: int) -> HttpResponse:
    """GET /api/v1/analysis-runs/<id>/export.csv — downloadable CSV with provenance header."""
    run = AnalysisRun.objects.filter(pk=run_id).select_related("study_area").first()
    if not run or not _can_access_run(request.user, run):
        raise Http404(f"AnalysisRun {run_id} not found.")

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="geopulse_run_{run_id}_cells.csv"'

    writer = csv.writer(response)

    # Header comments for provenance
    writer.writerow(["# GeoPulse Accessibility Export"])
    writer.writerow([f"# Run ID: {run.pk}"])
    writer.writerow([f"# Study Area: {run.study_area.name} ({run.study_area.slug})"])
    writer.writerow([f"# Method Version: {run.method_version}"])
    writer.writerow([f"# Completed At: {run.completed_at}"])
    writer.writerow(["# Population Source: GHS-POP R2023A (JRC, CC BY 4.0)"])
    writer.writerow([])

    # Table columns
    columns = [
        "grid_key",
        "col",
        "row",
        "population_count",
        "score_5",
        "score_10",
        "score_15",
        "parks_min_time_minutes",
        "education_min_time_minutes",
        "healthcare_min_time_minutes",
        "transit_min_time_minutes",
        "civic_min_time_minutes",
    ]
    writer.writerow(columns)

    results = (
        CellAccessibilityResult.objects.filter(run=run)
        .select_related("grid_cell")
        .order_by("grid_cell__row", "grid_cell__col")
    )
    for cr in results.iterator(chunk_size=1000):
        c = cr.grid_cell
        scores = cr.scores or {}
        cr_cats = cr.category_results or {}

        writer.writerow(
            [
                c.grid_key,
                c.col,
                c.row,
                round(c.population_count, 2),
                scores.get("score_5"),
                scores.get("score_10"),
                scores.get("score_15"),
                cr_cats.get("parks", {}).get("min_duration_minutes"),
                cr_cats.get("education", {}).get("min_duration_minutes"),
                cr_cats.get("healthcare", {}).get("min_duration_minutes"),
                cr_cats.get("transit", {}).get("min_duration_minutes"),
                cr_cats.get("civic", {}).get("min_duration_minutes"),
            ]
        )

    return response


@require_GET
def analysis_run_export_geojson(request: HttpRequest, run_id: int) -> HttpResponse:
    """GET /api/v1/analysis-runs/<id>/export.geojson — downloadable GeoJSON file."""
    run = AnalysisRun.objects.filter(pk=run_id).select_related("study_area").first()
    if not run or not _can_access_run(request.user, run):
        raise Http404(f"AnalysisRun {run_id} not found.")

    results = CellAccessibilityResult.objects.filter(run=run).select_related("grid_cell")

    features = []
    for cr in results.iterator(chunk_size=1000):
        cell = cr.grid_cell
        features.append(
            {
                "type": "Feature",
                "id": cr.pk,
                "geometry": json.loads(cell.geometry.geojson),
                "properties": {
                    "grid_key": cell.grid_key,
                    "population_count": round(cell.population_count, 1),
                    "scores": cr.scores,
                    "category_results": cr.category_results,
                },
            }
        )

    payload = {
        "type": "FeatureCollection",
        "manifest": run.source_manifest,
        "summary": run.summary_metrics,
        "features": features,
    }

    response = HttpResponse(json.dumps(payload, indent=2), content_type="application/geo+json")
    response["Content-Disposition"] = f'attachment; filename="geopulse_run_{run_id}.geojson"'
    return response


# ---------------------------------------------------------------------------
# 6. Compare Runs
# ---------------------------------------------------------------------------


@require_GET
def compare_runs(request: HttpRequest) -> JsonResponse:
    """GET /api/v1/compare/?run_a=<id>&run_b=<id> — compare two completed runs."""
    id_a = request.GET.get("run_a")
    id_b = request.GET.get("run_b")
    if not id_a or not id_b:
        return _error_response("Both 'run_a' and 'run_b' parameters are required.")

    if str(id_a).strip() == str(id_b).strip():
        return _error_response(
            "Self-comparison is invalid. Run A and Run B must be distinct analysis runs.",
            status=400,
            code="invalid_comparison",
        )

    try:
        run_a = AnalysisRun.objects.select_related("study_area", "population_dataset", "profile").get(pk=id_a)
        run_b = AnalysisRun.objects.select_related("study_area", "population_dataset", "profile").get(pk=id_b)
        if not _can_access_run(request.user, run_a) or not _can_access_run(request.user, run_b):
            return _error_response("One or both analysis runs not found.", status=404)
    except AnalysisRun.DoesNotExist:
        return _error_response("One or both analysis runs not found.", status=404)

    if run_a.status != AnalysisRun.Status.SUCCEEDED or run_b.status != AnalysisRun.Status.SUCCEEDED:
        return _error_response("Both runs must have status 'succeeded' to compare.", status=400)

    # Check compatibility
    warnings: list[str] = []
    if run_a.study_area_id != run_b.study_area_id:
        warnings.append("Different study areas: comparisons reflect geographic differences rather than policy changes.")
    if run_a.population_dataset_id != run_b.population_dataset_id:
        warnings.append("Different population datasets: comparison may reflect changed census/projection methodologies.")
    if run_a.method_version != run_b.method_version:
        warnings.append("Different method versions: algorithm scoring parameters have changed.")

    thresh_a = (run_a.requested_config or {}).get("thresholds_minutes", [5, 10, 15])
    thresh_b = (run_b.requested_config or {}).get("thresholds_minutes", [5, 10, 15])
    if thresh_a != thresh_b:
        warnings.append(f"Different walking threshold intervals: {thresh_a} vs {thresh_b}.")

    is_scenario = (
        run_a.study_area_id == run_b.study_area_id
        and run_a.population_dataset_id == run_b.population_dataset_id
        and run_a.method_version == run_b.method_version
        and (
            run_a.profile_id != run_b.profile_id
            or (run_a.requested_config or {}).get("category_weights") != (run_b.requested_config or {}).get("category_weights")
        )
    )

    diff_summary: dict[str, Any] = {}
    metrics_a = run_a.summary_metrics or {}
    metrics_b = run_b.summary_metrics or {}

    # Composite mean differences
    comp_a = metrics_a.get("composite_scores", {})
    comp_b = metrics_b.get("composite_scores", {})
    composite_diffs = {}
    for k in ("mean_score_5", "mean_score_10", "mean_score_15"):
        va = comp_a.get(k)
        vb = comp_b.get(k)
        if va is not None and vb is not None:
            composite_diffs[k] = {
                "run_a": va,
                "run_b": vb,
                "diff": round(vb - va, 2),
            }

    # Category coverage differences
    cat_diffs: dict[str, Any] = {}
    cats_a = metrics_a.get("categories", {})
    cats_b = metrics_b.get("categories", {})
    all_cats = set(cats_a.keys()) | set(cats_b.keys())

    for cat in sorted(all_cats):
        cov_a = cats_a.get(cat, {}).get("cumulative_coverage", {})
        cov_b = cats_b.get(cat, {}).get("cumulative_coverage", {})
        cat_diffs[cat] = {}
        for t in ("5", "10", "15"):
            pct_a = cov_a.get(t, {}).get("coverage_pct")
            pct_b = cov_b.get(t, {}).get("coverage_pct")
            if pct_a is not None and pct_b is not None:
                cat_diffs[cat][f"cov_{t}m"] = {
                    "run_a_pct": pct_a,
                    "run_b_pct": pct_b,
                    "diff_pct_points": round(pct_b - pct_a, 2),
                }

    return JsonResponse(
        {
            "comparison": {
                "run_a": {
                    "id": run_a.pk,
                    "study_area": run_a.study_area.name,
                    "completed_at": run_a.completed_at.isoformat() if run_a.completed_at else None,
                    "summary_metrics": run_a.summary_metrics,
                },
                "run_b": {
                    "id": run_b.pk,
                    "study_area": run_b.study_area.name,
                    "completed_at": run_b.completed_at.isoformat() if run_b.completed_at else None,
                    "summary_metrics": run_b.summary_metrics,
                },
                "composite_diffs": composite_diffs,
                "category_diffs": cat_diffs,
                "is_scenario_comparison": is_scenario,
                "comparability_warnings": warnings,
            }
        }
    )


# ---------------------------------------------------------------------------
# 7. Analysis Profiles CRUD
# ---------------------------------------------------------------------------


@require_http_methods(["GET", "POST"])
@csrf_exempt
def profiles_collection(request: HttpRequest) -> JsonResponse:
    """GET (list) or POST (create) analysis profiles."""
    if request.method == "GET":
        qs = AnalysisProfile.objects.all().order_by("-is_default", "name")
        if request.user.is_authenticated:
            qs = qs.filter(Q(owner__isnull=True) | Q(owner=request.user))
        else:
            qs = qs.filter(owner__isnull=True)
        profiles = list(qs)
        data = [
            {
                "id": p.pk,
                "name": p.name,
                "description": p.description,
                "category_weights": p.category_weights,
                "thresholds_minutes": p.get_effective_thresholds(),
                "method_version": p.method_version,
                "is_default": p.is_default,
            }
            for p in profiles
        ]
        return JsonResponse({"profiles": data, "count": len(data)})

    # POST: Create profile
    try:
        body = json.loads(request.body.decode("utf-8")) if request.body else {}
    except Exception:
        return _error_response("Invalid JSON.")

    name = body.get("name", "").strip()
    if not name:
        return _error_response("Profile 'name' is required.")

    weights = body.get("category_weights", {})
    thresholds = body.get("thresholds_minutes", [5, 10, 15])
    description = body.get("description", "")

    profile = AnalysisProfile.objects.create(
        name=name,
        description=description,
        category_weights=weights,
        thresholds_minutes=thresholds,
        owner=request.user if request.user.is_authenticated else None,
    )
    return JsonResponse(
        {
            "id": profile.pk,
            "name": profile.name,
            "description": profile.description,
            "category_weights": profile.category_weights,
            "thresholds_minutes": profile.thresholds_minutes,
        },
        status=201,
    )


# ---------------------------------------------------------------------------
# 8. Infrastructure Gap Analysis (Phase 2C)
# ---------------------------------------------------------------------------


def _parse_categories(raw: str | None) -> list[str] | None:
    """Parse a comma-separated category string, or return None for 'all'."""
    if not raw:
        return None
    return [c.strip() for c in raw.split(",") if c.strip()]


@require_GET
def analysis_run_gaps(request: HttpRequest, run_id: int) -> JsonResponse:
    """GET /api/v1/analysis-runs/<id>/gaps/

    Query params:
        threshold=5|10|15  (default 15)
        categories=parks,transit,...  (default: all in run)

    Returns coverage summary, marginal bands, and study-area summary.
    """
    try:
        run = AnalysisRun.objects.select_related("study_area").get(pk=run_id)
        if not _can_access_run(request.user, run):
            return _error_response(f"AnalysisRun {run_id} not found", 404, "not_found")
    except AnalysisRun.DoesNotExist:
        return _error_response(f"AnalysisRun {run_id} not found", 404, "not_found")

    if run.status != AnalysisRun.Status.SUCCEEDED:
        return _error_response(
            f"AnalysisRun {run_id} has status '{run.status}'; only SUCCEEDED runs can be analysed",
            409,
            "run_not_succeeded",
        )

    threshold_raw = request.GET.get("threshold")
    cats_raw = _parse_categories(request.GET.get("categories"))

    threshold, categories, err = validate_gap_request(run, threshold_raw, cats_raw)
    if err:
        return _error_response(err)

    try:
        coverage = compute_coverage_summary(run_id, threshold, categories)
        bands = compute_marginal_bands(run_id, categories)
        area_summary = compute_study_area_summary(run_id, threshold, categories)
    except Exception as exc:
        logger.exception("Gap analysis failed for run %s", run_id)
        return _error_response(str(exc), 500, "computation_error")

    return JsonResponse(
        {
            "run_id": run_id,
            "study_area": run.study_area.slug,
            "threshold_minutes": threshold,
            "categories": categories,
            "coverage_summary": coverage,
            "marginal_bands": bands,
            "area_summary": area_summary,
            "attribution": {
                "routing": "© OpenStreetMap contributors, ODbL",
                "population": (
                    "GHS-POP R2023A (JRC, European Commission) calibrated to "
                    "UN 2025 projections. Area-weighted uniform-within-cell allocation."
                ),
            },
        }
    )


@require_GET
def analysis_run_gaps_cells(request: HttpRequest, run_id: int) -> JsonResponse:
    """GET /api/v1/analysis-runs/<id>/gaps/cells/

    Query params:
        threshold=5|10|15  (default 15)
        categories=parks,transit,...
        page=1  (default 1)
        page_size=50  (default 50, max 200)

    Returns paginated GeoJSON FeatureCollection of gap cells with deprivation flags.
    """
    try:
        run = AnalysisRun.objects.select_related("study_area").get(pk=run_id)
        if not _can_access_run(request.user, run):
            return _error_response(f"AnalysisRun {run_id} not found", 404, "not_found")
    except AnalysisRun.DoesNotExist:
        return _error_response(f"AnalysisRun {run_id} not found", 404, "not_found")

    if run.status != AnalysisRun.Status.SUCCEEDED:
        return _error_response(
            f"AnalysisRun {run_id} has status '{run.status}'; only SUCCEEDED runs can be analysed",
            409,
            "run_not_succeeded",
        )

    threshold_raw = request.GET.get("threshold")
    cats_raw = _parse_categories(request.GET.get("categories"))

    threshold, categories, err = validate_gap_request(run, threshold_raw, cats_raw)
    if err:
        return _error_response(err)

    # Pagination
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(200, max(1, int(request.GET.get("page_size", 50))))
    except (TypeError, ValueError):
        page_size = 50

    try:
        rows = compute_cell_deprivation(run_id, threshold, categories)
    except Exception as exc:
        logger.exception("Gap cell deprivation failed for run %s", run_id)
        return _error_response(str(exc), 500, "computation_error")

    paginator = Paginator(rows, page_size)
    page_obj = paginator.get_page(page)

    features = []
    for row in page_obj.object_list:
        centroid = row["geometry_centroid"]
        geom = (
            {"type": "Point", "coordinates": centroid}
            if centroid
            else None
        )
        features.append(
            {
                "type": "Feature",
                "geometry": geom,
                "properties": {
                    "grid_cell_id": row["grid_cell_id"],
                    "grid_key": row["grid_key"],
                    "population_count": row["population_count"],
                    "gap_count": row["gap_count"],
                    "weighted_score": row["weighted_score"],
                    "category_statuses": row["category_statuses"],
                },
            }
        )

    return JsonResponse(
        {
            "type": "FeatureCollection",
            "features": features,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total_count": len(rows),
                "total_pages": paginator.num_pages,
                "has_next": page_obj.has_next(),
                "has_previous": page_obj.has_previous(),
            },
            "query": {
                "run_id": run_id,
                "threshold_minutes": threshold,
                "categories": categories,
            },
        }
    )


@require_GET
def analysis_run_gaps_export(request: HttpRequest, run_id: int) -> HttpResponse:
    """GET /api/v1/analysis-runs/<id>/gaps/export/

    Query params:
        format=csv|geojson  (default csv)
        threshold=5|10|15
        categories=parks,transit,...

    Returns full (unpaginated) export of gap cell data.
    """
    try:
        run = AnalysisRun.objects.select_related("study_area").get(pk=run_id)
        if not _can_access_run(request.user, run):
            return _error_response(f"AnalysisRun {run_id} not found", 404, "not_found")
    except AnalysisRun.DoesNotExist:
        return _error_response(f"AnalysisRun {run_id} not found", 404, "not_found")

    if run.status != AnalysisRun.Status.SUCCEEDED:
        return _error_response(
            f"AnalysisRun {run_id} has status '{run.status}'; only SUCCEEDED runs can be analysed",
            409,
            "run_not_succeeded",
        )

    export_format = request.GET.get("format", "csv").lower()
    if export_format not in {"csv", "geojson"}:
        return _error_response("format must be 'csv' or 'geojson'")

    threshold_raw = request.GET.get("threshold")
    cats_raw = _parse_categories(request.GET.get("categories"))

    threshold, categories, err = validate_gap_request(run, threshold_raw, cats_raw)
    if err:
        return _error_response(err)

    try:
        rows = compute_cell_deprivation(run_id, threshold, categories)
    except Exception as exc:
        logger.exception("Gap export failed for run %s", run_id)
        return _error_response(str(exc), 500, "computation_error")

    slug = run.study_area.slug
    filename_base = f"geopulse_gaps_{slug}_run{run_id}_t{threshold}"

    if export_format == "geojson":
        features = []
        for row in rows:
            centroid = row["geometry_centroid"]
            geom = {"type": "Point", "coordinates": centroid} if centroid else None
            props = {
                "grid_key": row["grid_key"],
                "population_count": row["population_count"],
                "gap_count": row["gap_count"],
                "weighted_score": row["weighted_score"],
            }
            for cat in categories:
                cs = row["category_statuses"].get(cat, {})
                props[f"{cat}_status"] = cs.get("status", "unknown")
                props[f"{cat}_min_minutes"] = cs.get("min_duration_minutes")
            features.append({"type": "Feature", "geometry": geom, "properties": props})

        collection = {
            "type": "FeatureCollection",
            "features": features,
            "metadata": {
                "run_id": run_id,
                "study_area": slug,
                "threshold_minutes": threshold,
                "categories": categories,
                "total_features": len(features),
                "attribution": "© OpenStreetMap contributors, ODbL | GHS-POP R2023A (JRC)",
            },
        }
        response = HttpResponse(
            json.dumps(collection, indent=2),
            content_type="application/geo+json",
        )
        response["Content-Disposition"] = f'attachment; filename="{filename_base}.geojson"'
        return response

    # CSV export
    import io
    output = io.StringIO()
    writer = csv.writer(output)

    header = ["grid_key", "population_count", "gap_count", "weighted_score"]
    for cat in categories:
        header += [f"{cat}_status", f"{cat}_min_minutes"]
    header += ["centroid_lon", "centroid_lat"]
    writer.writerow(header)

    for row in rows:
        centroid = row["geometry_centroid"] or [None, None]
        line = [
            row["grid_key"],
            row["population_count"],
            row["gap_count"],
            row["weighted_score"],
        ]
        for cat in categories:
            cs = row["category_statuses"].get(cat, {})
            line += [cs.get("status", "unknown"), cs.get("min_duration_minutes")]
        line += [centroid[0], centroid[1]]
        writer.writerow(line)

    csv_content = output.getvalue()
    response = HttpResponse(csv_content, content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename_base}.csv"'
    return response


# ---------------------------------------------------------------------------
# Phase 2D: Facility Placement Scenario API endpoints
# ---------------------------------------------------------------------------


@require_http_methods(["POST"])
def placement_scenarios_create(request: HttpRequest, run_id: int) -> JsonResponse:
    """POST /api/v1/analysis-runs/<run_id>/placement-scenarios/

    Creates and synchronously executes a facility placement scenario.

    Expected JSON body::

        {
            "category": "parks" | "healthcare" | "education" | "civic",
            "threshold_minutes": 5 | 10 | 15,
            "k_facilities": 1-5,
            "candidates": [[lon, lat], ...]   // 2-25 points
        }

    Returns the scenario summary on success (201).
    Returns 400 with structured errors on validation failure.
    Returns 503 if the study area is too large for synchronous execution.
    """
    from apps.accessibility.analysis.placement_service import (
        PlacementError,
        PlacementRoutingError,
        PlacementTooLargeError,
        PlacementValidationError,
        run_placement_scenario,
    )
    from apps.accessibility.models import FacilityPlacementScenario

    run = get_object_or_404(AnalysisRun, pk=run_id)
    if not _can_access_run(request.user, run):
        return _error_response(f"AnalysisRun with ID {run_id} not found.", status=404, code="not_found")

    # Parse JSON body
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return _error_response("Request body must be valid JSON.", status=400)

    category = body.get("category", "")
    threshold_raw = body.get("threshold_minutes")
    k_raw = body.get("k_facilities")
    candidates_raw = body.get("candidates", [])

    # Basic type validation before handing off to service
    errors: dict[str, str] = {}
    try:
        threshold = int(threshold_raw)
    except (TypeError, ValueError):
        errors["threshold_minutes"] = "Must be an integer: 5, 10, or 15."
        threshold = 15

    try:
        k = int(k_raw)
    except (TypeError, ValueError):
        errors["k_facilities"] = "Must be an integer between 1 and 5."
        k = 1

    if not isinstance(candidates_raw, list):
        errors["candidates"] = "Must be a JSON array of [lon, lat] pairs."
        candidates_raw = []

    if errors:
        return JsonResponse(
            {"error": {"code": "validation_error", "message": "Invalid inputs.", "fields": errors}},
            status=400,
        )

    try:
        scenario, result = run_placement_scenario(
            baseline_run=run,
            category=category,
            threshold_minutes=threshold,
            k_facilities=k,
            candidate_coords=candidates_raw,
            owner=request.user if request.user.is_authenticated else None,
        )
    except PlacementValidationError as exc:
        return JsonResponse(
            {"error": {"code": "validation_error", "message": str(exc), "fields": exc.errors}},
            status=400,
        )
    except PlacementTooLargeError as exc:
        return JsonResponse(
            {"error": {"code": "too_large", "message": str(exc)}},
            status=503,
        )
    except PlacementRoutingError as exc:
        return JsonResponse(
            {"error": {"code": "routing_error", "message": str(exc)}},
            status=502,
        )
    except PlacementError as exc:
        return JsonResponse(
            {"error": {"code": "placement_error", "message": str(exc)}},
            status=400,
        )

    # Build response
    selections_data = [
        {
            "selection_order": s.selection_order,
            "candidate_id": s.candidate_id,
            "lon": s.lon,
            "lat": s.lat,
            "marginal_population": s.marginal_population,
            "cumulative_population": s.cumulative_population,
        }
        for s in result.selections
    ]

    return JsonResponse(
        {
            "scenario_id": scenario.pk,
            "status": scenario.status,
            "summary": scenario.summary,
            "selections": selections_data,
            "routing_diagnostics": result.routing_diagnostics,
            "methodology_note": result.methodology_note,
        },
        status=201,
    )


@require_GET
def placement_scenario_detail(request: HttpRequest, scenario_id: int) -> JsonResponse:
    """GET /api/v1/placement-scenarios/<scenario_id>/

    Returns scenario status and summary.
    """
    from apps.accessibility.models import FacilityPlacementScenario

    scenario = get_object_or_404(FacilityPlacementScenario, pk=scenario_id)
    if not _can_access_scenario(request.user, scenario):
        return _error_response(f"Scenario with ID {scenario_id} not found.", status=404, code="not_found")

    selections = list(scenario.selections.select_related("candidate").order_by("selection_order"))
    selections_data = [
        {
            "selection_order": s.selection_order,
            "candidate_index": s.candidate.candidate_index,
            "lon": s.candidate.submitted_point.x,
            "lat": s.candidate.submitted_point.y,
            "marginal_population": s.marginal_population,
            "cumulative_population": s.cumulative_population,
        }
        for s in selections
    ]

    candidates = list(scenario.candidates.order_by("candidate_index"))
    candidates_data = [
        {
            "candidate_index": c.candidate_index,
            "lon": c.submitted_point.x,
            "lat": c.submitted_point.y,
            "status": c.status,
            "rejection_reason": c.rejection_reason or None,
        }
        for c in candidates
    ]

    return JsonResponse(
        {
            "scenario_id": scenario.pk,
            "baseline_run_id": scenario.baseline_run_id,
            "category": scenario.category,
            "threshold_minutes": scenario.threshold_minutes,
            "k_facilities": scenario.k_facilities,
            "status": scenario.status,
            "algorithm": scenario.algorithm_version,
            "created_at": scenario.created_at.isoformat(),
            "completed_at": scenario.completed_at.isoformat() if scenario.completed_at else None,
            "summary": scenario.summary,
            "selections": selections_data,
            "candidates": candidates_data,
            "methodology_note": (
                "Greedy maximum-coverage heuristic. Result depends on the user-supplied "
                "candidate pool and is not guaranteed to be a globally optimal solution. "
                "Selected sites are hypothetical pedestrian access points; they do not "
                "imply land availability, ownership, zoning, planning permission, "
                "environmental suitability, construction feasibility or cost."
            ),
        }
    )


@require_GET
def placement_scenario_cells(request: HttpRequest, scenario_id: int) -> JsonResponse:
    """GET /api/v1/placement-scenarios/<scenario_id>/cells/

    Paginated per-cell before/after results with optional GeoJSON output.
    Query params: page, page_size (max 500), format=geojson
    """
    from apps.accessibility.models import FacilityPlacementScenario

    scenario = get_object_or_404(FacilityPlacementScenario, pk=scenario_id)
    if not _can_access_scenario(request.user, scenario):
        return _error_response(f"Scenario with ID {scenario_id} not found.", status=404, code="not_found")

    if scenario.status != "succeeded":
        return _error_response(
            f"Scenario {scenario_id} has status '{scenario.status}'; "
            "cell results are only available for succeeded scenarios.",
            status=400,
        )

    # Load cell outcomes from first selection record
    first_sel = scenario.selections.order_by("selection_order").first()
    cell_outcomes = (first_sel.cell_outcomes if first_sel else []) or []

    # Filter params
    status_filter = request.GET.get("status")
    if status_filter:
        cell_outcomes = [c for c in cell_outcomes if c.get("scenario_status") == status_filter]

    # Pagination
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except (ValueError, TypeError):
        page = 1
    try:
        page_size = min(500, max(1, int(request.GET.get("page_size", 200))))
    except (ValueError, TypeError):
        page_size = 200

    paginator = Paginator(cell_outcomes, page_size)
    page_obj = paginator.get_page(page)
    page_items = list(page_obj)

    output_format = request.GET.get("format", "json")
    if output_format == "geojson":
        features = []
        for c in page_items:
            lon, lat = c.get("centroid_lon"), c.get("centroid_lat")
            if lon is None or lat is None:
                continue
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
                "properties": {
                    k: v for k, v in c.items()
                    if k not in ("centroid_lon", "centroid_lat")
                },
            })
        return JsonResponse({
            "type": "FeatureCollection",
            "features": features,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total_count": paginator.count,
                "total_pages": paginator.num_pages,
            },
        })

    return JsonResponse({
        "scenario_id": scenario_id,
        "results": page_items,
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_count": paginator.count,
            "total_pages": paginator.num_pages,
        },
    })


@require_GET
def placement_scenario_export(request: HttpRequest, scenario_id: int) -> HttpResponse:
    """GET /api/v1/placement-scenarios/<scenario_id>/export/?format=csv|geojson

    Exports selected sites and scenario cell outcomes.
    """
    from apps.accessibility.models import FacilityPlacementScenario

    scenario = get_object_or_404(FacilityPlacementScenario, pk=scenario_id)
    if not _can_access_scenario(request.user, scenario):
        raise Http404(f"Scenario {scenario_id} not found.")

    if scenario.status != "succeeded":
        return _error_response(
            f"Scenario {scenario_id} not yet succeeded.", status=400
        )

    output_format = request.GET.get("format", "csv")
    filename_base = f"placement_scenario_{scenario_id}"

    selections = list(scenario.selections.select_related("candidate").order_by("selection_order"))
    first_sel = scenario.selections.order_by("selection_order").first()
    cell_outcomes = (first_sel.cell_outcomes if first_sel else []) or []

    if output_format == "geojson":
        features = []
        # Selected sites
        for s in selections:
            features.append({
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [s.candidate.submitted_point.x, s.candidate.submitted_point.y],
                },
                "properties": {
                    "feature_type": "selected_site",
                    "selection_order": s.selection_order,
                    "candidate_index": s.candidate.candidate_index,
                    "marginal_population": s.marginal_population,
                    "cumulative_population": s.cumulative_population,
                    "category": scenario.category,
                    "threshold_minutes": scenario.threshold_minutes,
                    "hypothetical": True,
                    "note": (
                        "Hypothetical access point. Does not imply land availability, "
                        "ownership, zoning, planning permission or construction feasibility."
                    ),
                },
            })
        # Cell outcomes
        for c in cell_outcomes:
            lon, lat = c.get("centroid_lon"), c.get("centroid_lat")
            if lon is None or lat is None:
                continue
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
                "properties": {k: v for k, v in c.items() if k not in ("centroid_lon", "centroid_lat")},
            })

        collection = {
            "type": "FeatureCollection",
            "features": features,
            "properties": {
                "scenario_id": scenario_id,
                "category": scenario.category,
                "threshold_minutes": scenario.threshold_minutes,
                "k_facilities": scenario.k_facilities,
                "methodology": "greedy_maximum_coverage_v1",
                "attribution": (
                    "GeoPulse | © OpenStreetMap contributors | "
                    "GHS-POP R2023A (JRC, European Commission). "
                    "Selected sites are hypothetical and do not imply land suitability."
                ),
            },
        }
        resp = HttpResponse(
            json.dumps(collection, indent=2), content_type="application/geo+json"
        )
        resp["Content-Disposition"] = f'attachment; filename="{filename_base}.geojson"'
        return resp

    # CSV export
    import io
    output = io.StringIO()
    writer = csv.writer(output)

    # Header: selected sites section
    writer.writerow(["# SELECTED SITES (hypothetical access points)"])
    writer.writerow([
        "selection_order", "candidate_index", "lon", "lat",
        "marginal_population", "cumulative_population",
        "category", "threshold_minutes",
        "note",
    ])
    for s in selections:
        writer.writerow([
            s.selection_order,
            s.candidate.candidate_index,
            s.candidate.submitted_point.x,
            s.candidate.submitted_point.y,
            s.marginal_population,
            s.cumulative_population,
            scenario.category,
            scenario.threshold_minutes,
            "Hypothetical access point. No implication of land suitability.",
        ])

    writer.writerow([])
    writer.writerow(["# CELL-LEVEL OUTCOMES"])
    if cell_outcomes:
        col_keys = [
            "grid_key", "population", "centroid_lon", "centroid_lat",
            "baseline_status", "scenario_status", "best_scenario_minutes",
        ]
        writer.writerow(col_keys)
        for c in cell_outcomes:
            writer.writerow([c.get(k) for k in col_keys])

    csv_content = output.getvalue()
    resp = HttpResponse(csv_content, content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="{filename_base}.csv"'
    return resp
