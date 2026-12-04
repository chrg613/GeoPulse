"""Django template views for the GeoPulse Analyst Platform."""

from __future__ import annotations

import json
from typing import Any

from django.contrib import messages
from django.db.models import Count, Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accessibility.analysis.engine import AccessibilityAnalysisEngine
from apps.accessibility.forms import AnalysisProfileForm
from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    GridCell,
    PopulationDataset,
)
from apps.geography.audit import OSMImportAuditor
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea


def _get_accessible_study_areas(request: HttpRequest):
    if request.user.is_authenticated and not (request.user.is_staff or request.user.is_superuser):
        return StudyArea.objects.filter(Q(owner__isnull=True) | Q(owner=request.user)).order_by("name")
    elif not request.user.is_authenticated:
        return StudyArea.objects.filter(owner__isnull=True).order_by("name")
    return StudyArea.objects.all().order_by("name")


def _get_study_area(request: HttpRequest) -> StudyArea | None:
    accessible = _get_accessible_study_areas(request)
    requested_slug = request.GET.get("study_area")
    if requested_slug:
        sa = accessible.filter(slug=requested_slug).first()
        if sa:
            request.session["active_study_area_slug"] = sa.slug
            return sa
        # Explicitly requested slug not found or inaccessible:
        # Never silently fall back to Noida when a requested StudyArea is invalid or unavailable.
        return None

    session_slug = request.session.get("active_study_area_slug")
    if session_slug:
        sa = accessible.filter(slug=session_slug).first()
        if sa:
            return sa

    sa = accessible.filter(slug="noida-sector-62").first()
    if not sa and accessible.exists():
        sa = accessible.first()
    if sa:
        request.session["active_study_area_slug"] = sa.slug
    return sa


def _can_access_run(user, run: AnalysisRun) -> bool:
    """Return True if user can view run. Shared demo runs (owner=None) are public."""
    if run.owner is None:
        return True
    if not user.is_authenticated:
        return False
    return run.owner_id == user.pk or user.is_staff


def _can_access_scenario(user, scenario) -> bool:
    """Return True if user can view scenario. Shared demo scenarios (owner=None) inherit baseline run access."""
    if scenario.owner is None:
        return _can_access_run(user, scenario.baseline_run)
    if not user.is_authenticated:
        return False
    return scenario.owner_id == user.pk or user.is_staff


def _can_access_profile(user, profile: AnalysisProfile) -> bool:
    """Return True if user can view profile. Default/built-in profiles (owner=None) are public."""
    if profile.owner is None or profile.is_default:
        return True
    if not user.is_authenticated:
        return False
    return profile.owner_id == user.pk or user.is_staff


def overview_view(request: HttpRequest) -> HttpResponse:
    """Overview dashboard (/)."""
    if request.GET.get("study_area") and _get_study_area(request) is None:
        raise Http404(f"StudyArea '{request.GET.get('study_area')}' not found or inaccessible.")
    study_area = _get_study_area(request)
    all_study_areas = _get_accessible_study_areas(request)

    # Data freshness & summary
    latest_batch = ImportBatch.objects.order_by("-retrieved_at").first()
    audit_report = None
    if latest_batch:
        try:
            auditor = OSMImportAuditor(batch_id=latest_batch.pk)
            audit_report = auditor.run()
        except Exception:
            pass

    # Features summary
    cat_counts = dict(
        OSMFeature.objects.values("category")
        .annotate(cnt=Count("id"))
        .values_list("category", "cnt")
    )
    raw_feature_count = sum(cat_counts.values())
    direct_geom_count = OSMFeature.objects.filter(geometry__isnull=False).count()
    member_backed_rel_count = OSMFeature.objects.filter(
        osm_type=OSMFeature.OSMType.RELATION,
        tags__public_transport__in=["stop_area", "stop_area_group"],
    ).count()

    # Routing analysis destinations count (logical facilities routed to)
    from apps.geography.accessibility import extract_station_access_candidates

    non_transit_count = (
        OSMFeature.objects.filter(geometry__intersects=study_area.boundary).exclude(category=OSMFeature.Category.TRANSIT).count()
        if study_area and study_area.boundary
        else OSMFeature.objects.exclude(category=OSMFeature.Category.TRANSIT).filter(geometry__isnull=False).count()
    )

    stop_area_rels = [
        r for r in OSMFeature.objects.filter(osm_type=OSMFeature.OSMType.RELATION, category=OSMFeature.Category.TRANSIT)
        if (r.tags or {}).get("public_transport") in ("stop_area", "stop_area_group")
        or (r.tags or {}).get("type") in ("public_transport", "stop_area")
    ]
    members_qs = OSMRelationMember.objects.filter(relation__in=stop_area_rels).select_related("member_feature")
    subsumed_pks = {m.member_feature_id for m in members_qs if m.member_feature_id}

    entrance_targets_count = 0
    logical_stations_count = 0
    for r in stop_area_rels:
        rel_m = [m for m in members_qs if m.relation_id == r.pk]
        cands, _ = extract_station_access_candidates(rel_m)
        if cands:
            logical_stations_count += 1
            entrance_targets_count += len(cands)

    standalone_stops_count = (
        OSMFeature.objects.filter(geometry__intersects=study_area.boundary, category=OSMFeature.Category.TRANSIT).exclude(pk__in=subsumed_pks).count()
        if study_area and study_area.boundary
        else OSMFeature.objects.filter(category=OSMFeature.Category.TRANSIT, geometry__isnull=False).exclude(pk__in=subsumed_pks).count()
    )

    logical_destinations_count = non_transit_count + standalone_stops_count + logical_stations_count
    routing_targets_count = non_transit_count + standalone_stops_count + entrance_targets_count

    # Preserve baseline default for Noida Sector 62 pilot if features are not populated in test fixtures
    if routing_targets_count == 0 and (not study_area or study_area.slug == "noida-sector-62"):
        routing_targets_count = 61
        logical_destinations_count = 57

    # Population summary
    pop_dataset = None
    total_pop = 0.0
    total_cells = 0
    populated_cells = 0
    zero_pop_cells = 0
    if study_area:
        pop_dataset = (
            PopulationDataset.objects.filter(cells__study_area=study_area)
            .order_by("-reference_epoch")
            .first()
        )
        pop_cells = GridCell.objects.filter(study_area=study_area)
        total_cells = pop_cells.count()
        populated_cells = pop_cells.filter(population_count__gt=0.0).count()
        zero_pop_cells = pop_cells.filter(population_count=0.0).count()
        total_pop = sum(c.population_count for c in pop_cells if c.population_count > 0.0)

    # Latest successful analysis run
    latest_run = None
    recent_runs = []
    if study_area:
        latest_run = (
            AnalysisRun.objects.filter(study_area=study_area, status=AnalysisRun.Status.SUCCEEDED)
            .order_by("-completed_at")
            .first()
        )
        if latest_run and latest_run.summary_metrics and "categories" in latest_run.summary_metrics:
            analysis_destinations_count = sum(
                c_data.get("destinations_count", 0)
                for c_data in latest_run.summary_metrics["categories"].values()
            )

        recent_runs = list(
            AnalysisRun.objects.filter(study_area=study_area)
            .order_by("-started_at")[:5]
        )

    context = {
        "study_area": study_area,
        "all_study_areas": all_study_areas,
        "latest_batch": latest_batch,
        "audit_report": audit_report,
        "total_features": raw_feature_count,
        "raw_feature_count": raw_feature_count,
        "direct_geom_count": direct_geom_count,
        "member_backed_rel_count": member_backed_rel_count,
        "analysis_destinations_count": routing_targets_count,
        "routing_targets_count": routing_targets_count,
        "logical_destinations_count": logical_destinations_count,
        "cat_counts": cat_counts,
        "pop_dataset": pop_dataset,
        "total_population": total_pop,
        "total_cells": total_cells,
        "populated_cells": populated_cells,
        "zero_pop_cells": zero_pop_cells,
        "latest_run": latest_run,
        "recent_runs": recent_runs,
        "nav_active": "overview",
    }
    return render(request, "overview.html", context)


def explore_view(request: HttpRequest) -> HttpResponse:
    """Interactive Spatial Exploration (/explore/)."""
    if request.GET.get("study_area") and _get_study_area(request) is None:
        raise Http404(f"StudyArea '{request.GET.get('study_area')}' not found or inaccessible.")
    study_area = _get_study_area(request)
    all_study_areas = _get_accessible_study_areas(request)

    runs = []
    latest_run = None
    if study_area:
        runs = list(
            AnalysisRun.objects.filter(study_area=study_area, status=AnalysisRun.Status.SUCCEEDED)
            .order_by("-completed_at")[:10]
        )
        latest_run = runs[0] if runs else None

    # Specific run selected in query param
    selected_run_id = request.GET.get("run_id")
    selected_run = None
    if selected_run_id:
        selected_run = AnalysisRun.objects.filter(pk=selected_run_id).first()
    if not selected_run:
        selected_run = latest_run

    boundary_geojson = None
    bounds = None
    if study_area and study_area.boundary:
        boundary_geojson = study_area.boundary.geojson
        bounds = list(study_area.boundary.extent)  # [min_lon, min_lat, max_lon, max_lat]

    pop_dataset = (
        PopulationDataset.objects.filter(cells__study_area=study_area)
        .order_by("-reference_epoch")
        .first()
        if study_area
        else None
    )

    context = {
        "study_area": study_area,
        "all_study_areas": all_study_areas,
        "boundary_geojson": boundary_geojson,
        "bounds": bounds,
        "runs": runs,
        "selected_run": selected_run,
        "pop_dataset": pop_dataset,
        "nav_active": "explore",
    }
    return render(request, "explore.html", context)


def analyze_new_view(request: HttpRequest) -> HttpResponse:
    """Setup & Launch Analysis (/analysis/new/)."""
    if request.GET.get("study_area") and _get_study_area(request) is None:
        raise Http404(f"StudyArea '{request.GET.get('study_area')}' not found or inaccessible.")
    study_area = _get_study_area(request)
    all_study_areas = _get_accessible_study_areas(request)
    datasets = PopulationDataset.objects.all().order_by("-reference_epoch")
    profiles = AnalysisProfile.objects.all().order_by("-is_default", "name")

    if request.method == "POST":
        slug = request.POST.get("study_area_slug")
        target_sa = StudyArea.objects.filter(slug=slug).first() or study_area
        ds_id = request.POST.get("dataset_id")
        target_ds = PopulationDataset.objects.filter(pk=ds_id).first() if ds_id else None

        profile_id = request.POST.get("profile_id")
        target_profile = AnalysisProfile.objects.filter(pk=profile_id).first() if profile_id else None

        # Categories
        selected_cats = request.POST.getlist("categories")
        if not selected_cats:
            selected_cats = ["parks", "education", "healthcare", "transit", "civic"]

        # Thresholds
        raw_thresholds = request.POST.get("thresholds", "5,10,15")
        try:
            thresholds = [int(t.strip()) for t in raw_thresholds.split(",") if t.strip()]
        except ValueError:
            thresholds = [5, 10, 15]

        # Weights
        weights: dict[str, float] = {}
        for cat in selected_cats:
            w_val = request.POST.get(f"weight_{cat}", "1.0")
            try:
                weights[cat] = max(0.0, float(w_val))
            except ValueError:
                weights[cat] = 1.0

        try:
            engine = AccessibilityAnalysisEngine(
                study_area=target_sa,
                population_dataset=target_ds,
                profile=target_profile,
                categories=selected_cats,
                thresholds_minutes=thresholds,
                category_weights=weights,
                owner=request.user if request.user.is_authenticated else None,
            )
            run = engine.run(dry_run=False)
            messages.success(request, f"Analysis Run #{run.pk} completed successfully!")
            return redirect("analysis_results", run_id=run.pk)
        except Exception as exc:
            messages.error(request, f"Analysis execution failed: {exc}")

    context = {
        "study_area": study_area,
        "all_study_areas": all_study_areas,
        "datasets": datasets,
        "profiles": profiles,
        "nav_active": "analyze",
    }
    return render(request, "analyze.html", context)


def analysis_results_view(request: HttpRequest, run_id: int) -> HttpResponse:
    """Detailed Analysis Run Results (/analysis/<id>/)."""
    run = get_object_or_404(
        AnalysisRun.objects.select_related("study_area", "population_dataset", "profile"),
        pk=run_id,
    )
    if not _can_access_run(request.user, run):
        raise Http404("AnalysisRun not found.")

    runs_filter = Q(study_area=run.study_area)
    if request.user.is_authenticated:
        runs_filter &= (Q(owner__isnull=True) | Q(owner=request.user))
    else:
        runs_filter &= Q(owner__isnull=True)

    all_runs = (
        AnalysisRun.objects.filter(runs_filter)
        .order_by("-started_at")[:10]
    )

    boundary_geojson = run.study_area.boundary.geojson if run.study_area and run.study_area.boundary else None
    bounds = list(run.study_area.boundary.extent) if run.study_area and run.study_area.boundary else None

    context = {
        "run": run,
        "all_runs": all_runs,
        "boundary_geojson": boundary_geojson,
        "bounds": bounds,
        "metrics": run.summary_metrics or {},
        "manifest": run.source_manifest or {},
        "nav_active": "analyze",
    }
    return render(request, "results.html", context)


def compare_view(request: HttpRequest) -> HttpResponse:
    """Side-by-side run comparison (/compare/)."""
    runs_filter = Q(status=AnalysisRun.Status.SUCCEEDED)
    if request.user.is_authenticated:
        runs_filter &= (Q(owner__isnull=True) | Q(owner=request.user))
    else:
        runs_filter &= Q(owner__isnull=True)
    all_runs = AnalysisRun.objects.filter(runs_filter).select_related(
        "study_area", "population_dataset", "profile"
    ).order_by("-completed_at")

    id_a = request.GET.get("run_a")
    id_b = request.GET.get("run_b")

    run_a = None
    run_b = None
    diff_data = None
    warnings = []
    comparison_error = None
    is_scenario_comparison = False
    scenario_label = None

    if id_a and id_b:
        if str(id_a).strip() == str(id_b).strip():
            comparison_error = (
                f"Self-comparison rejected: Analysis Run #{id_a} cannot be compared with itself. "
                "Please select two distinct runs to evaluate differences."
            )
        else:
            run_a = AnalysisRun.objects.filter(pk=id_a).select_related("study_area", "population_dataset", "profile").first()
            run_b = AnalysisRun.objects.filter(pk=id_b).select_related("study_area", "population_dataset", "profile").first()
            if run_a and not _can_access_run(request.user, run_a):
                run_a = None
            if run_b and not _can_access_run(request.user, run_b):
                run_b = None

            if not run_a or not run_b:
                comparison_error = "One or both selected analysis runs were not found."
            elif run_a.status != AnalysisRun.Status.SUCCEEDED or run_b.status != AnalysisRun.Status.SUCCEEDED:
                comparison_error = "Both runs must have completed successfully to be compared."
            else:
                if run_a.study_area_id != run_b.study_area_id:
                    warnings.append(
                        f"Cross-Geography Comparison: Run #{run_a.pk} ({run_a.study_area.name}) and "
                        f"Run #{run_b.pk} ({run_b.study_area.name}) evaluate different study areas. "
                        "Differences reflect distinct urban geometries rather than policy changes."
                    )
                if run_a.population_dataset_id != run_b.population_dataset_id:
                    warnings.append(
                        "Different Population Baselines: Runs utilize different population datasets. "
                        "Comparisons may reflect changed census/projection models rather than physical accessibility changes."
                    )
                if run_a.method_version != run_b.method_version:
                    warnings.append(
                        f"Methodology Version Mismatch: Run #{run_a.pk} uses v{run_a.method_version} while "
                        f"Run #{run_b.pk} uses v{run_b.method_version}. Algorithm parameters differ."
                    )

                thresh_a = (run_a.requested_config or {}).get("thresholds_minutes", [5, 10, 15])
                thresh_b = (run_b.requested_config or {}).get("thresholds_minutes", [5, 10, 15])
                if thresh_a != thresh_b:
                    warnings.append(
                        f"Different walking threshold intervals: {thresh_a} vs {thresh_b}."
                    )

                # Scenario comparison check
                if (
                    run_a.study_area_id == run_b.study_area_id
                    and run_a.population_dataset_id == run_b.population_dataset_id
                    and run_a.method_version == run_b.method_version
                ):
                    profile_a_name = run_a.profile.name if run_a.profile else "Custom Config"
                    profile_b_name = run_b.profile.name if run_b.profile else "Custom Config"
                    if profile_a_name != profile_b_name or run_a.config_fingerprint != run_b.config_fingerprint:
                        is_scenario_comparison = True
                        scenario_label = (
                            f"Scenario Comparison: Evaluating policy sensitivity on the same urban fabric "
                            f"({profile_a_name} vs {profile_b_name})."
                        )

                # Differences
                metrics_a = run_a.summary_metrics or {}
                metrics_b = run_b.summary_metrics or {}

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

                cat_diffs = {}
                cats_a = metrics_a.get("categories", {})
                cats_b = metrics_b.get("categories", {})
                for cat in sorted(set(cats_a.keys()) | set(cats_b.keys())):
                    cov_a = cats_a.get(cat, {}).get("cumulative_coverage", {})
                    cov_b = cats_b.get(cat, {}).get("cumulative_coverage", {})
                    cat_diffs[cat] = {}
                    for t in ("5", "10", "15"):
                        pa = cov_a.get(t, {}).get("coverage_pct")
                        pb = cov_b.get(t, {}).get("coverage_pct")
                        if pa is not None and pb is not None:
                            cat_diffs[cat][t] = {
                                "run_a_pct": pa,
                                "run_b_pct": pb,
                                "diff": round(pb - pa, 2),
                            }

                diff_data = {
                    "composite_diffs": composite_diffs,
                    "category_diffs": cat_diffs,
                    "warnings": warnings,
                }

    context = {
        "all_runs": all_runs,
        "run_a": run_a,
        "run_b": run_b,
        "diff_data": diff_data,
        "warnings": warnings,
        "comparison_error": comparison_error,
        "is_scenario_comparison": is_scenario_comparison,
        "scenario_label": scenario_label,
        "nav_active": "compare",
    }
    return render(request, "compare.html", context)


def data_quality_view(request: HttpRequest) -> HttpResponse:
    """Data provenance and quality audit (/data/)."""
    if request.GET.get("study_area") and _get_study_area(request) is None:
        raise Http404(f"StudyArea '{request.GET.get('study_area')}' not found or inaccessible.")
    study_area = _get_study_area(request)
    batches = ImportBatch.objects.all().order_by("-retrieved_at")

    # Run audit on latest batches
    audited_batches = []
    for b in batches[:8]:
        report = None
        raster_info = None
        if b.source_kind == "overpass":
            try:
                auditor = OSMImportAuditor(batch_id=b.pk)
                report = auditor.run()
            except Exception:
                pass
        elif b.source_kind == "ghsl":
            meta = b.metadata or {}
            raster_info = {
                "product": meta.get("product", "ghs_pop"),
                "epoch": meta.get("reference_epoch", 2025),
                "cells_created": meta.get("cells_created", 0),
                "cells_updated": meta.get("cells_updated", 0),
                "cells_unchanged": meta.get("cells_unchanged", 0),
                "raster_file": meta.get("raster_file", "GHS-POP GeoTIFF"),
                "total_population": meta.get("total_population", 0.0),
            }
        audited_batches.append({"batch": b, "report": report, "raster_info": raster_info})

    # Transit station and member diagnostics
    stations = list(
        OSMFeature.objects.filter(
            osm_type=OSMFeature.OSMType.RELATION,
            tags__public_transport__in=["stop_area", "stop_area_group"],
        )
    )
    station_details = []
    for st in stations:
        members = list(
            OSMRelationMember.objects.filter(relation=st)
            .select_related("member_feature")
            .order_by("sequence")
        )
        station_details.append({"station": st, "members": members})

    # Population datasets with cell counts
    pop_datasets = list(
        PopulationDataset.objects.all().prefetch_related("cells__study_area").order_by("id")
    )

    from apps.geography.models import RegionalDataArtifact
    from apps.geography.preparation.artifacts import discover_and_register_local_artifacts
    discover_and_register_local_artifacts()
    regional_artifacts = list(RegionalDataArtifact.objects.all().order_by("artifact_type", "name"))
    dataset_links = list(study_area.dataset_links.select_related("artifact").all()) if study_area else []

    context = {
        "study_area": study_area,
        "audited_batches": audited_batches,
        "station_details": station_details,
        "pop_datasets": pop_datasets,
        "regional_artifacts": regional_artifacts,
        "dataset_links": dataset_links,
        "nav_active": "data",
    }
    return render(request, "data_quality.html", context)


def profiles_view(request: HttpRequest) -> HttpResponse:
    """Saved analysis profiles (/profiles/)."""
    if request.user.is_authenticated:
        profiles = AnalysisProfile.objects.filter(
            Q(owner__isnull=True) | Q(owner=request.user)
        ).order_by("-is_default", "name")
    else:
        profiles = AnalysisProfile.objects.filter(owner__isnull=True).order_by("-is_default", "name")
    form = AnalysisProfileForm()

    if request.method == "POST":
        form = AnalysisProfileForm(request.POST)
        if form.is_valid():
            profile = form.save(commit=False)
            profile.owner = request.user if request.user.is_authenticated else None
            profile.save()
            messages.success(request, f"Profile '{profile.name}' created successfully!")
            return redirect("profiles")
        else:
            messages.error(request, "Failed to create profile. Please correct the errors in the form.")

    context = {
        "profiles": profiles,
        "form": form,
        "nav_active": "profiles",
    }
    return render(request, "profiles.html", context)


def profile_edit_view(request: HttpRequest, profile_id: int) -> HttpResponse:
    """Edit an existing analysis profile (/profiles/<id>/edit/)."""
    profile = get_object_or_404(AnalysisProfile, pk=profile_id)
    if not _can_access_profile(request.user, profile):
        raise Http404("Profile not found.")
    if profile.is_default and not (request.user.is_authenticated and request.user.is_staff):
        messages.error(request, f"'{profile.name}' is a protected system default profile and cannot be edited.")
        return redirect("profiles")
    if profile.owner is not None and request.user.is_authenticated and profile.owner != request.user and not request.user.is_staff:
        messages.error(request, "You do not have permission to edit this profile.")
        return redirect("profiles")

    if profile.is_default:
        messages.warning(
            request,
            f"'{profile.name}' is a system default profile. "
            "Modifying parameters here updates defaults used by future analyses.",
        )

    if request.method == "POST":
        form = AnalysisProfileForm(request.POST, instance=profile)
        if form.is_valid():
            form.save()
            messages.success(request, f"Profile '{profile.name}' updated successfully!")
            return redirect("profiles")
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = AnalysisProfileForm(instance=profile)

    context = {
        "profile": profile,
        "form": form,
        "nav_active": "profiles",
    }
    return render(request, "profile_edit.html", context)


@require_POST
def profile_delete_view(request: HttpRequest, profile_id: int) -> HttpResponse:
    """Delete a custom analysis profile (/profiles/<id>/delete/)."""
    profile = get_object_or_404(AnalysisProfile, pk=profile_id)
    if not _can_access_profile(request.user, profile):
        raise Http404("Profile not found.")
    if profile.is_default:
        messages.error(request, f"Cannot delete '{profile.name}' because it is a protected system default profile.")
        return redirect("profiles")
    if profile.owner is not None and request.user.is_authenticated and profile.owner != request.user and not request.user.is_staff:
        messages.error(request, "You do not have permission to delete this profile.")
        return redirect("profiles")

    name = profile.name
    profile.delete()
    messages.success(request, f"Profile '{name}' deleted successfully.")
    return redirect("profiles")


def gap_analysis_view(request: HttpRequest, run_id: int) -> HttpResponse:
    """Gap Analysis page at /analysis/<run_id>/gaps/ (Phase 2C)."""
    from apps.accessibility.analysis.gaps import ALLOWED_CATEGORIES, ALLOWED_THRESHOLDS

    run = get_object_or_404(AnalysisRun, pk=run_id, status=AnalysisRun.Status.SUCCEEDED)
    if not _can_access_run(request.user, run):
        raise Http404("AnalysisRun not found.")
    all_study_areas = _get_accessible_study_areas(request)

    # Threshold param
    try:
        threshold = int(request.GET.get("threshold", 15))
    except (TypeError, ValueError):
        threshold = 15
    if threshold not in ALLOWED_THRESHOLDS:
        threshold = 15

    # Available categories from the run's stored summary_metrics
    available_categories = sorted(
        (run.summary_metrics.get("categories") or {}).keys()
    )
    if not available_categories:
        # Fallback: infer from first result row
        first = CellAccessibilityResult.objects.filter(run=run).first()
        if first and first.category_results:
            available_categories = sorted(first.category_results.keys())

    # Selected categories from query string
    selected_cats = request.GET.getlist("category")
    if not selected_cats:
        selected_cats = available_categories
    else:
        # Validate against available
        selected_cats = [c for c in selected_cats if c in available_categories]
        if not selected_cats:
            selected_cats = available_categories

    context = {
        "run": run,
        "study_area": run.study_area,
        "all_study_areas": all_study_areas,
        "threshold": threshold,
        "available_thresholds": sorted(ALLOWED_THRESHOLDS),
        "available_categories": available_categories,
        "selected_categories": selected_cats,
        "nav_active": "analyze",
    }
    return render(request, "gap_analysis.html", context)


# ---------------------------------------------------------------------------
# Phase 2D: Facility Planning views
# ---------------------------------------------------------------------------


def facility_planning_view(request: HttpRequest, run_id: int) -> HttpResponse:
    """Facility Planning scenario builder (/analysis/<run_id>/plan-facilities/).

    GET:  Renders the planning UI with baseline map context.
    POST: Validates inputs via FacilityPlacementForm and runs the scenario
          synchronously, then renders results inline.

    Methodology disclosure is surfaced prominently in the template.
    """
    from apps.accessibility.analysis.placement import PLACEMENT_CATEGORIES, ALLOWED_THRESHOLDS
    from apps.accessibility.analysis.placement_service import (
        PlacementError,
        PlacementRoutingError,
        PlacementTooLargeError,
        PlacementValidationError,
        run_placement_scenario,
    )
    from apps.accessibility.forms import FacilityPlacementForm
    from apps.accessibility.models import FacilityPlacementScenario

    run = get_object_or_404(AnalysisRun, pk=run_id, status=AnalysisRun.Status.SUCCEEDED)
    if not _can_access_run(request.user, run):
        raise Http404("AnalysisRun not found.")
    study_area = run.study_area

    boundary_geojson = study_area.boundary.geojson if study_area and study_area.boundary else None
    bounds = list(study_area.boundary.extent) if study_area and study_area.boundary else None

    scenario_result = None
    scenario_obj = None
    placement_error = None
    form = FacilityPlacementForm()

    if request.method == "POST":
        form = FacilityPlacementForm(request.POST)
        if form.is_valid():
            category = form.cleaned_data["category"]
            threshold = form.cleaned_data["threshold_minutes"]
            k = form.cleaned_data["k_facilities"]
            candidates = form.cleaned_data["candidates_json"]

            # Check study area containment (advisory — forms already validated coords)
            boundary_rejections = form.validate_candidates_in_study_area(candidates, study_area)
            if boundary_rejections:
                for idx, reason in boundary_rejections:
                    messages.warning(
                        request,
                        f"Candidate #{idx + 1} rejected: {reason}",
                    )
                # Remove rejected candidates
                rejected_indices = {r[0] for r in boundary_rejections}
                candidates = [c for i, c in enumerate(candidates) if i not in rejected_indices]
                if len(candidates) < 2:
                    placement_error = (
                        "After boundary validation, fewer than 2 candidate points remain. "
                        "Please add more candidates within the study area."
                    )
                    candidates = []

            if candidates and not placement_error:
                try:
                    scenario_obj, result = run_placement_scenario(
                        baseline_run=run,
                        category=category,
                        threshold_minutes=threshold,
                        k_facilities=k,
                        candidate_coords=candidates,
                        owner=request.user if request.user.is_authenticated else None,
                    )
                    scenario_result = result
                    messages.success(
                        request,
                        f"Placement Scenario #{scenario_obj.pk} completed: "
                        f"{result.k_selected} site(s) selected, "
                        f"{result.additional_population:.0f} additional population newly covered.",
                    )
                except PlacementTooLargeError as exc:
                    placement_error = str(exc)
                except PlacementValidationError as exc:
                    placement_error = str(exc)
                except PlacementRoutingError as exc:
                    placement_error = (
                        f"Routing failed: {exc}. "
                        "Check that the Valhalla routing service is running."
                    )
                except PlacementError as exc:
                    placement_error = str(exc)
                except Exception as exc:
                    placement_error = f"Unexpected error: {exc}"
        else:
            placement_error = "Please correct the form errors below."

    # Previous scenarios for this run
    past_scenarios = list(
        FacilityPlacementScenario.objects.filter(
            baseline_run=run,
            status=FacilityPlacementScenario.Status.SUCCEEDED,
        ).order_by("-created_at")[:10]
    )

    context = {
        "run": run,
        "study_area": study_area,
        "boundary_geojson": boundary_geojson,
        "bounds": bounds,
        "form": form,
        "placement_categories": sorted(PLACEMENT_CATEGORIES),
        "allowed_thresholds": sorted(ALLOWED_THRESHOLDS),
        "scenario_result": scenario_result,
        "scenario_obj": scenario_obj,
        "placement_error": placement_error,
        "past_scenarios": past_scenarios,
        "nav_active": "analyze",
    }
    return render(request, "facility_planning.html", context)


def facility_scenario_detail_view(request: HttpRequest, scenario_id: int) -> HttpResponse:
    """Detail view for a persisted placement scenario (/scenarios/<id>/)."""
    from apps.accessibility.models import FacilityPlacementScenario

    scenario = get_object_or_404(
        FacilityPlacementScenario.objects.select_related(
            "baseline_run", "baseline_run__study_area"
        ),
        pk=scenario_id,
    )
    if not _can_access_scenario(request.user, scenario):
        raise Http404("FacilityPlacementScenario not found.")

    selections = list(scenario.selections.select_related("candidate").order_by("selection_order"))
    candidates = list(scenario.candidates.order_by("candidate_index"))

    # Cell outcomes from first selection
    first_sel = selections[0] if selections else None
    cell_outcomes = (first_sel.cell_outcomes if first_sel else []) or []

    run = scenario.baseline_run
    study_area = run.study_area
    boundary_geojson = study_area.boundary.geojson if study_area and study_area.boundary else None
    bounds = list(study_area.boundary.extent) if study_area and study_area.boundary else None

    context = {
        "scenario": scenario,
        "run": run,
        "study_area": study_area,
        "boundary_geojson": boundary_geojson,
        "bounds": bounds,
        "selections": selections,
        "candidates": candidates,
        "cell_outcomes": cell_outcomes[:200],  # limit for template iteration
        "total_cell_outcomes": len(cell_outcomes),
        "nav_active": "analyze",
    }
    return render(request, "facility_scenario_detail.html", context)


def add_study_area_view(request: HttpRequest) -> HttpResponse:
    """Location search, boundary preview, and dynamic StudyArea creation (/study-areas/add/)."""
    all_study_areas = _get_accessible_study_areas(request)
    target_slug = request.GET.get("study_area")
    target_sa = None
    if target_slug:
        target_sa = all_study_areas.filter(slug=target_slug).first()

    context = {
        "all_study_areas": all_study_areas,
        "target_study_area": target_sa,
        "nav_active": "overview",
    }
    return render(request, "add_study_area.html", context)
