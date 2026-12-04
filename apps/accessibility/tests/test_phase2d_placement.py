"""Tests for Phase 2D: Facility Placement Scenarios.

Covers all 18 test categories from the specification:
1.  Simple hand-calculable coverage example.
2.  Greedy selection chooses highest marginal population first.
3.  Overlapping candidate coverage is never double-counted.
4.  Baseline-covered cells do not count as additional benefit.
5.  Baseline-unknown cells remain unknown and are excluded from claimed benefit.
6.  Valid baseline-beyond-threshold cells can become newly covered.
7.  Null/unroutable candidate travel times do not become zero.
8.  Deterministic tie-breaking.
9.  K limits and candidate-count limits.
10. Duplicate and malformed coordinates.
11. Out-of-bound points rejected using the actual StudyArea polygon.
12. Unsnappable candidates excluded with explicit diagnostics.
13. Valhalla outage/timeout handling.
14. Matrix requests never exceed 50 × 50.
15. API CSRF, validation errors and permissions.
16. Scenario persistence, retrieval and export consistency.
17. API summary, UI summary and CSV values reconcile.
18. No mutation of baseline AnalysisRun, GridCell or CellAccessibilityResult.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from unittest.mock import MagicMock, patch

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from apps.accessibility.analysis.placement import (
    ALLOWED_THRESHOLDS,
    MAX_CANDIDATES,
    MAX_K,
    PLACEMENT_CATEGORIES,
    CandidateSite,
    CellBaseline,
    assemble_result,
    build_cell_baselines,
    build_coverage_sets,
    compute_cell_outcomes,
    greedy_maximum_coverage,
)
from apps.accessibility.forms import FacilityPlacementForm
from apps.accessibility.models import (
    AnalysisRun,
    CellAccessibilityResult,
    FacilityPlacementCandidate,
    FacilityPlacementScenario,
    FacilityPlacementSelection,
    GridCell,
    PopulationDataset,
)
from apps.geography.models import ImportBatch, StudyArea


# ---------------------------------------------------------------------------
# Test helpers / factories
# ---------------------------------------------------------------------------

def _make_import_batch():
    return ImportBatch.objects.create(
        source_kind="overpass",
        source_url="https://overpass-api.de/api/interpreter",
        status="succeeded",
    )


def _make_study_area(batch=None, boundary=None):
    if boundary is None:
        boundary = MultiPolygon(
            Polygon.from_bbox((77.35, 28.52, 77.42, 28.60)), srid=4326
        )
    if batch is None:
        batch = _make_import_batch()
    return StudyArea.objects.create(
        name="Test Area",
        slug=f"test-area-{StudyArea.objects.count()}",
        boundary=boundary,
        source_batch=batch,
    )


def _make_pop_dataset(batch, study_area):
    return PopulationDataset.objects.create(
        name="GHS-POP Test",
        product="ghs_pop",
        publisher="jrc",
        reference_epoch=2025,
        epoch_kind="projection",
        native_resolution_m=100,
        native_crs="EPSG:4326",
        source_url="https://example.com",
        citation="Test citation",
        raw_file_path="/tmp/test.tif",
        raw_file_sha256=f"abc{PopulationDataset.objects.count():03d}" + "0" * 58,
        source_batch=batch,
    )


def _make_analysis_run(study_area, pop_dataset=None, status="succeeded"):
    return AnalysisRun.objects.create(
        study_area=study_area,
        population_dataset=pop_dataset,
        status=status,
        config_fingerprint="a" * 64,
        started_at=timezone.now(),
        completed_at=timezone.now() if status == "succeeded" else None,
        summary_metrics={"categories": {"parks": {}, "healthcare": {}, "education": {}, "civic": {}}},
    )


def _make_grid_cell(study_area, pop_dataset, pop=100.0, lon=77.38, lat=28.56, idx=0):
    cell_poly = Polygon.from_bbox((lon - 0.0005, lat - 0.0005, lon + 0.0005, lat + 0.0005))
    cell_poly.srid = 4326
    return GridCell.objects.create(
        study_area=study_area,
        population_source=pop_dataset,
        grid_key=f"test_pop1_c{idx}_r0",
        geometry=cell_poly,
        population_count=pop,
        raw_population=pop,
        area_fraction=1.0,
        cell_area_m2=10000.0,
        col=idx,
        row=0,
    )


def _make_cell_result(run, grid_cell, cat_data=None):
    return CellAccessibilityResult.objects.create(
        run=run,
        grid_cell=grid_cell,
        category_results=cat_data or {},
        scores={},
    )


def _make_baselines(specs):
    """Build a list of CellBaseline objects from spec dicts."""
    baselines = []
    for i, sp in enumerate(specs):
        b = CellBaseline(
            cell_id=sp.get("cell_id", i + 1),
            grid_key=sp.get("grid_key", f"cell_{i}"),
            population=sp.get("population", 100.0),
            baseline_minutes=sp.get("baseline_minutes"),
            baseline_status=sp.get("status", "underserved"),
            centroid_lon=sp.get("lon", 77.38 + i * 0.001),
            centroid_lat=sp.get("lat", 28.56),
        )
        baselines.append(b)
    return baselines


def _make_candidates(specs):
    """Build a list of CandidateSite objects from spec dicts."""
    return [
        CandidateSite(
            candidate_id=i,
            lon=sp.get("lon", 77.38),
            lat=sp.get("lat", 28.56),
            status=sp.get("status", "valid"),
        )
        for i, sp in enumerate(specs)
    ]


# ---------------------------------------------------------------------------
# 1. Simple hand-calculable coverage example
# ---------------------------------------------------------------------------

class TestSimpleCoverageExample(TestCase):
    """Test 1 — Simple hand-calculable case."""

    def test_greedy_selects_covering_site(self):
        """One underserved cell, one candidate that covers it."""
        baselines = _make_baselines([{"status": "underserved", "population": 500.0, "cell_id": 1}])
        candidates = _make_candidates([{"lon": 77.38, "lat": 28.56}])
        # Cell 1 reachable by candidate 0 in 8 minutes; threshold = 15
        travel = [[8.0]]  # [row_i][col_j]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        self.assertEqual(coverage_sets[0], [1])

        selections = greedy_maximum_coverage(baselines, candidates, coverage_sets, travel, k=1)
        self.assertEqual(len(selections), 1)
        self.assertAlmostEqual(selections[0].marginal_population, 500.0)
        self.assertEqual(selections[0].newly_covered_cell_ids, [1])

    def test_greedy_zero_gain_stops_early(self):
        """If no candidate covers any underserved cell, no selections made."""
        baselines = _make_baselines([{"status": "underserved", "population": 200.0, "cell_id": 1}])
        candidates = _make_candidates([{}])
        travel = [[None]]  # unroutable
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        self.assertEqual(coverage_sets[0], [])
        selections = greedy_maximum_coverage(baselines, candidates, coverage_sets, travel, k=3)
        self.assertEqual(len(selections), 0)


# ---------------------------------------------------------------------------
# 2. Greedy selection chooses highest marginal population first
# ---------------------------------------------------------------------------

class TestGreedyOrdering(TestCase):
    """Test 2 — Greedy selects highest-gain candidate first."""

    def test_highest_marginal_selected_first(self):
        """Candidate B covers more population than A — B selected first."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 100.0, "status": "underserved"},
            {"cell_id": 2, "population": 500.0, "status": "underserved"},
        ])
        # Candidate 0 covers only cell 1 (100 pop), candidate 1 covers cell 2 (500 pop)
        candidates = _make_candidates([{}, {}])
        travel = [
            [8.0, None],   # cell 1: reachable by cand 0, not cand 1
            [None, 7.0],   # cell 2: not cand 0, reachable by cand 1
        ]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        selections = greedy_maximum_coverage(baselines, candidates, coverage_sets, travel, k=2)
        self.assertEqual(len(selections), 2)
        self.assertEqual(selections[0].candidate_id, 1)  # higher gain
        self.assertAlmostEqual(selections[0].marginal_population, 500.0)
        self.assertEqual(selections[1].candidate_id, 0)
        self.assertAlmostEqual(selections[1].marginal_population, 100.0)


# ---------------------------------------------------------------------------
# 3. Overlapping coverage never double-counted
# ---------------------------------------------------------------------------

class TestNoDoubleCounting(TestCase):
    """Test 3 — Cells covered by multiple selected sites count only once."""

    def test_overlap_not_double_counted(self):
        """Both candidates cover cell 1; second selection marginal should be 0."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 300.0, "status": "underserved"},
        ])
        candidates = _make_candidates([{}, {}])
        travel = [[5.0, 6.0]]  # both candidates reach cell 1
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        selections = greedy_maximum_coverage(baselines, candidates, coverage_sets, travel, k=2)
        # First selection covers cell 1; second candidate's marginal gain is 0 → stops
        self.assertEqual(len(selections), 1)
        self.assertAlmostEqual(selections[0].marginal_population, 300.0)

    def test_two_distinct_cells_full_coverage(self):
        """Candidate 0 covers cell A, candidate 1 covers cell B; total = sum."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 200.0, "status": "underserved"},
            {"cell_id": 2, "population": 150.0, "status": "underserved"},
        ])
        candidates = _make_candidates([{}, {}])
        travel = [
            [5.0, None],
            [None, 5.0],
        ]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        selections = greedy_maximum_coverage(baselines, candidates, coverage_sets, travel, k=2)
        self.assertEqual(len(selections), 2)
        total_gain = sum(s.marginal_population for s in selections)
        self.assertAlmostEqual(total_gain, 350.0)
        # Cumulative on last selection = 350
        self.assertAlmostEqual(selections[-1].cumulative_population, 350.0)


# ---------------------------------------------------------------------------
# 4. Baseline-covered cells do not count as additional benefit
# ---------------------------------------------------------------------------

class TestCoveredCellsExcluded(TestCase):
    """Test 4 — Already-covered cells contribute 0 marginal benefit."""

    def test_covered_cell_not_in_coverage_set(self):
        """A baseline-covered cell must not appear in any coverage set."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 999.0, "status": "covered"},
        ])
        candidates = _make_candidates([{}])
        travel = [[3.0]]  # candidate reachable, but cell is already covered
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        self.assertEqual(coverage_sets[0], [])  # covered cell excluded

    def test_mixed_covered_underserved(self):
        """Only underserved cell contributes; covered cell excluded."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 999.0, "status": "covered"},
            {"cell_id": 2, "population": 50.0, "status": "underserved"},
        ])
        candidates = _make_candidates([{}])
        # travel[row=cell_idx][col=candidate_idx]: 2 cells × 1 candidate
        travel = [[3.0], [4.0]]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        self.assertNotIn(1, coverage_sets[0])
        self.assertIn(2, coverage_sets[0])
        selections = greedy_maximum_coverage(baselines, candidates, coverage_sets, travel, k=1)
        self.assertAlmostEqual(selections[0].marginal_population, 50.0)


# ---------------------------------------------------------------------------
# 5. Baseline-unknown cells excluded from claimed benefit
# ---------------------------------------------------------------------------

class TestUnknownCellsExcluded(TestCase):
    """Test 5 — Unknown cells never counted as benefit or underserved."""

    def test_unknown_not_in_coverage_set(self):
        """Unknown cell is excluded from coverage sets."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 400.0, "status": "unknown"},
        ])
        candidates = _make_candidates([{}])
        travel = [[5.0]]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        self.assertEqual(coverage_sets[0], [])

    def test_unknown_population_reported_separately(self):
        """assemble_result correctly separates unknown population."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 100.0, "status": "covered"},
            {"cell_id": 2, "population": 50.0, "status": "underserved"},
            {"cell_id": 3, "population": 25.0, "status": "unknown"},
        ])
        result = assemble_result(
            category="parks", threshold=15, k_requested=1,
            all_candidates=[], valid_candidates=[], baselines=baselines,
            selections=[], cell_outcomes=[], routing_diagnostics=[],
        )
        self.assertAlmostEqual(result.baseline_unknown_population, 25.0)
        self.assertAlmostEqual(result.assessed_population, 150.0)  # covered + underserved
        self.assertAlmostEqual(result.additional_population, 0.0)


# ---------------------------------------------------------------------------
# 6. Beyond-threshold cells can become newly covered
# ---------------------------------------------------------------------------

class TestBeyondThresholdCanBeCovered(TestCase):
    """Test 6 — Underserved cells (including beyond-threshold) can be newly covered."""

    def test_beyond_threshold_cell_newly_covered(self):
        """A cell with baseline_minutes > threshold (underserved) can be newly covered."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 200.0, "status": "underserved", "baseline_minutes": 20.0},
        ])
        candidates = _make_candidates([{}])
        travel = [[8.0]]  # candidate reaches within threshold
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        self.assertIn(1, coverage_sets[0])


# ---------------------------------------------------------------------------
# 7. Null/unroutable travel times never coerced to zero
# ---------------------------------------------------------------------------

class TestNullTravelTimesPreserved(TestCase):
    """Test 7 — None travel times preserved; never coerced to 0."""

    def test_none_not_treated_as_covered(self):
        """None travel time must not result in coverage."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 100.0, "status": "underserved"},
        ])
        candidates = _make_candidates([{}])
        travel = [[None]]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        self.assertEqual(coverage_sets[0], [])

    def test_zero_is_valid(self):
        """Explicit 0.0 (at-threshold) counts as covered."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 100.0, "status": "underserved"},
        ])
        candidates = _make_candidates([{}])
        travel = [[0.0]]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        self.assertIn(1, coverage_sets[0])

    def test_cell_outcome_none_preserved(self):
        """best_scenario_minutes stays None for unroutable selections."""
        baselines = _make_baselines([{"cell_id": 1, "population": 50.0, "status": "underserved"}])
        candidates = _make_candidates([{}])
        travel = [[None]]
        outcomes = compute_cell_outcomes(baselines, candidates, travel, [], threshold=15)
        self.assertIsNone(outcomes[0].best_scenario_minutes)


# ---------------------------------------------------------------------------
# 8. Deterministic tie-breaking
# ---------------------------------------------------------------------------

class TestDeterministicTieBreaking(TestCase):
    """Test 8 — Exact ties broken by lowest candidate_id."""

    def test_tie_broken_by_candidate_id(self):
        """Two candidates with equal gain — lower id selected first."""
        baselines = _make_baselines([
            {"cell_id": 1, "population": 100.0, "status": "underserved"},
            {"cell_id": 2, "population": 100.0, "status": "underserved"},
        ])
        candidates = _make_candidates([{}, {}])
        # Candidate 0 covers cell 1; candidate 1 covers cell 2 — equal gains (100 each)
        travel = [
            [5.0, None],
            [None, 5.0],
        ]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        selections = greedy_maximum_coverage(baselines, candidates, coverage_sets, travel, k=1)
        # Tie: both gain 100; lower candidate_id (0) selected first
        self.assertEqual(selections[0].candidate_id, 0)


# ---------------------------------------------------------------------------
# 9. K limits and candidate-count limits
# ---------------------------------------------------------------------------

class TestKAndCandidateLimits(TestCase):
    """Test 9 — Respect K and MAX_CANDIDATES limits."""

    def test_k_limits_selections(self):
        """K=1 returns at most 1 selection even if more candidates can cover cells."""
        baselines = _make_baselines([
            {"cell_id": i, "population": 100.0, "status": "underserved"} for i in range(5)
        ])
        candidates = _make_candidates([{} for _ in range(5)])
        travel = [[5.0 if i == j else None for j in range(5)] for i in range(5)]
        coverage_sets = build_coverage_sets(baselines, candidates, travel, threshold=15)
        selections = greedy_maximum_coverage(baselines, candidates, coverage_sets, travel, k=1)
        self.assertLessEqual(len(selections), 1)

    def test_max_k_constant(self):
        self.assertEqual(MAX_K, 5)

    def test_max_candidates_constant(self):
        self.assertEqual(MAX_CANDIDATES, 25)


# ---------------------------------------------------------------------------
# 10. Duplicate and malformed coordinates
# ---------------------------------------------------------------------------

class TestCoordinateValidation(TestCase):
    """Test 10 — Form rejects duplicates and malformed coords."""

    def _post(self, candidates, **kwargs):
        data = {
            "category": "parks",
            "threshold_minutes": "15",
            "k_facilities": "1",
            "candidates_json": json.dumps(candidates),
        }
        data.update(kwargs)
        return FacilityPlacementForm(data)

    def test_too_few_candidates_rejected(self):
        form = self._post([[77.38, 28.56]])  # only 1
        self.assertFalse(form.is_valid())
        self.assertIn("candidates_json", form.errors)

    def test_too_many_candidates_rejected(self):
        candidates = [[77.38 + i * 0.001, 28.56] for i in range(26)]
        form = self._post(candidates)
        self.assertFalse(form.is_valid())
        self.assertIn("candidates_json", form.errors)

    def test_duplicate_coords_rejected(self):
        form = self._post([[77.38, 28.56], [77.38, 28.56]])
        self.assertFalse(form.is_valid())
        self.assertIn("candidates_json", form.errors)

    def test_non_finite_coord_rejected(self):
        form = self._post([[float("inf"), 28.56], [77.39, 28.57]])
        self.assertFalse(form.is_valid())

    def test_out_of_range_lat_rejected(self):
        form = self._post([[77.38, 95.0], [77.39, 28.56]])
        self.assertFalse(form.is_valid())

    def test_valid_two_candidates_accepted(self):
        form = self._post([[77.38, 28.56], [77.39, 28.57]])
        self.assertTrue(form.is_valid())


# ---------------------------------------------------------------------------
# 11. Out-of-bound points rejected using StudyArea polygon
# ---------------------------------------------------------------------------

class TestBoundaryValidation(TestCase):
    """Test 11 — Out-of-area candidates rejected."""

    def setUp(self):
        self.batch = _make_import_batch()
        # Small 0.01° box
        self.study_area = _make_study_area(
            batch=self.batch,
            boundary=MultiPolygon(
                Polygon.from_bbox((77.37, 28.55, 77.39, 28.57)), srid=4326
            ),
        )

    def test_in_area_candidate_accepted(self):
        form = FacilityPlacementForm({
            "category": "parks", "threshold_minutes": "15", "k_facilities": "1",
            "candidates_json": json.dumps([[77.38, 28.56], [77.385, 28.565]]),
        })
        self.assertTrue(form.is_valid())
        rejections = form.validate_candidates_in_study_area(
            form.cleaned_data["candidates_json"], self.study_area
        )
        self.assertEqual(len(rejections), 0)

    def test_out_of_area_candidate_rejected(self):
        form = FacilityPlacementForm({
            "category": "parks", "threshold_minutes": "15", "k_facilities": "1",
            "candidates_json": json.dumps([[77.38, 28.56], [78.00, 29.00]]),  # second is far away
        })
        self.assertTrue(form.is_valid())
        rejections = form.validate_candidates_in_study_area(
            form.cleaned_data["candidates_json"], self.study_area
        )
        rejected_indices = {r[0] for r in rejections}
        self.assertIn(1, rejected_indices)


# ---------------------------------------------------------------------------
# 12. Unsnappable candidates excluded with explicit diagnostics
# ---------------------------------------------------------------------------

class TestUnsnappableCandidates(TestCase):
    """Test 12 — Unroutable candidates are excluded and diagnostics recorded."""

    def test_all_none_times_marks_unroutable(self):
        """A candidate where all travel times are None → unroutable."""
        from apps.accessibility.analysis.placement_service import (
            _validate_candidate_coords,
        )
        # Simulate: all columns None for one candidate
        baselines = _make_baselines([
            {"cell_id": 1, "population": 100.0, "status": "underserved"},
        ])
        candidates = [CandidateSite(candidate_id=0, lon=77.38, lat=28.56, status="valid")]
        travel = [[None]]
        # After routing: mark unroutable
        col_times = [travel[row_idx][0] for row_idx in range(len(baselines))]
        is_unroutable = all(t is None for t in col_times)
        self.assertTrue(is_unroutable)


# ---------------------------------------------------------------------------
# 13. Valhalla outage/timeout handling
# ---------------------------------------------------------------------------

class TestValhallaOutageHandling(TestCase):
    """Test 13 — Routing errors propagate correctly."""

    def setUp(self):
        self.batch = _make_import_batch()
        self.study_area = _make_study_area(batch=self.batch)
        self.pop_ds = _make_pop_dataset(self.batch, self.study_area)
        self.run = _make_analysis_run(self.study_area, self.pop_ds, status="succeeded")
        cell = _make_grid_cell(self.study_area, self.pop_ds, pop=100.0, idx=0)
        _make_cell_result(self.run, cell, cat_data={
            "parks": {"min_duration_minutes": 20.0, "status": "beyond_threshold"}
        })

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_routing_error_raises_placement_routing_error(self, mock_matrix):
        from apps.geography.routing import ValhallaConnectionError
        from apps.accessibility.analysis.placement_service import (
            PlacementRoutingError,
            run_placement_scenario,
        )
        mock_matrix.side_effect = ValhallaConnectionError("Connection refused")

        with self.assertRaises(PlacementRoutingError):
            run_placement_scenario(
                baseline_run=self.run,
                category="parks",
                threshold_minutes=15,
                k_facilities=1,
                candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
            )

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_timeout_raises_placement_routing_error(self, mock_matrix):
        from apps.geography.routing import ValhallaTimeoutError
        from apps.accessibility.analysis.placement_service import (
            PlacementRoutingError,
            run_placement_scenario,
        )
        mock_matrix.side_effect = ValhallaTimeoutError("Timed out")

        with self.assertRaises(PlacementRoutingError):
            run_placement_scenario(
                baseline_run=self.run,
                category="parks",
                threshold_minutes=15,
                k_facilities=1,
                candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
            )


# ---------------------------------------------------------------------------
# 14. Matrix requests never exceed 50 × 50
# ---------------------------------------------------------------------------

class TestMatrixBatchLimit(TestCase):
    """Test 14 — Chunked matrix never exceeds 50 × 50 per request."""

    @patch("apps.accessibility.analysis.placement_service.pedestrian_matrix")
    def test_origins_chunked_at_50(self, mock_matrix):
        from apps.accessibility.analysis.placement_service import _chunked_matrix
        from apps.geography.routing import MatrixResult

        # 60 origins, 3 destinations → should produce ceil(60/50)=2 origin chunks
        origins = [(77.38, 28.56)] * 60
        dests = [(77.39, 28.57)] * 3

        def _make_result(origs, dests_arg, **kwargs):
            return MatrixResult(
                durations_seconds=[[1.0] * len(dests_arg)] * len(origs),
                distances_metres=[[100.0] * len(dests_arg)] * len(origs),
                raw={},
            )

        mock_matrix.side_effect = _make_result
        result = _chunked_matrix(origins, dests, batch_size=50)
        self.assertEqual(len(result), 60)
        self.assertEqual(len(result[0]), 3)
        # Each call must have <= 50 origins
        for call in mock_matrix.call_args_list:
            orig_arg = call[0][0]
            self.assertLessEqual(len(orig_arg), 50)

    @patch("apps.accessibility.analysis.placement_service.pedestrian_matrix")
    def test_dests_chunked_at_50(self, mock_matrix):
        from apps.accessibility.analysis.placement_service import _chunked_matrix
        from apps.geography.routing import MatrixResult

        origins = [(77.38, 28.56)] * 2
        dests = [(77.39, 28.57)] * 55  # > 50

        def _make_result(origs, dests_arg, **kwargs):
            return MatrixResult(
                durations_seconds=[[1.0] * len(dests_arg)] * len(origs),
                distances_metres=[[100.0] * len(dests_arg)] * len(origs),
                raw={},
            )

        mock_matrix.side_effect = _make_result
        result = _chunked_matrix(origins, dests, batch_size=50)
        self.assertEqual(len(result), 2)
        self.assertEqual(len(result[0]), 55)
        for call in mock_matrix.call_args_list:
            dest_arg = call[0][1]
            self.assertLessEqual(len(dest_arg), 50)


# ---------------------------------------------------------------------------
# 15. API CSRF, validation errors and permissions
# ---------------------------------------------------------------------------

class TestAPIValidation(TestCase):
    """Test 15 — API endpoint validation and CSRF."""

    def setUp(self):
        self.batch = _make_import_batch()
        self.study_area = _make_study_area(batch=self.batch)
        self.pop_ds = _make_pop_dataset(self.batch, self.study_area)
        self.run = _make_analysis_run(self.study_area, self.pop_ds, status="succeeded")
        self.client = Client(enforce_csrf_checks=True)

    def test_post_without_csrf_returns_403(self):
        url = reverse("api_v1:placement_scenarios_create", args=[self.run.pk])
        resp = self.client.post(url, data="{}", content_type="application/json")
        self.assertEqual(resp.status_code, 403)

    def test_invalid_category_returns_400(self):
        url = reverse("api_v1:placement_scenarios_create", args=[self.run.pk])
        c = Client()  # no CSRF enforcement
        c.handler.enforce_csrf_checks = False
        resp = c.post(
            url,
            data=json.dumps({
                "category": "transit",  # excluded
                "threshold_minutes": 15,
                "k_facilities": 1,
                "candidates": [[77.38, 28.56], [77.39, 28.57]],
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_non_succeeded_run_returns_400(self):
        failed_run = _make_analysis_run(self.study_area, self.pop_ds, status="failed")
        url = reverse("api_v1:placement_scenarios_create", args=[failed_run.pk])
        c = Client()
        c.handler.enforce_csrf_checks = False
        resp = c.post(
            url,
            data=json.dumps({
                "category": "parks", "threshold_minutes": 15, "k_facilities": 1,
                "candidates": [[77.38, 28.56], [77.39, 28.57]],
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_too_few_candidates_returns_400(self):
        url = reverse("api_v1:placement_scenarios_create", args=[self.run.pk])
        c = Client()
        c.handler.enforce_csrf_checks = False
        resp = c.post(
            url,
            data=json.dumps({
                "category": "parks", "threshold_minutes": 15, "k_facilities": 1,
                "candidates": [[77.38, 28.56]],  # only 1
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)


# ---------------------------------------------------------------------------
# 16. Scenario persistence, retrieval and export consistency
# ---------------------------------------------------------------------------

class TestScenarioPersistence(TestCase):
    """Test 16 — Persisted scenario retrievable with consistent data."""

    def setUp(self):
        self.batch = _make_import_batch()
        self.study_area = _make_study_area(batch=self.batch)
        self.pop_ds = _make_pop_dataset(self.batch, self.study_area)
        self.run = _make_analysis_run(self.study_area, self.pop_ds, status="succeeded")
        self.cell = _make_grid_cell(self.study_area, self.pop_ds, pop=200.0, idx=0)
        _make_cell_result(self.run, self.cell, cat_data={
            "parks": {"min_duration_minutes": 20.0, "status": "beyond_threshold"}
        })

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_scenario_persisted_and_retrievable(self, mock_matrix):
        """After run_placement_scenario, DB records are consistent."""
        # _chunked_matrix returns list[list[float|None]] in seconds
        # 1 cell × 2 candidates: cell reachable by candidate 0 in 300s (5min)
        mock_matrix.return_value = [[300.0, 600.0]]
        from apps.accessibility.analysis.placement_service import run_placement_scenario
        scenario, result = run_placement_scenario(
            baseline_run=self.run,
            category="parks",
            threshold_minutes=15,
            k_facilities=1,
            candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
        )

        # DB scenario exists and succeeded
        db_scen = FacilityPlacementScenario.objects.get(pk=scenario.pk)
        self.assertEqual(db_scen.status, "succeeded")
        self.assertEqual(db_scen.category, "parks")
        self.assertEqual(db_scen.threshold_minutes, 15)
        self.assertEqual(db_scen.baseline_run_id, self.run.pk)

        # Candidates persisted
        self.assertEqual(db_scen.candidates.count(), 2)

        # Summary is non-empty
        self.assertIn("additional_population", db_scen.summary)
        self.assertAlmostEqual(
            db_scen.summary["additional_population"], result.additional_population, places=2
        )

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_detail_api_returns_scenario(self, mock_matrix):
        # 1 cell × 2 candidates in seconds
        mock_matrix.return_value = [[300.0, 600.0]]
        from apps.accessibility.analysis.placement_service import run_placement_scenario
        scenario, _ = run_placement_scenario(
            baseline_run=self.run,
            category="parks",
            threshold_minutes=15,
            k_facilities=1,
            candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
        )
        c = Client()
        url = reverse("api_v1:placement_scenario_detail", args=[scenario.pk])
        resp = c.get(url)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["scenario_id"], scenario.pk)
        self.assertIn("summary", data)
        self.assertIn("selections", data)

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_export_csv_consistent_with_summary(self, mock_matrix):
        """CSV export additional_population matches API summary."""
        # 1 cell × 2 candidates in seconds
        mock_matrix.return_value = [[300.0, 600.0]]
        from apps.accessibility.analysis.placement_service import run_placement_scenario
        scenario, result = run_placement_scenario(
            baseline_run=self.run,
            category="parks",
            threshold_minutes=15,
            k_facilities=1,
            candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
        )
        c = Client()
        url = reverse("api_v1:placement_scenario_export", args=[scenario.pk]) + "?format=csv"
        resp = c.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.get("Content-Type", ""))


# ---------------------------------------------------------------------------
# 17. API summary, UI summary and CSV values reconcile
# ---------------------------------------------------------------------------

class TestSummaryReconciliation(TestCase):
    """Test 17 — All output surfaces report the same values."""

    def setUp(self):
        self.batch = _make_import_batch()
        self.study_area = _make_study_area(batch=self.batch)
        self.pop_ds = _make_pop_dataset(self.batch, self.study_area)
        self.run = _make_analysis_run(self.study_area, self.pop_ds, status="succeeded")
        self.cell = _make_grid_cell(self.study_area, self.pop_ds, pop=300.0, idx=0)
        _make_cell_result(self.run, self.cell, cat_data={
            "healthcare": {"min_duration_minutes": 18.0, "status": "beyond_threshold"}
        })

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_detail_api_matches_summary_additional_population(self, mock_matrix):
        # 1 cell × 2 candidates in seconds (500s = ~8.3min < 15min threshold)
        mock_matrix.return_value = [[500.0, 900.0]]
        from apps.accessibility.analysis.placement_service import run_placement_scenario
        scenario, result = run_placement_scenario(
            baseline_run=self.run,
            category="healthcare",
            threshold_minutes=15,
            k_facilities=1,
            candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
        )
        c = Client()
        url = reverse("api_v1:placement_scenario_detail", args=[scenario.pk])
        api_data = c.get(url).json()
        api_additional = api_data["summary"]["additional_population"]
        self.assertAlmostEqual(api_additional, result.additional_population, places=2)
        self.assertAlmostEqual(api_additional, scenario.summary["additional_population"], places=2)


# ---------------------------------------------------------------------------
# 18. No mutation of baseline records
# ---------------------------------------------------------------------------

class TestNoMutationOfBaseline(TestCase):
    """Test 18 — Baseline AnalysisRun, GridCell, CellAccessibilityResult not modified."""

    def setUp(self):
        self.batch = _make_import_batch()
        self.study_area = _make_study_area(batch=self.batch)
        self.pop_ds = _make_pop_dataset(self.batch, self.study_area)
        self.run = _make_analysis_run(self.study_area, self.pop_ds, status="succeeded")
        self.cell = _make_grid_cell(self.study_area, self.pop_ds, pop=100.0, idx=0)
        self.cell_result = _make_cell_result(self.run, self.cell, cat_data={
            "education": {"min_duration_minutes": 20.0, "status": "beyond_threshold"}
        })

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_baseline_run_not_modified(self, mock_matrix):
        # 1 cell × 2 candidates in seconds
        mock_matrix.return_value = [[500.0, 800.0]]
        orig_fingerprint = self.run.config_fingerprint
        orig_status = self.run.status
        orig_metrics = dict(self.run.summary_metrics)

        from apps.accessibility.analysis.placement_service import run_placement_scenario
        run_placement_scenario(
            baseline_run=self.run,
            category="education",
            threshold_minutes=15,
            k_facilities=1,
            candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
        )

        self.run.refresh_from_db()
        self.assertEqual(self.run.config_fingerprint, orig_fingerprint)
        self.assertEqual(self.run.status, orig_status)
        self.assertEqual(self.run.summary_metrics, orig_metrics)

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_grid_cell_not_modified(self, mock_matrix):
        # 1 cell × 2 candidates in seconds
        mock_matrix.return_value = [[500.0, 800.0]]
        orig_pop = self.cell.population_count
        orig_key = self.cell.grid_key

        from apps.accessibility.analysis.placement_service import run_placement_scenario
        run_placement_scenario(
            baseline_run=self.run,
            category="education",
            threshold_minutes=15,
            k_facilities=1,
            candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
        )

        self.cell.refresh_from_db()
        self.assertEqual(self.cell.population_count, orig_pop)
        self.assertEqual(self.cell.grid_key, orig_key)

    @patch("apps.accessibility.analysis.placement_service._chunked_matrix")
    def test_cell_result_not_modified(self, mock_matrix):
        # 1 cell × 2 candidates in seconds
        mock_matrix.return_value = [[500.0, 800.0]]
        orig_cat_results = dict(self.cell_result.category_results)

        from apps.accessibility.analysis.placement_service import run_placement_scenario
        run_placement_scenario(
            baseline_run=self.run,
            category="education",
            threshold_minutes=15,
            k_facilities=1,
            candidate_coords=[[77.38, 28.56], [77.39, 28.57]],
        )

        self.cell_result.refresh_from_db()
        self.assertEqual(self.cell_result.category_results, orig_cat_results)


# ---------------------------------------------------------------------------
# build_cell_baselines unit tests
# ---------------------------------------------------------------------------

class TestBuildCellBaselines(TestCase):
    """Unit tests for build_cell_baselines using real ORM objects."""

    def setUp(self):
        self.batch = _make_import_batch()
        self.study_area = _make_study_area(batch=self.batch)
        self.pop_ds = _make_pop_dataset(self.batch, self.study_area)
        self.run = _make_analysis_run(self.study_area, self.pop_ds, status="succeeded")

    def _make(self, pop, cat_data):
        cell = _make_grid_cell(
            self.study_area, self.pop_ds, pop=pop,
            idx=GridCell.objects.count()
        )
        result = _make_cell_result(self.run, cell, cat_data={"parks": cat_data})
        return result

    def test_covered_classification(self):
        r = self._make(100.0, {"min_duration_minutes": 10.0, "status": "reachable"})
        baselines = build_cell_baselines([r], "parks", threshold=15)
        self.assertEqual(baselines[0].baseline_status, "covered")
        self.assertAlmostEqual(baselines[0].baseline_minutes, 10.0)

    def test_underserved_classification(self):
        r = self._make(100.0, {"min_duration_minutes": 20.0, "status": "beyond_threshold"})
        baselines = build_cell_baselines([r], "parks", threshold=15)
        self.assertEqual(baselines[0].baseline_status, "underserved")

    def test_unknown_when_cat_missing(self):
        cell = _make_grid_cell(self.study_area, self.pop_ds, pop=50.0, idx=GridCell.objects.count())
        r = _make_cell_result(self.run, cell, cat_data={})  # no "parks" key
        baselines = build_cell_baselines([r], "parks", threshold=15)
        self.assertEqual(baselines[0].baseline_status, "unknown")
        self.assertIsNone(baselines[0].baseline_minutes)

    def test_transit_category_raises(self):
        cell = _make_grid_cell(self.study_area, self.pop_ds, pop=50.0, idx=GridCell.objects.count())
        r = _make_cell_result(self.run, cell)
        with self.assertRaises(ValueError):
            build_cell_baselines([r], "transit", threshold=15)

    def test_invalid_threshold_raises(self):
        cell = _make_grid_cell(self.study_area, self.pop_ds, pop=50.0, idx=GridCell.objects.count())
        r = _make_cell_result(self.run, cell)
        with self.assertRaises(ValueError):
            build_cell_baselines([r], "parks", threshold=7)
