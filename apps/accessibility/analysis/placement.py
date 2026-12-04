"""Facility Placement Scenario engine for GeoPulse Phase 2D.

Pure optimisation and metric functions — no ORM or HTTP handling.

Mathematical model
------------------
Given:
  * A set of population cells, each with population weight ``p_i`` and a
    baseline best walking time ``b_i`` for the chosen category.
  * A walking threshold ``T`` (minutes).
  * A set of candidate hypothetical access locations ``j``, each with a
    travel time ``t_ij`` to cell ``i`` obtained from Valhalla.

Each cell is classified as:
  - **covered**:    valid b_i and b_i <= T
  - **underserved**: valid b_i and b_i > T
  - **unknown**:    missing, null, explicitly unroutable, or otherwise
                   not assessable baseline; excluded from claimed benefit

Greedy maximum-coverage:
  1. Start with no selected sites, empty newly-covered set.
  2. For each remaining candidate j, compute marginal population that j
     would newly cover = sum(p_i for cells i where t_ij <= T and i is
     known-underserved and not already newly covered).
  3. Select candidate with greatest marginal gain (tie-break: stable idx
     order of candidates as supplied by caller).
  4. Add i's covered by j to newly-covered set.
  5. Repeat until K sites selected, candidates exhausted, or best gain=0.

This is a **greedy maximum-coverage heuristic**, not a globally exact
optimum.  The result depends on the candidate pool supplied by the user.

Design decisions
----------------
* Transit category is excluded from facility placement (Phase 2D scope).
* Unknown population is tracked and reported; never counted as benefit.
* Null/unroutable travel times are preserved as None; never coerced to 0.
* All inputs expressed in minutes; internal calculation in minutes.
* Matrix batching is the caller's responsibility; this module receives a
  pre-computed matrix.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

PLACEMENT_CATEGORIES: frozenset[str] = frozenset(
    {"parks", "healthcare", "education", "civic"}
)
# Transit excluded per Phase 2D scope.

ALLOWED_THRESHOLDS: frozenset[int] = frozenset({5, 10, 15})
MAX_CANDIDATES: int = 25
MAX_K: int = 5
MIN_K: int = 1

# Safe maximum for synchronous execution.  Scenarios exceeding this many
# eligible cells require background processing (not yet implemented).
SYNC_CELL_LIMIT: int = 2000


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class CellBaseline:
    """Prepared baseline record for one population cell."""

    cell_id: int
    grid_key: str
    population: float  # may be 0.0 for zero-pop cells
    # None → unknown; float → minutes (may be > threshold or <= threshold)
    baseline_minutes: float | None
    baseline_status: str  # "covered" | "underserved" | "unknown"
    centroid_lon: float
    centroid_lat: float


@dataclass
class CandidateSite:
    """A user-proposed hypothetical access location."""

    candidate_id: int   # stable index (0-based, as supplied)
    lon: float
    lat: float
    # Optional snapped coordinates from Valhalla (if available)
    snapped_lon: float | None = None
    snapped_lat: float | None = None
    snap_distance_m: float | None = None
    status: str = "valid"       # "valid" | "invalid" | "unroutable"
    rejection_reason: str | None = None


@dataclass
class SelectionResult:
    """One selected site with its marginal contribution."""

    candidate_id: int
    selection_order: int   # 1-based
    lon: float
    lat: float
    marginal_population: float   # unique newly covered by this site
    cumulative_population: float
    newly_covered_cell_ids: list[int] = field(default_factory=list)


@dataclass
class CellScenarioOutcome:
    """Before/after coverage result for a single cell."""

    cell_id: int
    grid_key: str
    population: float
    centroid_lon: float
    centroid_lat: float
    baseline_status: str   # "covered" | "underserved" | "unknown"
    scenario_status: str   # "covered" | "newly_covered" | "underserved" | "unknown"
    best_scenario_minutes: float | None  # best across selected candidates, None if unroutable


@dataclass
class PlacementResult:
    """Full output of a placement scenario computation."""

    # Inputs echoed back
    category: str
    threshold_minutes: int
    k_requested: int
    k_selected: int

    # Population bookkeeping
    total_population: float
    baseline_covered_population: float
    baseline_underserved_population: float
    baseline_unknown_population: float
    assessed_population: float   # covered + underserved (not unknown)
    assessed_coverage_pct: float
    total_coverage_pct: float    # (baseline_covered + newly_covered) / total

    # Scenario gains
    additional_population: float  # unique newly covered
    scenario_covered_population: float
    scenario_coverage_pct: float  # scenario_covered / assessed_population

    # Candidate diagnostics
    candidates_submitted: int
    candidates_valid: int
    candidates_invalid: int
    candidates_unroutable: int
    candidates_selected: int
    candidates_evaluated: int    # = valid - unroutable

    # Algorithm disclosure
    algorithm: str = "greedy_maximum_coverage_v1"
    methodology_note: str = (
        "Greedy maximum-coverage heuristic. Result depends on the user-supplied "
        "candidate pool and is not guaranteed to be a globally optimal solution. "
        "Selected sites are hypothetical pedestrian access points; they do not "
        "imply land availability, ownership, zoning approval, planning permission, "
        "environmental suitability, construction feasibility or cost."
    )

    # Per-site breakdown
    selections: list[SelectionResult] = field(default_factory=list)
    # Per-cell outcomes
    cell_outcomes: list[CellScenarioOutcome] = field(default_factory=list)
    # Routing diagnostics (candidate-level)
    routing_diagnostics: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Baseline preparation
# ---------------------------------------------------------------------------


def build_cell_baselines(
    cell_results: list[Any],  # CellAccessibilityResult ORM objects
    category: str,
    threshold: int,
) -> list[CellBaseline]:
    """Classify each cell into covered / underserved / unknown.

    Parameters
    ----------
    cell_results:
        Queryset or list of ``CellAccessibilityResult`` objects with
        ``grid_cell`` pre-fetched.
    category:
        One of ``PLACEMENT_CATEGORIES``.
    threshold:
        Walking threshold in minutes.

    Returns
    -------
    list[CellBaseline]
        One entry per cell.  Order mirrors ``cell_results``.
    """
    if threshold not in ALLOWED_THRESHOLDS:
        raise ValueError(f"threshold must be one of {sorted(ALLOWED_THRESHOLDS)}")
    if category not in PLACEMENT_CATEGORIES:
        raise ValueError(
            f"category must be one of {sorted(PLACEMENT_CATEGORIES)}. "
            f"Transit is excluded from facility placement in Phase 2D."
        )

    baselines: list[CellBaseline] = []
    for r in cell_results:
        gc = r.grid_cell
        pop = gc.population_count
        cat_data = (r.category_results or {}).get(category)

        # Determine baseline_minutes and status
        if cat_data is None:
            baseline_minutes = None
            status = "unknown"
        else:
            mins = cat_data.get("min_duration_minutes")
            status_tag = cat_data.get("status", "")
            if mins is None or status_tag in ("beyond_threshold", "unroutable"):
                if status_tag == "beyond_threshold" and mins is not None:
                    # Valid time exists but exceeds search radius → underserved
                    baseline_minutes = float(mins)
                    status = "underserved"
                else:
                    baseline_minutes = None if mins is None else float(mins)
                    status = "unknown" if mins is None else "underserved"
            else:
                try:
                    baseline_minutes = float(mins)
                except (TypeError, ValueError):
                    baseline_minutes = None
                    status = "unknown"
                else:
                    status = "covered" if baseline_minutes <= threshold else "underserved"

        # Cell centroid
        geom = gc.geometry
        if geom:
            c = geom.centroid
            clon, clat = round(c.x, 6), round(c.y, 6)
        else:
            clon, clat = 0.0, 0.0

        baselines.append(
            CellBaseline(
                cell_id=gc.pk,
                grid_key=gc.grid_key,
                population=float(pop),
                baseline_minutes=baseline_minutes,
                baseline_status=status,
                centroid_lon=clon,
                centroid_lat=clat,
            )
        )
    return baselines


# ---------------------------------------------------------------------------
# Matrix-based coverage
# ---------------------------------------------------------------------------


def build_coverage_sets(
    baselines: list[CellBaseline],
    candidates: list[CandidateSite],
    travel_minutes: list[list[float | None]],
    threshold: int,
) -> dict[int, list[int]]:
    """Pre-compute which cells each candidate newly covers.

    Only cells classified as **underserved** in the baseline can appear in a
    coverage set.  Covered or unknown cells are excluded.

    Parameters
    ----------
    baselines:
        One entry per origin cell (order must match rows of ``travel_minutes``).
    candidates:
        Valid candidate sites only (order must match columns of ``travel_minutes``).
    travel_minutes:
        ``travel_minutes[i][j]`` = walking minutes from cell ``i`` to candidate ``j``,
        or ``None`` if unroutable.  Never coerce None to 0.
    threshold:
        Walking threshold in minutes.

    Returns
    -------
    dict[int, list[int]]
        Maps candidate_id → list of cell_ids (underserved cells reachable within T).
    """
    coverage: dict[int, list[int]] = {}
    for col_idx, cand in enumerate(candidates):
        reachable: list[int] = []
        for row_idx, cell in enumerate(baselines):
            if cell.baseline_status != "underserved":
                continue  # only underserved cells can be newly covered
            t = travel_minutes[row_idx][col_idx]
            if t is None:
                continue  # unroutable → never coerce to 0
            if t <= threshold:
                reachable.append(cell.cell_id)
        coverage[cand.candidate_id] = reachable
    return coverage


# ---------------------------------------------------------------------------
# Greedy optimisation
# ---------------------------------------------------------------------------


def greedy_maximum_coverage(
    baselines: list[CellBaseline],
    candidates: list[CandidateSite],
    coverage_sets: dict[int, list[int]],
    travel_minutes: list[list[float | None]],
    k: int,
) -> list[SelectionResult]:
    """Deterministic greedy maximum-coverage selection.

    Algorithm
    ---------
    1. Build a population map: cell_id → population.
    2. Maintain a "newly covered" set (empty to start).
    3. For each round (up to K):
       a. For each remaining candidate, compute marginal gain =
          sum(population[i] for i in coverage_sets[j] if i not in newly_covered).
       b. Select the candidate with max gain.  Tie-break: lowest candidate_id.
       c. If best gain is 0, stop (no further improvement possible).
       d. Update newly_covered; record selection.

    Parameters
    ----------
    baselines:
        Full list of cell baselines (for population lookup).
    candidates:
        List of *valid* candidate sites.
    coverage_sets:
        Pre-computed coverage per candidate (from ``build_coverage_sets``).
    travel_minutes:
        travel_minutes[row_idx][col_idx] in minutes.  Used to compute
        per-cell best scenario travel time for selected sites.
    k:
        Maximum number of sites to select.

    Returns
    -------
    list[SelectionResult]
        Selected sites in selection order (1-based).
    """
    # Population lookup by cell_id
    pop_by_id: dict[int, float] = {b.cell_id: b.population for b in baselines}
    # Candidate id → column index (for travel_minutes lookup)
    cand_col: dict[int, int] = {c.candidate_id: i for i, c in enumerate(candidates)}

    remaining = list(candidates)  # candidates not yet selected
    newly_covered: set[int] = set()
    selections: list[SelectionResult] = []
    cumulative = 0.0

    for _round in range(k):
        if not remaining:
            break

        best_cand = None
        best_gain = 0.0
        best_new_cells: list[int] = []

        for cand in remaining:
            cov = coverage_sets.get(cand.candidate_id, [])
            marginal_cells = [cid for cid in cov if cid not in newly_covered]
            gain = sum(pop_by_id.get(cid, 0.0) for cid in marginal_cells)
            # Deterministic tie-break: lowest candidate_id
            if gain > best_gain or (
                gain == best_gain and gain > 0
                and (best_cand is None or cand.candidate_id < best_cand.candidate_id)
            ):
                best_gain = gain
                best_cand = cand
                best_new_cells = marginal_cells

        if best_cand is None or best_gain == 0:
            break  # no further improvement

        cumulative = round(cumulative + best_gain, 4)
        newly_covered.update(best_new_cells)

        col_idx = cand_col[best_cand.candidate_id]

        selections.append(
            SelectionResult(
                candidate_id=best_cand.candidate_id,
                selection_order=len(selections) + 1,
                lon=best_cand.lon,
                lat=best_cand.lat,
                marginal_population=round(best_gain, 4),
                cumulative_population=cumulative,
                newly_covered_cell_ids=list(best_new_cells),
            )
        )
        remaining = [c for c in remaining if c.candidate_id != best_cand.candidate_id]

    return selections


# ---------------------------------------------------------------------------
# Cell outcomes
# ---------------------------------------------------------------------------


def compute_cell_outcomes(
    baselines: list[CellBaseline],
    candidates: list[CandidateSite],
    travel_minutes: list[list[float | None]],
    selections: list[SelectionResult],
    threshold: int,
) -> list[CellScenarioOutcome]:
    """Compute before/after outcome for every cell.

    Parameters
    ----------
    baselines:
        Full list of cell baselines (order matches rows of travel_minutes).
    candidates:
        Valid candidate sites list (order matches columns of travel_minutes).
    travel_minutes:
        travel_minutes[row_idx][col_idx] in minutes.
    selections:
        Output of greedy_maximum_coverage.
    threshold:
        Walking threshold in minutes.

    Returns
    -------
    list[CellScenarioOutcome]
    """
    newly_covered_set: set[int] = set()
    for sel in selections:
        newly_covered_set.update(sel.newly_covered_cell_ids)

    selected_col_indices: list[int] = []
    cand_id_to_col = {c.candidate_id: i for i, c in enumerate(candidates)}
    for sel in selections:
        col = cand_id_to_col.get(sel.candidate_id)
        if col is not None:
            selected_col_indices.append(col)

    outcomes: list[CellScenarioOutcome] = []
    for row_idx, cell in enumerate(baselines):
        # Best travel time among selected sites
        best_mins: float | None = None
        for col_idx in selected_col_indices:
            t = travel_minutes[row_idx][col_idx]
            if t is not None:
                if best_mins is None or t < best_mins:
                    best_mins = t

        # Scenario status
        if cell.baseline_status == "unknown":
            scenario_status = "unknown"
        elif cell.baseline_status == "covered":
            scenario_status = "covered"
        elif cell.cell_id in newly_covered_set:
            scenario_status = "newly_covered"
        else:
            scenario_status = "underserved"

        outcomes.append(
            CellScenarioOutcome(
                cell_id=cell.cell_id,
                grid_key=cell.grid_key,
                population=cell.population,
                centroid_lon=cell.centroid_lon,
                centroid_lat=cell.centroid_lat,
                baseline_status=cell.baseline_status,
                scenario_status=scenario_status,
                best_scenario_minutes=round(best_mins, 2) if best_mins is not None else None,
            )
        )
    return outcomes


# ---------------------------------------------------------------------------
# Summary assembly
# ---------------------------------------------------------------------------


def assemble_result(
    category: str,
    threshold: int,
    k_requested: int,
    all_candidates: list[CandidateSite],
    valid_candidates: list[CandidateSite],
    baselines: list[CellBaseline],
    selections: list[SelectionResult],
    cell_outcomes: list[CellScenarioOutcome],
    routing_diagnostics: list[dict[str, Any]],
) -> PlacementResult:
    """Assemble the final PlacementResult from computed parts."""

    total_pop = sum(b.population for b in baselines)
    covered_pop = sum(b.population for b in baselines if b.baseline_status == "covered")
    underserved_pop = sum(b.population for b in baselines if b.baseline_status == "underserved")
    unknown_pop = sum(b.population for b in baselines if b.baseline_status == "unknown")
    assessed_pop = covered_pop + underserved_pop

    additional_pop = sum(s.marginal_population for s in selections)
    scenario_covered = covered_pop + additional_pop

    assessed_coverage_pct = round(covered_pop / assessed_pop * 100, 2) if assessed_pop > 0 else 0.0
    total_coverage_pct = round(scenario_covered / total_pop * 100, 2) if total_pop > 0 else 0.0
    scenario_coverage_pct = round(scenario_covered / assessed_pop * 100, 2) if assessed_pop > 0 else 0.0

    invalid_cands = [c for c in all_candidates if c.status == "invalid"]
    unroutable_cands = [c for c in valid_candidates if c.status == "unroutable"]
    evaluated = len(valid_candidates) - len(unroutable_cands)

    return PlacementResult(
        category=category,
        threshold_minutes=threshold,
        k_requested=k_requested,
        k_selected=len(selections),
        total_population=round(total_pop, 4),
        baseline_covered_population=round(covered_pop, 4),
        baseline_underserved_population=round(underserved_pop, 4),
        baseline_unknown_population=round(unknown_pop, 4),
        assessed_population=round(assessed_pop, 4),
        assessed_coverage_pct=assessed_coverage_pct,
        total_coverage_pct=total_coverage_pct,
        additional_population=round(additional_pop, 4),
        scenario_covered_population=round(scenario_covered, 4),
        scenario_coverage_pct=scenario_coverage_pct,
        candidates_submitted=len(all_candidates),
        candidates_valid=len(valid_candidates),
        candidates_invalid=len(invalid_cands),
        candidates_unroutable=len(unroutable_cands),
        candidates_selected=len(selections),
        candidates_evaluated=evaluated,
        selections=selections,
        cell_outcomes=cell_outcomes,
        routing_diagnostics=routing_diagnostics,
    )
