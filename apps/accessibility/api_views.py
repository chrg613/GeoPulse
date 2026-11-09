"""Versioned REST API views (v1) for GeoPulse spatial analytics platform."""

from __future__ import annotations

import csv
import json
import math
from typing import Any

from django.contrib.gis.geos import Polygon
from django.core.paginator import Paginator
from django.db.models import Count, Prefetch
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accessibility.analysis.engine import AccessibilityAnalysisEngine
from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    GridCell,
    PopulationDataset,
)
from apps.geography.audit import OSMImportAuditor
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea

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
    """GET /api/v1/study-areas/<slug>/features/ — GeoJSON FeatureCollection with category/bbox filters."""
    sa = StudyArea.objects.filter(slug=slug).first()
    if not sa:
        return _error_response(f"StudyArea with slug '{slug}' not found.", status=404, code="not_found")

    qs = OSMFeature.objects.filter(geometry__isnull=False)

    # Category filter
    category = request.GET.get("category")
    if category:
        qs = qs.filter(category=category)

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

    features = list(qs[:limit])

    geojson_features = []
    for f in features:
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
                    "tags": {k: v for k, v in (f.tags or {}).items() if k not in ("geometry", "members")},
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
                "attribution": "© OpenStreetMap contributors (ODbL)",
            },
        }
    )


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

    study_slug = body.get("study_area_slug", "noida-sector-62")
    study_area = StudyArea.objects.filter(slug=study_slug).first()
    if not study_area:
        return _error_response(f"StudyArea '{study_slug}' not found.", status=404)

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
    if not run:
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
    if not run:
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
    if not run:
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
    if not run:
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
        profiles = list(AnalysisProfile.objects.all().order_by("-is_default", "name"))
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
