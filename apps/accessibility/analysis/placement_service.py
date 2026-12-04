"""Placement scenario orchestration service for GeoPulse Phase 2D.

This module bridges the pure optimisation functions in
``apps.accessibility.analysis.placement`` with the ORM (models),
Valhalla routing client, and Django validation layer.

Responsibilities
----------------
1. Load baseline ``CellAccessibilityResult`` records for the run + category.
2. Validate candidate coordinates against the StudyArea boundary.
3. Chunk origins × candidates into 50×50 Valhalla matrix requests.
4. Persist the scenario, candidates, and selection records in a transaction.
5. Return a ``PlacementResult`` dataclass for the API/view layer.

Design decisions
----------------
* Does NOT modify or re-score existing AnalysisRun, GridCell, or
  CellAccessibilityResult records (spec requirement).
* Null/unroutable travel times are preserved as None throughout.
* Synchronous execution only; raises PlacementTooLargeError if the
  number of eligible cells exceeds SYNC_CELL_LIMIT (2 000).
* The raw O × D matrix is never stored; only the scenario summary,
  selected sites, and per-cell outcomes are persisted.
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.accessibility.analysis.placement import (
    ALLOWED_THRESHOLDS,
    MAX_CANDIDATES,
    MAX_K,
    MIN_K,
    PLACEMENT_CATEGORIES,
    SYNC_CELL_LIMIT,
    CandidateSite,
    PlacementResult,
    assemble_result,
    build_cell_baselines,
    build_coverage_sets,
    compute_cell_outcomes,
    greedy_maximum_coverage,
)
from apps.accessibility.models import (
    AnalysisRun,
    CellAccessibilityResult,
    FacilityPlacementCandidate,
    FacilityPlacementScenario,
    FacilityPlacementSelection,
)
from apps.geography.routing import (
    MatrixResult,
    ValhallaError,
    pedestrian_matrix,
)

logger = logging.getLogger(__name__)

MATRIX_BATCH_SIZE = 50  # Valhalla hard limit per request


class PlacementError(Exception):
    """Base class for placement service errors."""


class PlacementValidationError(PlacementError):
    """Input validation failed before routing."""

    def __init__(self, message: str, errors: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or {}


class PlacementTooLargeError(PlacementError):
    """Study area exceeds synchronous execution limit."""


class PlacementRoutingError(PlacementError):
    """Valhalla routing failed for all candidates."""


# ---------------------------------------------------------------------------
# Matrix helpers
# ---------------------------------------------------------------------------


def _chunked_matrix(
    origins: list[tuple[float, float]],
    destinations: list[tuple[float, float]],
    batch_size: int = MATRIX_BATCH_SIZE,
    base_url: str | None = None,
    timeout: float = 60.0,
) -> list[list[float | None]]:
    """Request a full O × D matrix via chunked 50×50 Valhalla requests.

    Returns ``durations_seconds[i][j]`` or None for unreachable pairs.
    Raises ValhallaError subclasses on routing failures.

    The matrix is returned in seconds (not minutes) to match the internal
    Valhalla contract; callers convert to minutes when needed.
    """
    n_orig = len(origins)
    n_dest = len(destinations)

    # Initialise full matrix with None
    full: list[list[float | None]] = [[None] * n_dest for _ in range(n_orig)]

    orig_start = 0
    while orig_start < n_orig:
        orig_end = min(orig_start + batch_size, n_orig)
        orig_chunk = origins[orig_start:orig_end]

        dest_start = 0
        while dest_start < n_dest:
            dest_end = min(dest_start + batch_size, n_dest)
            dest_chunk = destinations[dest_start:dest_end]

            result: MatrixResult = pedestrian_matrix(
                orig_chunk,
                dest_chunk,
                base_url=base_url,
                timeout=timeout,
            )

            for local_i, row in enumerate(result.durations_seconds):
                global_i = orig_start + local_i
                for local_j, val in enumerate(row):
                    global_j = dest_start + local_j
                    full[global_i][global_j] = val

            dest_start = dest_end
        orig_start = orig_end

    return full


# ---------------------------------------------------------------------------
# Candidate validation helpers
# ---------------------------------------------------------------------------


def _validate_candidate_coords(
    raw_coords: list[list[float]],
    study_area: Any,
) -> tuple[list[CandidateSite], list[dict[str, Any]]]:
    """Validate coordinates and return (candidates, diagnostics).

    ``status`` is ``"valid"`` or ``"invalid"`` at this stage; routing
    may later mark some as ``"unroutable"``.
    """
    from django.contrib.gis.geos import Point

    candidates: list[CandidateSite] = []
    diagnostics: list[dict[str, Any]] = []

    boundary = getattr(study_area, "boundary", None) if study_area else None

    for idx, item in enumerate(raw_coords):
        lon, lat = float(item[0]), float(item[1])
        reason: str | None = None

        # WGS-84 range (forms already checked this, but be defensive)
        if not math.isfinite(lon) or not math.isfinite(lat):
            reason = f"Non-finite coordinate ({lon}, {lat})."
        elif not (-180.0 <= lon <= 180.0) or not (-90.0 <= lat <= 90.0):
            reason = f"Coordinate ({lon}, {lat}) out of WGS-84 range."
        elif boundary is not None:
            pt = Point(lon, lat, srid=4326)
            if not boundary.contains(pt):
                reason = (
                    f"Coordinate ({lon}, {lat}) lies outside the study area boundary. "
                    "Geospatial eligibility does not imply land availability, "
                    "ownership, zoning, planning permission or construction feasibility."
                )

        status = "invalid" if reason else "valid"
        c = CandidateSite(
            candidate_id=idx,
            lon=lon,
            lat=lat,
            status=status,
            rejection_reason=reason,
        )
        candidates.append(c)
        diagnostics.append(
            {
                "candidate_id": idx,
                "lon": lon,
                "lat": lat,
                "status": status,
                "rejection_reason": reason,
            }
        )

    return candidates, diagnostics


# ---------------------------------------------------------------------------
# Main service entry point
# ---------------------------------------------------------------------------


def run_placement_scenario(
    *,
    baseline_run: AnalysisRun,
    category: str,
    threshold_minutes: int,
    k_facilities: int,
    candidate_coords: list[list[float]],
    valhalla_base_url: str | None = None,
    valhalla_timeout: float = 60.0,
    owner: Any = None,
) -> tuple[FacilityPlacementScenario, PlacementResult]:
    """Validate inputs, run routing, run greedy selection, persist and return.

    Parameters
    ----------
    baseline_run:
        A completed ``AnalysisRun``.
    category:
        One of the placement categories (not transit).
    threshold_minutes:
        Walking threshold (5, 10, or 15).
    k_facilities:
        Maximum number of sites to select (1–5).
    candidate_coords:
        List of [lon, lat] pairs from the user (2–25 items).
    valhalla_base_url:
        Override for the Valhalla service URL.
    valhalla_timeout:
        HTTP timeout for each matrix request.

    Returns
    -------
    (FacilityPlacementScenario, PlacementResult)

    Raises
    ------
    PlacementValidationError:
        Any input validation failure.
    PlacementTooLargeError:
        Too many eligible cells for synchronous execution.
    PlacementRoutingError:
        Valhalla returned no usable results.
    """

    # --- Input validation ---
    if baseline_run.status != AnalysisRun.Status.SUCCEEDED:
        raise PlacementValidationError(
            f"Baseline AnalysisRun #{baseline_run.pk} has status "
            f"'{baseline_run.status}'; must be 'succeeded'."
        )
    if category not in PLACEMENT_CATEGORIES:
        raise PlacementValidationError(
            f"Category '{category}' is not supported for facility placement. "
            f"Allowed: {sorted(PLACEMENT_CATEGORIES)}. Transit is excluded."
        )
    if threshold_minutes not in ALLOWED_THRESHOLDS:
        raise PlacementValidationError(
            f"threshold_minutes must be one of {sorted(ALLOWED_THRESHOLDS)}."
        )
    if not (MIN_K <= k_facilities <= MAX_K):
        raise PlacementValidationError(
            f"k_facilities must be between {MIN_K} and {MAX_K}; got {k_facilities}."
        )
    if not (2 <= len(candidate_coords) <= MAX_CANDIDATES):
        raise PlacementValidationError(
            f"Must supply 2–{MAX_CANDIDATES} candidate points; "
            f"got {len(candidate_coords)}."
        )

    study_area = baseline_run.study_area

    # --- Validate coordinate containment ---
    all_candidates, routing_diagnostics = _validate_candidate_coords(
        candidate_coords, study_area
    )
    valid_candidates = [c for c in all_candidates if c.status == "valid"]
    if not valid_candidates:
        raise PlacementValidationError(
            "All candidate points were rejected during pre-routing validation. "
            "Ensure candidates lie within the study area boundary."
        )

    # --- Load baseline cell results ---
    cell_results = list(
        CellAccessibilityResult.objects.filter(run=baseline_run)
        .select_related("grid_cell")
        .order_by("grid_cell__grid_key")
    )
    if not cell_results:
        raise PlacementValidationError(
            f"AnalysisRun #{baseline_run.pk} has no CellAccessibilityResult records. "
            "Cannot compute baseline coverage."
        )

    if len(cell_results) > SYNC_CELL_LIMIT:
        raise PlacementTooLargeError(
            f"Study area has {len(cell_results)} cells, which exceeds the "
            f"synchronous execution limit of {SYNC_CELL_LIMIT}. "
            "Large scenarios require background processing (not yet implemented)."
        )

    # --- Build baselines ---
    baselines = build_cell_baselines(cell_results, category, threshold_minutes)

    # --- Persist scenario record (pending) ---
    fingerprint = FacilityPlacementScenario.compute_fingerprint(
        category, threshold_minutes, k_facilities,
        [(c.lon, c.lat) for c in all_candidates]
    )

    with transaction.atomic():
        scenario = FacilityPlacementScenario.objects.create(
            baseline_run=baseline_run,
            owner=owner,
            category=category,
            threshold_minutes=threshold_minutes,
            k_facilities=k_facilities,
            input_fingerprint=fingerprint,
            status=FacilityPlacementScenario.Status.RUNNING,
        )

        # Persist all candidate records
        db_candidates: list[FacilityPlacementCandidate] = []
        for c in all_candidates:
            from django.contrib.gis.geos import Point as GEOSPoint
            db_cand = FacilityPlacementCandidate.objects.create(
                scenario=scenario,
                candidate_index=c.candidate_id,
                submitted_point=GEOSPoint(c.lon, c.lat, srid=4326),
                status=c.status,
                rejection_reason=c.rejection_reason or "",
            )
            db_candidates.append(db_cand)

    # --- Valhalla matrix routing for valid candidates ---
    origins = [(b.centroid_lon, b.centroid_lat) for b in baselines]
    destinations = [(c.lon, c.lat) for c in valid_candidates]

    try:
        raw_seconds = _chunked_matrix(
            origins, destinations,
            base_url=valhalla_base_url,
            timeout=valhalla_timeout,
        )
    except ValhallaError as exc:
        logger.error("Valhalla routing failed for scenario %s: %s", scenario.pk, exc)
        with transaction.atomic():
            scenario.status = FacilityPlacementScenario.Status.FAILED
            scenario.error_message = str(exc)
            scenario.completed_at = timezone.now()
            scenario.save(update_fields=["status", "error_message", "completed_at"])
        raise PlacementRoutingError(str(exc)) from exc

    # Convert seconds → minutes (preserve None)
    travel_minutes: list[list[float | None]] = [
        [s / 60.0 if s is not None else None for s in row]
        for row in raw_seconds
    ]

    # Mark candidates with no routable cells as "unroutable"
    for col_idx, cand in enumerate(valid_candidates):
        col_times = [travel_minutes[row_idx][col_idx] for row_idx in range(len(baselines))]
        if all(t is None for t in col_times):
            cand.status = "unroutable"
            cand.rejection_reason = "No routable connection to any population cell origin."
            routing_diagnostics[cand.candidate_id]["status"] = "unroutable"
            routing_diagnostics[cand.candidate_id]["rejection_reason"] = cand.rejection_reason
            # Update DB record
            with transaction.atomic():
                db_candidates[cand.candidate_id].status = FacilityPlacementCandidate.SiteStatus.UNROUTABLE
                db_candidates[cand.candidate_id].rejection_reason = cand.rejection_reason or ""
                db_candidates[cand.candidate_id].routing_diagnostics = {
                    "note": "No routable path from any cell centroid to this candidate."
                }
                db_candidates[cand.candidate_id].save(
                    update_fields=["status", "rejection_reason", "routing_diagnostics"]
                )

    routable_candidates = [c for c in valid_candidates if c.status == "valid"]

    # Build valid-only sub-matrix for optimisation
    # valid_candidates is indexed as the column dimension of travel_minutes
    # routable_candidates are a subset; rebuild column indices
    routable_col_indices = [
        idx for idx, c in enumerate(valid_candidates) if c.status == "valid"
    ]
    routable_travel_minutes: list[list[float | None]] = [
        [travel_minutes[row_idx][col] for col in routable_col_indices]
        for row_idx in range(len(baselines))
    ]

    # --- Greedy optimisation ---
    if routable_candidates:
        coverage_sets = build_coverage_sets(
            baselines, routable_candidates, routable_travel_minutes, threshold_minutes
        )
        selections = greedy_maximum_coverage(
            baselines, routable_candidates, coverage_sets,
            routable_travel_minutes, k_facilities
        )
        cell_outcomes = compute_cell_outcomes(
            baselines, routable_candidates, routable_travel_minutes,
            selections, threshold_minutes
        )
    else:
        logger.warning(
            "Scenario %s: no routable candidates remain after Valhalla routing.",
            scenario.pk,
        )
        selections = []
        cell_outcomes = compute_cell_outcomes(
            baselines, [], [], [], threshold_minutes
        )

    # --- Assemble result ---
    result = assemble_result(
        category=category,
        threshold=threshold_minutes,
        k_requested=k_facilities,
        all_candidates=all_candidates,
        valid_candidates=valid_candidates,
        baselines=baselines,
        selections=selections,
        cell_outcomes=cell_outcomes,
        routing_diagnostics=routing_diagnostics,
    )

    # --- Persist selections and final scenario state ---
    with transaction.atomic():
        for sel in selections:
            # Find the DB candidate for this selection
            db_cand = db_candidates[sel.candidate_id]
            cell_outcomes_data = (
                [asdict(co) for co in cell_outcomes] if sel.selection_order == 1 else []
            )
            FacilityPlacementSelection.objects.create(
                scenario=scenario,
                candidate=db_cand,
                selection_order=sel.selection_order,
                marginal_population=sel.marginal_population,
                cumulative_population=sel.cumulative_population,
                newly_covered_cell_ids=sel.newly_covered_cell_ids,
                cell_outcomes=cell_outcomes_data,
            )

        # Build summary dict (scalar fields only)
        summary = {
            "category": result.category,
            "threshold_minutes": result.threshold_minutes,
            "k_requested": result.k_requested,
            "k_selected": result.k_selected,
            "total_population": result.total_population,
            "baseline_covered_population": result.baseline_covered_population,
            "baseline_underserved_population": result.baseline_underserved_population,
            "baseline_unknown_population": result.baseline_unknown_population,
            "assessed_population": result.assessed_population,
            "assessed_coverage_pct": result.assessed_coverage_pct,
            "total_coverage_pct": result.total_coverage_pct,
            "additional_population": result.additional_population,
            "scenario_covered_population": result.scenario_covered_population,
            "scenario_coverage_pct": result.scenario_coverage_pct,
            "candidates_submitted": result.candidates_submitted,
            "candidates_valid": result.candidates_valid,
            "candidates_invalid": result.candidates_invalid,
            "candidates_unroutable": result.candidates_unroutable,
            "candidates_selected": result.candidates_selected,
            "candidates_evaluated": result.candidates_evaluated,
            "algorithm": result.algorithm,
            "methodology_note": result.methodology_note,
        }

        scenario.status = FacilityPlacementScenario.Status.SUCCEEDED
        scenario.summary = summary
        scenario.completed_at = timezone.now()
        scenario.save(update_fields=["status", "summary", "completed_at"])

    return scenario, result
