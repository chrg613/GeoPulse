"""Infrastructure Gap Analysis domain service for GeoPulse Phase 2C.

Derives gap metrics from persisted CellAccessibilityResult records without
issuing new Valhalla routing requests.  All population figures are modelled
estimates from GHS-POP R2023A (JRC, European Commission).

Design decisions
----------------
* No new persistent tables are created.  All metrics are computed on-the-fly
  from CellAccessibilityResult + GridCell per AnalysisRun.
* "Covered" means min_duration_minutes <= threshold AND status is not
  beyond_threshold.  "Underserved" means the category is not covered.
  "Unknown" means the category key is absent from category_results (edge case).
* Eligible population denominator = all cells with population_count > 0.
  Zero-pop cells contribute 0 to population totals but appear in cell tallies.
  NoData cells are never ingested so they never appear here.
* Weighted deprivation score: weight_i * is_underserved_i summed over included
  categories, then divided by sum of weights for those categories (normalized
  to [0, 1]).  Equal weights (1.0 each) are the default.
* Population-weighted percentiles: cells sorted by travel time, cumulative pop
  accumulated until the target fractile is reached.
* Never coerce beyond_threshold or null to zero travel times.
* Composite opportunity scores (from engine.py) are semantically distinct from
  deprivation scores; this module does not modify or relabel them.
"""

from __future__ import annotations

import logging
from typing import Any

from apps.accessibility.models import AnalysisRun, CellAccessibilityResult

logger = logging.getLogger(__name__)

ALLOWED_THRESHOLDS: frozenset[int] = frozenset({5, 10, 15})
ALLOWED_CATEGORIES: frozenset[str] = frozenset(
    {"parks", "transit", "education", "healthcare", "civic"}
)

# Default equal weights for all categories
_DEFAULT_WEIGHTS: dict[str, float] = {cat: 1.0 for cat in ALLOWED_CATEGORIES}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _load_results(run_id: int) -> list[CellAccessibilityResult]:
    """Load all CellAccessibilityResult rows for a run with grid_cell prefetched.

    Single DB round-trip; reused by all public functions.
    """
    return list(
        CellAccessibilityResult.objects.filter(run_id=run_id)
        .select_related("grid_cell")
        .order_by("grid_cell__grid_key")
    )


def _is_covered(cat_data: dict[str, Any] | None, threshold: int) -> bool:
    """Return True when cat_data indicates ≤ threshold travel time."""
    if cat_data is None:
        return False
    status = cat_data.get("status", "")
    if status == "beyond_threshold":
        return False
    minutes = cat_data.get("min_duration_minutes")
    if minutes is None:
        return False
    return float(minutes) <= threshold


def _cell_centroid(result: CellAccessibilityResult) -> list[float] | None:
    """Return [lon, lat] of grid cell centroid in WGS84, or None."""
    geom = result.grid_cell.geometry
    if geom is None:
        return None
    centroid = geom.centroid
    return [round(centroid.x, 6), round(centroid.y, 6)]


def _pop_weighted_percentile(
    pairs: list[tuple[float, float]], fractile: float
) -> float | None:
    """Population-weighted percentile of travel times.

    pairs: [(min_duration_minutes, population_count), ...]
    fractile: 0.0 – 1.0 (e.g. 0.5 for median, 0.9 for P90)
    Returns the travel time at which cumulative population reaches fractile.
    Returns None if pairs is empty.
    """
    if not pairs:
        return None
    pairs_sorted = sorted(pairs, key=lambda p: p[0])
    total_pop = sum(p for _, p in pairs_sorted)
    if total_pop <= 0:
        return None
    target = fractile * total_pop
    cumulative = 0.0
    for t, p in pairs_sorted:
        cumulative += p
        if cumulative >= target:
            return round(t, 2)
    return round(pairs_sorted[-1][0], 2)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def compute_coverage_summary(
    run_id: int,
    threshold: int,
    categories: list[str],
) -> dict[str, dict[str, Any]]:
    """Per-category population/cell coverage at the given threshold.

    Returns a dict keyed by category name with structure::

        {
            "covered_population":    float,
            "covered_pct":           float,   # 0–100
            "covered_cell_count":    int,
            "underserved_population": float,
            "underserved_pct":       float,
            "underserved_cell_count": int,
            "unknown_population":    float,
            "unknown_cell_count":    int,
            "eligible_population":   float,   # pop > 0 cells only
            "eligible_cell_count":   int,
            "total_cell_count":      int,
            "threshold_minutes":     int,
        }
    """
    if threshold not in ALLOWED_THRESHOLDS:
        raise ValueError(f"threshold must be one of {sorted(ALLOWED_THRESHOLDS)}")

    results = _load_results(run_id)

    # Eligible denominator: cells with population_count > 0
    eligible_pop = sum(
        r.grid_cell.population_count
        for r in results
        if r.grid_cell.population_count > 0
    )
    eligible_cell_count = sum(
        1 for r in results if r.grid_cell.population_count > 0
    )

    summary: dict[str, dict[str, Any]] = {}
    for cat in categories:
        covered_pop = 0.0
        covered_cells = 0
        underserved_pop = 0.0
        underserved_cells = 0
        unknown_pop = 0.0
        unknown_cells = 0

        for r in results:
            pop = r.grid_cell.population_count
            cat_data = (r.category_results or {}).get(cat)

            if cat_data is None:
                # Category not present in this result – treat as unknown
                unknown_pop += pop
                unknown_cells += 1
            elif _is_covered(cat_data, threshold):
                covered_pop += pop
                covered_cells += 1
            else:
                underserved_pop += pop
                underserved_cells += 1

        denom = eligible_pop if eligible_pop > 0 else 1.0
        summary[cat] = {
            "covered_population": round(covered_pop, 2),
            "covered_pct": round(covered_pop / denom * 100, 2),
            "covered_cell_count": covered_cells,
            "underserved_population": round(underserved_pop, 2),
            "underserved_pct": round(underserved_pop / denom * 100, 2),
            "underserved_cell_count": underserved_cells,
            "unknown_population": round(unknown_pop, 2),
            "unknown_cell_count": unknown_cells,
            "eligible_population": round(eligible_pop, 2),
            "eligible_cell_count": eligible_cell_count,
            "total_cell_count": len(results),
            "threshold_minutes": threshold,
        }

    return summary


def compute_marginal_bands(
    run_id: int,
    categories: list[str],
) -> dict[str, dict[str, Any]]:
    """Mutually exclusive marginal time-band population shares per category.

    Bands (minutes): 0–5, >5–10, >10–15, >15 / unrouted.
    Zero-pop cells contribute 0 to population; they are counted in cell tallies.
    Double-counting is impossible because bands are mutually exclusive.

    Returns::

        {
            category: {
                "0_5":   {"population": float, "pct": float, "cell_count": int},
                "5_10":  {...},
                "10_15": {...},
                "gt_15": {...},   # includes beyond_threshold and unknown
            }
        }
    """
    results = _load_results(run_id)
    eligible_pop = sum(
        r.grid_cell.population_count for r in results if r.grid_cell.population_count > 0
    )
    denom = eligible_pop if eligible_pop > 0 else 1.0

    bands: dict[str, dict[str, Any]] = {}
    for cat in categories:
        b: dict[str, dict[str, Any]] = {
            "0_5": {"population": 0.0, "cell_count": 0},
            "5_10": {"population": 0.0, "cell_count": 0},
            "10_15": {"population": 0.0, "cell_count": 0},
            "gt_15": {"population": 0.0, "cell_count": 0},
        }

        for r in results:
            pop = r.grid_cell.population_count
            cat_data = (r.category_results or {}).get(cat)

            if cat_data is None or cat_data.get("status") == "beyond_threshold":
                b["gt_15"]["population"] += pop
                b["gt_15"]["cell_count"] += 1
                continue

            minutes = cat_data.get("min_duration_minutes")
            if minutes is None:
                b["gt_15"]["population"] += pop
                b["gt_15"]["cell_count"] += 1
            elif float(minutes) <= 5:
                b["0_5"]["population"] += pop
                b["0_5"]["cell_count"] += 1
            elif float(minutes) <= 10:
                b["5_10"]["population"] += pop
                b["5_10"]["cell_count"] += 1
            elif float(minutes) <= 15:
                b["10_15"]["population"] += pop
                b["10_15"]["cell_count"] += 1
            else:
                b["gt_15"]["population"] += pop
                b["gt_15"]["cell_count"] += 1

        for key in b:
            pop_val = b[key]["population"]
            b[key]["population"] = round(pop_val, 2)
            b[key]["pct"] = round(pop_val / denom * 100, 2)

        bands[cat] = b

    return bands


def compute_cell_deprivation(
    run_id: int,
    threshold: int,
    categories: list[str],
    weights: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Per-cell deprivation data, sorted by gap_count DESC then grid_key ASC.

    weighted_score = sum(w_i * is_underserved_i) / sum(w_i over included cats)

    Each entry::

        {
            "grid_cell_id":        int,
            "grid_key":            str,
            "population_count":    float,
            "gap_count":           int,       # number of underserved categories
            "weighted_score":      float,     # 0.0 – 1.0
            "category_statuses":   {cat: {"status": str, "min_duration_minutes": float|None}},
            "geometry_centroid":   [lon, lat] | None,
        }
    """
    if threshold not in ALLOWED_THRESHOLDS:
        raise ValueError(f"threshold must be one of {sorted(ALLOWED_THRESHOLDS)}")

    effective_weights = {cat: (weights or {}).get(cat, 1.0) for cat in categories}
    total_weight = sum(effective_weights.values())
    if total_weight == 0:
        total_weight = 1.0  # guard against all-zero weights

    results = _load_results(run_id)
    rows: list[dict[str, Any]] = []

    for r in results:
        pop = r.grid_cell.population_count
        cat_results = r.category_results or {}

        gap_count = 0
        weighted_sum = 0.0
        cat_statuses: dict[str, dict[str, Any]] = {}

        for cat in categories:
            cd = cat_results.get(cat)
            if cd is None:
                is_underserved = True  # unknown → treat as underserved for safety
                cat_statuses[cat] = {"status": "unknown", "min_duration_minutes": None}
            elif not _is_covered(cd, threshold):
                is_underserved = True
                cat_statuses[cat] = {
                    "status": cd.get("status", "beyond_threshold"),
                    "min_duration_minutes": cd.get("min_duration_minutes"),
                }
            else:
                is_underserved = False
                cat_statuses[cat] = {
                    "status": cd.get("status", "reachable"),
                    "min_duration_minutes": cd.get("min_duration_minutes"),
                }

            if is_underserved:
                gap_count += 1
                weighted_sum += effective_weights[cat]

        weighted_score = round(weighted_sum / total_weight, 4)

        rows.append(
            {
                "grid_cell_id": r.grid_cell.pk,
                "grid_key": r.grid_cell.grid_key,
                "population_count": round(pop, 2),
                "gap_count": gap_count,
                "weighted_score": weighted_score,
                "category_statuses": cat_statuses,
                "geometry_centroid": _cell_centroid(r),
            }
        )

    # Stable sort: gap_count DESC, then grid_key ASC
    rows.sort(key=lambda x: (-x["gap_count"], x["grid_key"]))
    return rows


def compute_study_area_summary(
    run_id: int,
    threshold: int,
    categories: list[str],
) -> dict[str, Any]:
    """High-level gap summary for the study area.

    Returns::

        {
            "run_id":               int,
            "threshold_minutes":    int,
            "categories_analyzed":  list[str],
            "total_cell_count":     int,
            "eligible_population":  float,
            "multi_gap_distribution": {
                "0_gaps": {"cell_count": int, "population": float},
                "1_gaps": {...},
                ...
            },
            "worst_category":       str | None,   # highest underserved_pct
            "worst_category_underserved_pct": float | None,
            "population_weighted_medians": {cat: float | None},  # minutes
        }
    """
    if threshold not in ALLOWED_THRESHOLDS:
        raise ValueError(f"threshold must be one of {sorted(ALLOWED_THRESHOLDS)}")

    results = _load_results(run_id)
    eligible_pop = sum(
        r.grid_cell.population_count for r in results if r.grid_cell.population_count > 0
    )

    # Multi-gap distribution
    gap_dist: dict[str, dict[str, Any]] = {}
    for n in range(len(categories) + 1):
        gap_dist[f"{n}_gaps"] = {"cell_count": 0, "population": 0.0}

    # Population-weighted median pairs per category
    pw_pairs: dict[str, list[tuple[float, float]]] = {cat: [] for cat in categories}

    # Category underserved accumulator
    underserved_pop: dict[str, float] = {cat: 0.0 for cat in categories}

    for r in results:
        pop = r.grid_cell.population_count
        cat_results = r.category_results or {}

        gap_count = 0
        for cat in categories:
            cd = cat_results.get(cat)
            if cd is None or not _is_covered(cd, threshold):
                gap_count += 1
                underserved_pop[cat] = underserved_pop.get(cat, 0.0) + pop
            else:
                # Collect travel time for population-weighted median
                mins = cd.get("min_duration_minutes")
                if mins is not None:
                    pw_pairs[cat].append((float(mins), pop))

        key = f"{gap_count}_gaps"
        gap_dist[key]["cell_count"] += 1
        gap_dist[key]["population"] = round(gap_dist[key]["population"] + pop, 2)

    # Worst category by underserved_pct
    denom = eligible_pop if eligible_pop > 0 else 1.0
    worst_cat: str | None = None
    worst_pct: float | None = None
    if categories:
        worst_cat = max(categories, key=lambda c: underserved_pop.get(c, 0.0))
        worst_pct = round(underserved_pop[worst_cat] / denom * 100, 2)

    # Population-weighted medians
    pw_medians = {
        cat: _pop_weighted_percentile(pw_pairs[cat], 0.5)
        for cat in categories
    }

    return {
        "run_id": run_id,
        "threshold_minutes": threshold,
        "categories_analyzed": categories,
        "total_cell_count": len(results),
        "eligible_population": round(eligible_pop, 2),
        "multi_gap_distribution": gap_dist,
        "worst_category": worst_cat,
        "worst_category_underserved_pct": worst_pct,
        "population_weighted_medians": pw_medians,
    }


def validate_gap_request(
    run: AnalysisRun,
    threshold: int | None,
    categories: list[str] | None,
) -> tuple[int, list[str], str | None]:
    """Validate and normalize threshold + categories for a gap request.

    Returns (threshold, categories, error_message).
    If error_message is not None the caller should return a 400 response.
    """
    # Threshold
    try:
        t = int(threshold) if threshold is not None else 15
    except (TypeError, ValueError):
        return 15, [], "threshold must be an integer (5, 10, or 15)"
    if t not in ALLOWED_THRESHOLDS:
        return t, [], f"threshold must be one of {sorted(ALLOWED_THRESHOLDS)}"

    # Categories
    available = set((run.summary_metrics or {}).get("categories", {}).keys())
    if not available:
        # Fallback: infer from first result row
        first = CellAccessibilityResult.objects.filter(run=run).first()
        if first and first.category_results:
            available = set(first.category_results.keys())

    if categories:
        bad = [c for c in categories if c not in ALLOWED_CATEGORIES]
        if bad:
            return t, [], f"unknown categories: {bad!r}"
        missing = [c for c in categories if c not in available]
        if missing:
            return t, [], f"categories not in this run: {missing!r}"
        cats = categories
    else:
        # Default to all available categories
        cats = sorted(available & ALLOWED_CATEGORIES)

    if not cats:
        return t, [], "no valid categories found for this run"

    return t, cats, None
