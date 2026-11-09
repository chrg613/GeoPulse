"""Tests for the population-weighted pedestrian accessibility analysis engine."""

import math
from unittest.mock import MagicMock

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.test import TestCase
from django.utils import timezone

from apps.accessibility.analysis.engine import AccessibilityAnalysisEngine
from apps.accessibility.analysis.metrics import (
    calculate_category_metrics,
    calculate_cell_composite_score,
    calculate_population_weighted_gini,
    calculate_weighted_quantiles,
)
from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    GridCell,
    PopulationDataset,
)
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea
from apps.geography.routing import MatrixResult


class MetricsCalculationTests(TestCase):
    """Test unit statistics and metric math."""

    def test_weighted_quantiles_exact_hand_calculated(self):
        # 3 points: 10s (weight 10), 20s (weight 30), 30s (weight 60). Total weight = 100.
        # p10: weight 10 -> 10.0
        # p50: weight 50 -> accumulated reaches 10+30=40 at 20s, reaches 100 at 30s -> 30.0
        # p90: weight 90 -> 30.0
        data = [(10.0, 10.0), (20.0, 30.0), (30.0, 60.0)]
        quantiles = calculate_weighted_quantiles(data, [0.10, 0.50, 0.90])
        self.assertEqual(quantiles["p10"], 10.0)
        self.assertEqual(quantiles["p50"], 30.0)
        self.assertEqual(quantiles["p90"], 30.0)

    def test_weighted_quantiles_empty_or_zero_weight(self):
        self.assertIsNone(calculate_weighted_quantiles([])["p50"])
        self.assertIsNone(calculate_weighted_quantiles([(10.0, 0.0)])["p50"])

    def test_population_weighted_gini_exact_hand_calculated(self):
        # Equal distribution: everyone has the same score -> Gini = 0.0
        equal_data = [(50.0, 10.0), (50.0, 20.0), (50.0, 30.0)]
        self.assertEqual(calculate_population_weighted_gini(equal_data), 0.0)

        # Extreme inequality: half population has 0, half has 100
        # p1 = 0.5, L1 = 0.0; p2 = 1.0, L2 = 1.0
        # G = 1 - [(0.5 - 0)(0 + 0) + (1.0 - 0.5)(1.0 + 0.0)] = 1 - 0.5 = 0.5
        unequal_data = [(0.0, 50.0), (100.0, 50.0)]
        gini = calculate_population_weighted_gini(unequal_data)
        self.assertEqual(gini, 0.5)

    def test_cell_composite_score_formula_and_not_calculable_handling(self):
        # Category times: parks = 240s (4m), transit = 480s (8m), civic = None (unroutable)
        weights = {"parks": 1.0, "transit": 2.0, "civic": 1.0}
        calculable = {"parks", "transit", "civic"}

        # At 5 minutes (300s):
        # parks (4m <= 5m): 1.0 * 1 = 1.0
        # transit (8m > 5m): 2.0 * 0 = 0.0
        # civic (None): 1.0 * 0 = 0.0
        # Denominator = 1.0 + 2.0 + 1.0 = 4.0
        # Score = 100 * (1.0 / 4.0) = 25.0
        score_5 = calculate_cell_composite_score(
            {"parks": 240.0, "transit": 480.0, "civic": None},
            weights,
            5,
            calculable,
        )
        self.assertEqual(score_5, 25.0)

        # At 10 minutes (600s):
        # parks (4m <= 10m): 1.0
        # transit (8m <= 10m): 2.0
        # civic: 0.0
        # Score = 100 * (3.0 / 4.0) = 75.0
        score_10 = calculate_cell_composite_score(
            {"parks": 240.0, "transit": 480.0, "civic": None},
            weights,
            10,
            calculable,
        )
        self.assertEqual(score_10, 75.0)

        # If education is not in calculable categories, it is excluded from denominator
        score_no_edu = calculate_cell_composite_score(
            {"parks": 240.0},
            {"parks": 1.0, "education": 5.0},
            5,
            {"parks"},  # only parks calculable
        )
        self.assertEqual(score_no_edu, 100.0)

        # If no calculable categories exist, score is None
        self.assertIsNone(calculate_cell_composite_score({}, weights, 5, set()))

    def test_category_metrics_cumulative_nesting_and_band_conservation(self):
        cell_data = [
            {"population": 100.0, "time_seconds": 240.0, "status": "reachable"},  # 4m -> <=5, <=10, <=15
            {"population": 200.0, "time_seconds": 480.0, "status": "reachable"},  # 8m -> <=10, <=15
            {"population": 300.0, "time_seconds": 720.0, "status": "reachable"},  # 12m -> <=15
            {"population": 400.0, "time_seconds": None, "status": "unroutable"},  # unreachable
        ]
        total_pop = 1000.0
        metrics = calculate_category_metrics(cell_data, "parks", [5, 10, 15], total_pop)

        # 1. Cumulative nesting
        c_cov = metrics["cumulative_coverage"]
        pop_5 = c_cov["5"]["covered_population"]
        pop_10 = c_cov["10"]["covered_population"]
        pop_15 = c_cov["15"]["covered_population"]

        self.assertEqual(pop_5, 100.0)
        self.assertEqual(pop_10, 300.0)
        self.assertEqual(pop_15, 600.0)
        self.assertTrue(pop_5 <= pop_10 <= pop_15 <= total_pop)

        # 2. Marginal bands sum conservation
        bands = metrics["marginal_bands"]
        self.assertEqual(len(bands), 4)
        sum_band_pop = sum(b["population"] for b in bands)
        self.assertAlmostEqual(sum_band_pop, total_pop, places=1)

        # Exact band values
        self.assertEqual(bands[0]["population"], 100.0)  # 0-5m
        self.assertEqual(bands[1]["population"], 200.0)  # >5-10m
        self.assertEqual(bands[2]["population"], 300.0)  # >10-15m
        self.assertEqual(bands[3]["population"], 400.0)  # >15m or unrouted


class AccessibilityAnalysisEngineIntegrationTests(TestCase):
    """Test suite for the full AccessibilityAnalysisEngine execution and persistence."""

    def setUp(self):
        # 1. StudyArea
        boundary = MultiPolygon(
            Polygon(
                (
                    (77.36, 28.61),
                    (77.38, 28.61),
                    (77.38, 28.63),
                    (77.36, 28.63),
                    (77.36, 28.61),
                )
            ),
            srid=4326,
        )
        self.study_area = StudyArea.objects.create(
            name="Engine Test Study Area (pilot window)",
            slug="engine-test-area",
            boundary=boundary,
        )

        # 2. ImportBatch & PopulationDataset
        self.batch = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            raw_payload_sha256="1234567890abcdef" * 4,
        )
        self.pop_dataset = PopulationDataset.objects.create(
            name="GHS-POP 2025 Test",
            product=PopulationDataset.Product.GHS_POP,
            publisher=PopulationDataset.Publisher.JRC,
            reference_epoch=2025,
            epoch_kind=PopulationDataset.EpochKind.PROJECTION,
            native_resolution_m=100,
            native_crs="EPSG:54009",
            source_url="https://human-settlement.emergency.copernicus.eu",
            citation="JRC Schiavina et al.",
            raw_file_path="/data/test.tif",
            raw_file_sha256="abcdef123456" * 5 + "1234",
            source_batch=self.batch,
        )

        # 3. Create GridCells (including zero-population cells)
        self.cells = []
        for i in range(5):
            poly = Polygon(
                (
                    (77.361 + i * 0.002, 28.611),
                    (77.363 + i * 0.002, 28.611),
                    (77.363 + i * 0.002, 28.613),
                    (77.361 + i * 0.002, 28.613),
                    (77.361 + i * 0.002, 28.611),
                ),
                srid=4326,
            )
            # Cell 0 has population 0 (true zero), others have 100.0 each
            pop = 0.0 if i == 0 else 100.0
            cell = GridCell.objects.create(
                study_area=self.study_area,
                population_source=self.pop_dataset,
                grid_key=f"engine_test_cell_{i}",
                geometry=poly,
                population_count=pop,
                raw_population=pop,
                area_fraction=1.0,
                cell_area_m2=10000.0,
                col=i,
                row=0,
            )
            self.cells.append(cell)

        # 4. Create OSM facilities
        # Park
        self.park = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.WAY,
            osm_id=101,
            feature_class="leisure=park",
            category=OSMFeature.Category.PARKS,
            name="Central Park",
            geometry=Polygon(
                (
                    (77.365, 28.615),
                    (77.367, 28.615),
                    (77.367, 28.617),
                    (77.365, 28.617),
                    (77.365, 28.615),
                ),
                srid=4326,
            ),
            source_batch=self.batch,
            tags={"leisure": "park", "name": "Central Park"},
        )

        # Logical Transit Station: Relation with 2 entrances and 1 platform
        self.station_rel = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=901,
            feature_class="public_transport=stop_area",
            category=OSMFeature.Category.TRANSIT,
            name="Metro Station",
            geometry=None,
            source_batch=self.batch,
            tags={"type": "public_transport", "public_transport": "stop_area", "name": "Metro Station"},
        )
        self.entrance1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=902,
            feature_class="railway=subway_entrance",
            category=OSMFeature.Category.TRANSIT,
            name="Metro Gate 1",
            geometry=Point(77.364, 28.614, srid=4326),
            source_batch=self.batch,
            tags={"railway": "subway_entrance", "name": "Metro Gate 1"},
        )
        self.entrance2 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=903,
            feature_class="railway=subway_entrance",
            category=OSMFeature.Category.TRANSIT,
            name="Metro Gate 2",
            geometry=Point(77.368, 28.618, srid=4326),
            source_batch=self.batch,
            tags={"railway": "subway_entrance", "name": "Metro Gate 2"},
        )
        self.platform_stop = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=904,
            feature_class="public_transport=stop_position",
            category=OSMFeature.Category.TRANSIT,
            name="Metro Track Stop",
            geometry=Point(77.366, 28.616, srid=4326),
            source_batch=self.batch,
            tags={"public_transport": "stop_position"},
        )

        OSMRelationMember.objects.create(
            relation=self.station_rel,
            member_type="node",
            member_ref=902,
            role="entrance",
            sequence=1,
            geometry=Point(77.364, 28.614, srid=4326),
            member_feature=self.entrance1,
        )
        OSMRelationMember.objects.create(
            relation=self.station_rel,
            member_type="node",
            member_ref=903,
            role="entrance",
            sequence=2,
            geometry=Point(77.368, 28.618, srid=4326),
            member_feature=self.entrance2,
        )
        OSMRelationMember.objects.create(
            relation=self.station_rel,
            member_type="node",
            member_ref=904,
            role="stop",
            sequence=3,
            geometry=Point(77.366, 28.616, srid=4326),
            member_feature=self.platform_stop,
        )

        # Standalone Bus Stop (independent transit)
        self.bus_stop = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=801,
            feature_class="highway=bus_stop",
            category=OSMFeature.Category.TRANSIT,
            name="Corner Bus Stop",
            geometry=Point(77.362, 28.612, srid=4326),
            source_batch=self.batch,
            tags={"highway": "bus_stop", "name": "Corner Bus Stop"},
        )

        # 5. Default AnalysisProfile
        self.profile = AnalysisProfile.objects.create(
            name="Test Profile",
            category_weights={"parks": 1.0, "transit": 1.0, "education": 1.0},
            thresholds_minutes=[5, 10, 15],
            method_version="v1.0",
            is_default=True,
        )

    def test_destination_preparation_transit_aggregation_rules(self):
        engine = AccessibilityAnalysisEngine(
            study_area=self.study_area,
            population_dataset=self.pop_dataset,
            categories=["parks", "transit"],
        )
        destinations = engine.prepare_destinations()

        # Parks: 1 park
        self.assertEqual(len(destinations["parks"]), 1)
        self.assertEqual(destinations["parks"][0].target_id, self.park.pk)

        # Transit: 2 entrances from the station relation + 1 standalone bus stop = 3 targets!
        # Notice platform stop_position (904) is excluded from targets!
        transit_targets = destinations["transit"]
        self.assertEqual(len(transit_targets), 3)

        target_osm_ids = {t.osm_id for t in transit_targets}
        self.assertIn(902, target_osm_ids)  # entrance 1
        self.assertIn(903, target_osm_ids)  # entrance 2
        self.assertIn(801, target_osm_ids)  # standalone bus stop
        self.assertNotIn(904, target_osm_ids)  # stop_position excluded!

    def test_engine_run_with_mocked_matrix(self):
        # Mock matrix responses:
        # 5 origins x N targets
        # Return duration 240s (4m) for cell 1, 480s (8m) for cell 2, 800s (13.3m) for cell 3, None for cell 4
        def fake_matrix(origins, destinations):
            durations = []
            distances = []
            for i, _ in enumerate(origins):
                row_dur = []
                row_dist = []
                for j, _ in enumerate(destinations):
                    if i == 0:
                        row_dur.append(200.0)
                        row_dist.append(250.0)
                    elif i == 1:
                        row_dur.append(240.0)
                        row_dist.append(300.0)
                    elif i == 2:
                        row_dur.append(480.0)
                        row_dist.append(600.0)
                    elif i == 3:
                        row_dur.append(800.0)
                        row_dist.append(1000.0)
                    else:
                        row_dur.append(None)
                        row_dist.append(None)
                durations.append(row_dur)
                distances.append(row_dist)
            return MatrixResult(
                durations_seconds=durations,
                distances_metres=distances,
                raw={},
            )

        engine = AccessibilityAnalysisEngine(
            study_area=self.study_area,
            population_dataset=self.pop_dataset,
            categories=["parks", "transit", "education"],  # education has 0 destinations
            valhalla_client=fake_matrix,
        )

        run = engine.run()

        self.assertEqual(run.status, AnalysisRun.Status.SUCCEEDED)
        self.assertIsNotNone(run.pk)

        # Check summary metrics
        metrics = run.summary_metrics
        # Eligible population = cells 1, 2, 3, 4 with 100 each = 400.0 (cell 0 has 0.0)
        self.assertEqual(metrics["eligible_population"], 400.0)
        self.assertEqual(metrics["total_cells_count"], 5)
        self.assertEqual(metrics["populated_cells_count"], 4)
        self.assertEqual(metrics["zero_population_cells_count"], 1)

        # Education has no destinations -> not calculable
        self.assertIn("education", metrics["unmapped_categories"])
        self.assertIn("parks", metrics["calculable_categories"])
        self.assertIn("transit", metrics["calculable_categories"])

        # Check CellAccessibilityResult count
        results_count = CellAccessibilityResult.objects.filter(run=run).count()
        self.assertEqual(results_count, 5)

        # Check null routing semantics: cell 4 (5th cell) has unroutable status and None time
        cell4_res = CellAccessibilityResult.objects.get(run=run, grid_cell=self.cells[4])
        self.assertEqual(cell4_res.category_results["parks"]["status"], "unroutable")
        self.assertIsNone(cell4_res.category_results["parks"]["min_duration_seconds"])

        # Check provenance manifest
        manifest = run.source_manifest
        self.assertEqual(manifest["study_area"]["slug"], self.study_area.slug)
        self.assertIn("pilot window", manifest["study_area"]["boundary_caveat"])
        self.assertEqual(manifest["population_dataset"]["product"], "ghs_pop")

    def test_matrix_batching_at_boundary_50_origins(self):
        """Test matrix batch chunking at and above batch limits (51 origins)."""
        # Create 51 total cells in study area
        for i in range(5, 52):
            GridCell.objects.create(
                study_area=self.study_area,
                population_source=self.pop_dataset,
                grid_key=f"batch_test_cell_{i}",
                geometry=Polygon(
                    (
                        (77.361, 28.611),
                        (77.362, 28.611),
                        (77.362, 28.612),
                        (77.361, 28.612),
                        (77.361, 28.611),
                    ),
                    srid=4326,
                ),
                population_count=10.0,
                raw_population=10.0,
                cell_area_m2=10000.0,
                col=i,
                row=1,
            )

        call_counts = []

        def tracking_matrix(origins, destinations):
            call_counts.append((len(origins), len(destinations)))
            # Bounded: origin length must never exceed batch_size (50)
            self.assertTrue(len(origins) <= 50)
            return MatrixResult(
                durations_seconds=[[300.0] * len(destinations) for _ in origins],
                distances_metres=[[400.0] * len(destinations) for _ in origins],
                raw={},
            )

        engine = AccessibilityAnalysisEngine(
            study_area=self.study_area,
            population_dataset=self.pop_dataset,
            categories=["parks"],
            batch_size=50,
            valhalla_client=tracking_matrix,
        )

        total_cells = GridCell.objects.filter(study_area=self.study_area).count()
        self.assertEqual(total_cells, 52)

        run = engine.run()
        self.assertEqual(run.status, AnalysisRun.Status.SUCCEEDED)

        # 52 cells chunked into batch size 50: batch 1 has 50 origins, batch 2 has 2 origins
        self.assertEqual(call_counts[0][0], 50)
        self.assertEqual(call_counts[1][0], 2)

    def test_invalid_category_weights_rejected(self):
        with self.assertRaises(ValueError):
            AccessibilityAnalysisEngine(
                study_area=self.study_area,
                population_dataset=self.pop_dataset,
                category_weights={"parks": -1.0},
            )
        with self.assertRaises(ValueError):
            AccessibilityAnalysisEngine(
                study_area=self.study_area,
                population_dataset=self.pop_dataset,
                categories=["parks", "education", "transit"],
                category_weights={"parks": 0.0, "education": 0.0, "transit": 0.0},
            )
