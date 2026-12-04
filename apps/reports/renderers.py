"""PDF rendering functions for GeoPulse report types.

All functions accept a ``Report`` model instance and return the rendered PDF
as bytes.  They must NOT trigger expensive re-computation (routing, analysis):
all data is loaded from persisted ORM records.

WeasyPrint is used for HTML→PDF.  The HTML templates live in
``apps/reports/templates/reports/``.

Methodology disclosures
-----------------------
Every rendered document must include:
* GHS-POP 2025 epoch is a modelled projection, not observed census data.
* Noida pilot boundary is a query/pilot window, not an authoritative boundary.
* Distinction between raw OSM elements, logical destinations, eligible routing destinations.
* Unknown/unroutable populations are kept separate from confirmed underserved.
* No planning recommendations or claims of legal/buildability suitability.
* OSM (ODbL), JRC (CC-BY 4.0) and Valhalla attribution.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.template.loader import render_to_string
from django.utils import timezone

if TYPE_CHECKING:
    from apps.accessibility.models import AnalysisRun
    from apps.reports.models import Report

logger = logging.getLogger(__name__)

STANDARD_CATEGORIES = ["parks", "transit", "healthcare", "education", "civic"]


def _html_to_pdf(html: str) -> bytes:
    """Convert an HTML string to PDF bytes using WeasyPrint."""
    from weasyprint import HTML  # type: ignore[import]

    return HTML(string=html).write_pdf()


def _extract_audit_metrics(run: "AnalysisRun") -> dict[str, Any]:
    """Extract and validate audit metrics from an AnalysisRun.

    Prefers persisted summary_metrics (both modern engine format and legacy);
    falls back to aggregating CellAccessibilityResult records if summary_metrics
    is missing or empty. Never invents or coaxes missing data.
    """
    summary = run.summary_metrics or {}
    categories = STANDARD_CATEGORIES

    eligible_pop = summary.get("eligible_population")
    if eligible_pop is None:
        eligible_pop = summary.get("total_population")

    comp = summary.get("composite_scores") or {}
    mean_15 = comp.get("mean_score_15")
    mean_10 = comp.get("mean_score_10")
    mean_5 = comp.get("mean_score_5")
    gini_15 = comp.get("gini_coefficient_15")

    # Support legacy format if composite_scores is not present
    if mean_15 is None and "scores" in summary:
        scores = summary["scores"] or {}
        mean_15 = scores.get("score_15")
        mean_10 = scores.get("score_10")
        mean_5 = scores.get("score_5")

    cats_data = summary.get("categories") or {}
    legacy_cov = summary.get("category_coverage") or {}

    has_summary_data = (
        eligible_pop is not None
        or mean_15 is not None
        or bool(cats_data)
        or bool(legacy_cov)
    )

    if has_summary_data:
        resident_pop = float(eligible_pop) if eligible_pop is not None else 0.0
        pop_cells = summary.get("populated_cells_count", 0)
        total_cells = summary.get("total_cells_count", 0)

        category_rows: list[dict[str, Any]] = []
        for cat in categories:
            if cat in cats_data:
                cdata = cats_data[cat] or {}
                is_calc = cdata.get("is_calculable", False)
                dest_count = cdata.get("destinations_count", 0)

                if is_calc:
                    cum_15 = (cdata.get("cumulative_coverage") or {}).get("15") or {}
                    cov_pop = float(cum_15.get("covered_population", 0.0))
                    cov_pct = float(cum_15.get("coverage_pct", 0.0))
                    routed_pop = float(cdata.get("routed_population", 0.0))
                    unrouted_pop = float(cdata.get("unrouted_population", 0.0))
                    underserved_pop = max(0.0, routed_pop - cov_pop)

                    tt = cdata.get("travel_time_minutes") or {}
                    p50 = tt.get("p50_median")
                    p90 = tt.get("p90")
                else:
                    cov_pop = 0.0
                    cov_pct = 0.0
                    underserved_pop = 0.0
                    unrouted_pop = 0.0
                    p50 = None
                    p90 = None
            elif cat in legacy_cov:
                leg = legacy_cov[cat] or {}
                is_calc = True
                dest_count = leg.get("destinations_count", "—")
                cov_pop = float(leg.get("covered", 0.0))
                cov_pct = float(leg.get("percentage", 0.0))
                underserved_pop = float(leg.get("underserved", max(0.0, resident_pop - cov_pop)))
                unrouted_pop = float(leg.get("unknown", 0.0))
                p50 = None
                p90 = None
            else:
                is_calc = False
                dest_count = 0
                cov_pop = 0.0
                cov_pct = 0.0
                underserved_pop = 0.0
                unrouted_pop = 0.0
                p50 = None
                p90 = None

            category_rows.append({
                "category": cat,
                "name": cat.title(),
                "destinations_count": dest_count,
                "is_calculable": is_calc,
                "covered_residents": cov_pop,
                "coverage_share": cov_pct,
                "underserved_residents": underserved_pop,
                "unrouted_residents": unrouted_pop,
                "p50_median": p50,
                "p90": p90,
            })

        return {
            "has_data": True,
            "resident_population": resident_pop,
            "mean_score_15": float(mean_15) if mean_15 is not None else 0.0,
            "mean_score_10": float(mean_10) if mean_10 is not None else 0.0,
            "mean_score_5": float(mean_5) if mean_5 is not None else 0.0,
            "gini_15": gini_15,
            "populated_cells": pop_cells,
            "total_cells": total_cells,
            "category_rows": category_rows,
        }

    # Fallback to CellAccessibilityResult aggregation
    from apps.accessibility.models import CellAccessibilityResult

    cells_qs = CellAccessibilityResult.objects.filter(run=run).select_related("grid_cell")
    total_cells = cells_qs.count()

    if total_cells == 0:
        return {
            "has_data": False,
            "resident_population": 0.0,
            "mean_score_15": 0.0,
            "mean_score_10": 0.0,
            "mean_score_5": 0.0,
            "gini_15": None,
            "populated_cells": 0,
            "total_cells": 0,
            "category_rows": [
                {
                    "category": cat,
                    "name": cat.title(),
                    "destinations_count": 0,
                    "is_calculable": False,
                    "covered_residents": 0.0,
                    "coverage_share": 0.0,
                    "underserved_residents": 0.0,
                    "unrouted_residents": 0.0,
                    "p50_median": None,
                    "p90": None,
                }
                for cat in categories
            ],
        }

    total_pop = 0.0
    pop_cells = 0
    s5_list: list[float] = []
    s10_list: list[float] = []
    s15_list: list[float] = []
    cat_stats: dict[str, dict[str, float]] = {
        cat: {"covered_pop": 0.0, "underserved_pop": 0.0, "unrouted_pop": 0.0}
        for cat in categories
    }

    for cr in cells_qs.iterator(chunk_size=1000):
        cell_pop = float(cr.grid_cell.population_count) if cr.grid_cell else 0.0
        total_pop += cell_pop
        if cell_pop > 0:
            pop_cells += 1

        scores = cr.scores or {}
        if scores.get("score_5") is not None:
            s5_list.append(float(scores["score_5"]))
        if scores.get("score_10") is not None:
            s10_list.append(float(scores["score_10"]))
        if scores.get("score_15") is not None:
            s15_list.append(float(scores["score_15"]))

        cr_results = cr.category_results or {}
        for cat in categories:
            res = cr_results.get(cat) or {}
            dur = res.get("min_duration_minutes")
            status = res.get("status")
            if dur is not None and dur <= 15:
                cat_stats[cat]["covered_pop"] += cell_pop
            elif status == "unreachable" or dur is None:
                cat_stats[cat]["unrouted_pop"] += cell_pop
            else:
                cat_stats[cat]["underserved_pop"] += cell_pop

    mean_5 = sum(s5_list) / len(s5_list) if s5_list else 0.0
    mean_10 = sum(s10_list) / len(s10_list) if s10_list else 0.0
    mean_15 = sum(s15_list) / len(s15_list) if s15_list else 0.0

    category_rows = []
    for cat in categories:
        cov_p = cat_stats[cat]["covered_pop"]
        cov_pct = (cov_p / total_pop * 100.0) if total_pop > 0 else 0.0
        category_rows.append({
            "category": cat,
            "name": cat.title(),
            "destinations_count": "—",
            "is_calculable": True,
            "covered_residents": cov_p,
            "coverage_share": cov_pct,
            "underserved_residents": cat_stats[cat]["underserved_pop"],
            "unrouted_residents": cat_stats[cat]["unrouted_pop"],
            "p50_median": None,
            "p90": None,
        })

    return {
        "has_data": True,
        "resident_population": total_pop,
        "mean_score_15": mean_15,
        "mean_score_10": mean_10,
        "mean_score_5": mean_5,
        "gini_15": None,
        "populated_cells": pop_cells,
        "total_cells": total_cells,
        "category_rows": category_rows,
    }


def render_accessibility_audit(report: "Report") -> bytes:
    """Render an Infrastructure Accessibility Audit PDF."""
    run = report.related_run
    if run is None:
        raise ValueError("Report has no related AnalysisRun.")

    study_area = run.study_area
    kpis = _extract_audit_metrics(run)

    context = {
        "report": report,
        "run": run,
        "study_area": study_area,
        "summary": run.summary_metrics or {},
        "kpis": kpis,
        "category_rows": kpis["category_rows"],
        "generated_at": timezone.now(),
        "CATEGORIES": STANDARD_CATEGORIES,
    }
    html = render_to_string("reports/accessibility_audit.html", context)
    return _html_to_pdf(html)


def render_gap_report(report: "Report") -> bytes:
    """Render an Infrastructure Gap Report PDF."""
    run = report.related_run
    if run is None:
        raise ValueError("Report has no related AnalysisRun.")

    from apps.accessibility.analysis.gaps import (
        compute_coverage_summary,
        compute_cell_deprivation,
    )

    study_area = run.study_area
    thresholds = [5, 10, 15]
    categories = STANDARD_CATEGORIES

    # Load pre-computed coverage at standard thresholds
    coverage_data = {}
    for t in thresholds:
        try:
            coverage_data[t] = compute_coverage_summary(run.pk, t, categories)
        except Exception as exc:
            logger.warning("Gap coverage summary failed for threshold %d: %s", t, exc)
            coverage_data[t] = {}

    cov_15 = coverage_data.get(15, {})
    category_coverage_rows = []
    total_eligible_pop = 0.0
    for cat in categories:
        c = cov_15.get(cat, {})
        cov_pop = float(c.get("covered_population", 0.0))
        cov_pct = float(c.get("covered_pct", 0.0))
        under_pop = float(c.get("underserved_population", 0.0))
        under_pct = float(c.get("underserved_pct", 0.0))
        un_pop = float(c.get("unknown_population", 0.0))
        elig_pop = float(c.get("eligible_population", 0.0))
        if elig_pop > total_eligible_pop:
            total_eligible_pop = elig_pop
        category_coverage_rows.append({
            "category": cat,
            "name": cat.title(),
            "covered_pop": cov_pop,
            "covered_pct": cov_pct,
            "underserved_pop": under_pop,
            "underserved_pct": under_pct,
            "unknown_pop": un_pop,
            "eligible_pop": elig_pop,
            "total_cells": c.get("total_cell_count", 0),
        })

    # Cell deprivation at 15-min threshold
    try:
        deprivation = compute_cell_deprivation(run.pk, 15, categories)
    except Exception as exc:
        logger.warning("Cell deprivation failed for run %d: %s", run.pk, exc)
        deprivation = []

    deprivation_rows = []
    for cell in deprivation[:25]:
        statuses: dict[str, str] = {}
        for cat, stat_val in (cell.get("category_statuses") or {}).items():
            st = stat_val.get("status") if isinstance(stat_val, dict) else str(stat_val)
            statuses[cat] = st
        deprivation_rows.append({
            "grid_key": cell.get("grid_key", "—"),
            "population": float(cell.get("population_count", 0.0)),
            "gap_count": int(cell.get("gap_count", 0)),
            "weighted_score": float(cell.get("weighted_score", 0.0)),
            "statuses": statuses,
        })

    context = {
        "report": report,
        "run": run,
        "study_area": study_area,
        "coverage_data": coverage_data,
        "category_coverage_rows": category_coverage_rows,
        "deprivation_rows": deprivation_rows,
        "total_eligible_pop": total_eligible_pop,
        "has_data": bool(category_coverage_rows and total_eligible_pop > 0),
        "generated_at": timezone.now(),
        "CATEGORIES": categories,
        "THRESHOLDS": thresholds,
    }
    html = render_to_string("reports/gap_analysis.html", context)
    return _html_to_pdf(html)


def render_placement_report(report: "Report") -> bytes:
    """Render a Facility Placement Scenario Report PDF."""
    scenario = report.related_scenario
    if scenario is None:
        raise ValueError("Report has no related FacilityPlacementScenario.")

    run = scenario.baseline_run
    selections = list(scenario.selections.select_related("candidate").order_by("selection_order"))
    candidates = list(scenario.candidates.order_by("candidate_index"))

    summary = scenario.summary or {}
    kpis = {
        "baseline_covered_population": float(summary.get("baseline_covered_population", 0.0)),
        "additional_population": float(summary.get("additional_population", summary.get("additional_population_covered", 0.0))),
        "scenario_covered_population": float(summary.get("scenario_covered_population", summary.get("total_scenario_covered_population", 0.0))),
        "scenario_coverage_pct": float(summary.get("scenario_coverage_pct", 0.0)),
        "baseline_coverage_pct": float(summary.get("assessed_coverage_pct", 0.0)),
        "total_population": float(summary.get("total_population", 0.0)),
        "baseline_unknown_population": float(summary.get("baseline_unknown_population", 0.0)),
        "k_selected": summary.get("k_selected", len(selections)),
        "k_requested": summary.get("k_requested", scenario.k_facilities),
    }

    context = {
        "report": report,
        "scenario": scenario,
        "run": run,
        "study_area": run.study_area if run else None,
        "selections": selections,
        "candidates": candidates,
        "kpis": kpis,
        "summary": summary,
        "generated_at": timezone.now(),
    }
    html = render_to_string("reports/placement_scenario.html", context)
    return _html_to_pdf(html)


# Registry mapping report_type → render function
RENDERERS = {
    "accessibility_audit": render_accessibility_audit,
    "gap_analysis": render_gap_report,
    "placement_scenario": render_placement_report,
}
