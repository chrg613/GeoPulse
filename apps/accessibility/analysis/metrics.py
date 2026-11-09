"""Mathematical and statistical metrics for population-weighted accessibility analysis.

Formulas & Semantics:
---------------------
1. Eligible population:
   Denominator = sum of population_count for cells within the study area having
   population_count > 0.0. (Area-weighted allocation already occurred at ingest).

2. Cumulative coverage:
   For threshold t in [5, 10, 15] min:
   covered_pop(c, t) = sum(pop_i for cells i where min_travel_time(i, c) <= t * 60)
   coverage_pct = 100.0 * covered_pop / eligible_pop.
   Guaranteed nesting: covered_pop(c, 5) <= covered_pop(c, 10) <= covered_pop(c, 15) <= eligible_pop.

3. Marginal time bands (disjoint partitioning):
   - 0–5 min:        t <= 300s
   - >5–10 min:      300s < t <= 600s
   - >10–15 min:     600s < t <= 900s
   - >15 / unrouted: t > 900s or unreachable
   Sum of all 4 marginal bands equals eligible_pop (within floating point precision).

4. Composite score:
   For cell i, threshold t:
   score(i, t) = 100 * sum(w_c * I(time(i, c) <= t * 60) for calculable c) / sum(w_c for calculable c)
   If no calculable categories exist, score is None.

5. Weighted Gini coefficient & quantiles:
   Computed only on cells with population > 0 and a calculable score.
"""

from __future__ import annotations

import math
from typing import Any


def calculate_weighted_quantiles(
    values_and_weights: list[tuple[float, float]],
    quantiles: list[float] | None = None,
) -> dict[str, float | None]:
    """
    Compute population-weighted quantiles from (value, weight) pairs.

    Returns dict mapping 'p10', 'p50', 'p90' to values.
    """
    if quantiles is None:
        quantiles = [0.10, 0.50, 0.90]

    valid = [(float(v), float(w)) for v, w in values_and_weights if w > 0.0 and math.isfinite(v)]
    if not valid:
        return {f"p{int(q*100)}": None for q in quantiles}

    # Sort ascending by value
    valid.sort(key=lambda item: item[0])

    total_weight = sum(w for _, w in valid)
    if total_weight <= 0.0:
        return {f"p{int(q*100)}": None for q in quantiles}

    results: dict[str, float | None] = {}
    for q in quantiles:
        target_weight = q * total_weight
        accumulated = 0.0
        val_at_q = valid[-1][0]
        for v, w in valid:
            accumulated += w
            if accumulated >= target_weight:
                val_at_q = v
                break
        results[f"p{int(q*100)}"] = round(val_at_q, 2)

    return results


def calculate_population_weighted_gini(
    values_and_weights: list[tuple[float, float]],
) -> float | None:
    """
    Compute the population-weighted Gini coefficient of inequality.

    Formula:
      G = 1 - sum_{k=1}^n (p_k - p_{k-1}) * (L_k + L_{k-1})
    where p_k is cumulative population share and L_k is cumulative score share.
    """
    valid = [(float(v), float(w)) for v, w in values_and_weights if w > 0.0 and math.isfinite(v)]
    if len(valid) < 2:
        return 0.0 if valid else None

    # Sort ascending by value
    valid.sort(key=lambda item: item[0])

    total_weight = sum(w for _, w in valid)
    total_score_mass = sum(v * w for v, w in valid)

    if total_weight <= 0.0:
        return None
    if total_score_mass <= 0.0:
        # If all scores are 0, inequality is zero
        return 0.0

    p_prev = 0.0
    l_prev = 0.0
    accumulated_w = 0.0
    accumulated_lw = 0.0
    gini_sum = 0.0

    for v, w in valid:
        accumulated_w += w
        accumulated_lw += v * w

        p_curr = accumulated_w / total_weight
        l_curr = accumulated_lw / total_score_mass

        gini_sum += (p_curr - p_prev) * (l_curr + l_prev)

        p_prev = p_curr
        l_prev = l_curr

    gini = 1.0 - gini_sum
    # Numerical safety clamp to [0.0, 1.0]
    return round(max(0.0, min(1.0, gini)), 4)


def calculate_cell_composite_score(
    category_times: dict[str, float | None],
    weights: dict[str, float],
    threshold_minutes: int,
    calculable_categories: set[str],
) -> float | None:
    """
    Compute cell composite access score for a given threshold.

    cell_score = 100 * sum(w_c * I(t_c <= threshold)) / sum(w_c)
    over all calculable categories.
    """
    if not calculable_categories:
        return None

    threshold_seconds = threshold_minutes * 60.0
    numerator = 0.0
    denominator = 0.0

    for cat in calculable_categories:
        w = weights.get(cat, 1.0)
        if w < 0:
            continue
        denominator += w
        t = category_times.get(cat)
        if t is not None and t <= threshold_seconds:
            numerator += w

    if denominator <= 0.0:
        return None

    score = 100.0 * (numerator / denominator)
    return round(score, 2)


def calculate_category_metrics(
    cell_data: list[dict[str, Any]],
    category: str,
    thresholds_minutes: list[int],
    eligible_population: float,
) -> dict[str, Any]:
    """
    Calculate cumulative coverage, marginal bands, and travel-time quantiles for one category.

    Parameters:
    - cell_data: list of dicts with keys 'population', 'time_seconds', 'status'.
    - category: category name.
    - thresholds_minutes: list of thresholds, e.g. [5, 10, 15].
    - eligible_population: total population of cells with population > 0.
    """
    sorted_thresholds = sorted(thresholds_minutes)

    # 1. Cumulative coverage
    cumulative_coverage = {}
    for t in sorted_thresholds:
        t_sec = t * 60.0
        covered_pop = sum(
            c["population"]
            for c in cell_data
            if c["population"] > 0 and c.get("time_seconds") is not None and c["time_seconds"] <= t_sec
        )
        pct = (covered_pop / eligible_population * 100.0) if eligible_population > 0 else 0.0
        cumulative_coverage[str(t)] = {
            "threshold_minutes": t,
            "covered_population": round(covered_pop, 1),
            "coverage_pct": round(pct, 2),
        }

    # 2. Non-overlapping marginal bands
    # Band 1: <= threshold[0] (e.g. <= 5 min)
    # Band 2: threshold[0] < t <= threshold[1] (e.g. 5-10 min)
    # Band 3: threshold[1] < t <= threshold[2] (e.g. 10-15 min)
    # Band 4: > threshold[-1] or unreachable (e.g. > 15 min / unreachable)
    bands = []
    prev_sec = 0.0
    for i, t in enumerate(sorted_thresholds):
        curr_sec = t * 60.0
        band_pop = sum(
            c["population"]
            for c in cell_data
            if c["population"] > 0
            and c.get("time_seconds") is not None
            and prev_sec < c["time_seconds"] <= curr_sec
        )
        pct = (band_pop / eligible_population * 100.0) if eligible_population > 0 else 0.0
        label = f"0–{t}m" if i == 0 else f">{sorted_thresholds[i-1]}–{t}m"
        bands.append({
            "label": label,
            "min_minutes": sorted_thresholds[i-1] if i > 0 else 0,
            "max_minutes": t,
            "population": round(band_pop, 1),
            "percentage": round(pct, 2),
        })
        prev_sec = curr_sec

    # Band > max threshold or unrouted
    max_sec = sorted_thresholds[-1] * 60.0 if sorted_thresholds else 900.0
    unreached_or_beyond_pop = sum(
        c["population"]
        for c in cell_data
        if c["population"] > 0
        and (c.get("time_seconds") is None or c["time_seconds"] > max_sec)
    )
    unreached_pct = (unreached_or_beyond_pop / eligible_population * 100.0) if eligible_population > 0 else 0.0
    bands.append({
        "label": f">{sorted_thresholds[-1]}m or unrouted" if sorted_thresholds else ">15m or unrouted",
        "min_minutes": sorted_thresholds[-1] if sorted_thresholds else 15,
        "max_minutes": None,
        "population": round(unreached_or_beyond_pop, 1),
        "percentage": round(unreached_pct, 2),
    })

    # 3. Travel time quantiles among routed population
    routed_pairs = [
        (c["time_seconds"] / 60.0, c["population"])
        for c in cell_data
        if c["population"] > 0 and c.get("time_seconds") is not None
    ]
    routed_pop = sum(w for _, w in routed_pairs)
    unrouted_pop = eligible_population - routed_pop
    quantiles = calculate_weighted_quantiles(routed_pairs, [0.10, 0.50, 0.90])

    mean_time = (
        round(sum(v * w for v, w in routed_pairs) / routed_pop, 2)
        if routed_pop > 0
        else None
    )

    return {
        "cumulative_coverage": cumulative_coverage,
        "marginal_bands": bands,
        "routed_population": round(routed_pop, 1),
        "unrouted_population": round(unrouted_pop, 1),
        "routed_population_pct": round(routed_pop / eligible_population * 100.0, 2) if eligible_population > 0 else 0.0,
        "travel_time_minutes": {
            "p10": quantiles["p10"],
            "p50_median": quantiles["p50"],
            "p90": quantiles["p90"],
            "mean": mean_time,
        },
    }
