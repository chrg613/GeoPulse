"""Tests for GeoPulse Versioned JSON API v1."""

import json
from unittest.mock import patch

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.test import Client, TestCase

from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    GridCell,
    PopulationDataset,
)
from apps.geography.models import ImportBatch, OSMFeature, StudyArea
from apps.geography.routing import MatrixResult


class APIV1Tests(TestCase):
    """Test suite for /api/v1/ endpoints."""

    def setUp(self):
        self.client = Client()

        # 1. Study Area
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
            name="API Test Area (pilot window)",
            slug="api-test-area",
            boundary=boundary,
            metadata={"is_query_bbox": True},
        )

        # 2. Batch & PopulationDataset
        self.batch = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            raw_payload_sha256="abc123" * 10 + "abcd",
        )
        self.dataset = PopulationDataset.objects.create(
            name="GHS-POP 2025 Test",
            product=PopulationDataset.Product.GHS_POP,
            publisher=PopulationDataset.Publisher.JRC,
            reference_epoch=2025,
            epoch_kind=PopulationDataset.EpochKind.PROJECTION,
            native_resolution_m=100,
            native_crs="EPSG:54009",
            source_url="https://example.com/ghs_pop",
            citation="JRC Schiavina 2023",
            raw_file_path="/tmp/test.tif",
            raw_file_sha256="hash123" * 9 + "h",
            source_batch=self.batch,
        )

        # 3. GridCell
        self.cell = GridCell.objects.create(
            study_area=self.study_area,
            population_source=self.dataset,
            grid_key="api_cell_0",
            geometry=Polygon(
                (
                    (77.362, 28.612),
                    (77.364, 28.612),
                    (77.364, 28.614),
                    (77.362, 28.614),
                    (77.362, 28.612),
                ),
                srid=4326,
            ),
            population_count=150.0,
            raw_population=150.0,
            area_fraction=1.0,
            cell_area_m2=10000.0,
            col=0,
            row=0,
        )

        # 4. OSMFeature
        self.feature = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=12345,
            feature_class="leisure=park",
            category=OSMFeature.Category.PARKS,
            name="Test City Park",
            geometry=Point(77.363, 28.613, srid=4326),
            source_batch=self.batch,
        )

        # 5. AnalysisProfile
        self.profile = AnalysisProfile.objects.create(
            name="Default Profile",
            category_weights={"parks": 1.0, "transit": 1.0},
            thresholds_minutes=[5, 10, 15],
            is_default=True,
        )

        # 6. AnalysisRun & CellResult
        self.run = AnalysisRun.objects.create(
            study_area=self.study_area,
            population_dataset=self.dataset,
            profile=self.profile,
            status=AnalysisRun.Status.SUCCEEDED,
            config_fingerprint="fingerprint123",
            source_manifest={
                "study_area": {"name": self.study_area.name, "slug": self.study_area.slug},
                "population_dataset": {"product": "ghs_pop", "epoch": 2025},
            },
            summary_metrics={
                "eligible_population": 150.0,
                "composite_scores": {"mean_score_15": 80.0, "gini_coefficient_15": 0.05},
                "categories": {
                    "parks": {
                        "is_calculable": True,
                        "cumulative_coverage": {
                            "5": {"covered_population": 150.0, "coverage_pct": 100.0},
                            "10": {"covered_population": 150.0, "coverage_pct": 100.0},
                            "15": {"covered_population": 150.0, "coverage_pct": 100.0},
                        },
                    }
                },
            },
            duration_seconds=1.2,
        )

        self.cell_result = CellAccessibilityResult.objects.create(
            run=self.run,
            grid_cell=self.cell,
            category_results={"parks": {"min_duration_seconds": 240.0, "min_duration_minutes": 4.0, "status": "reachable"}},
            scores={"score_5": 100.0, "score_10": 100.0, "score_15": 100.0},
        )

    def test_get_study_areas_list(self):
        resp = self.client.get("/api/v1/study-areas/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("study_areas", data)
        self.assertEqual(len(data["study_areas"]), 1)
        self.assertEqual(data["study_areas"][0]["slug"], self.study_area.slug)
        self.assertTrue(data["study_areas"][0]["is_query_bounding_box"])

    def test_get_study_area_summary(self):
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/summary/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["study_area"]["slug"], self.study_area.slug)
        self.assertIsNotNone(data["study_area"]["caveat"])
        self.assertEqual(data["population"]["total_population_represented"], 150.0)
        self.assertIsNotNone(data["latest_analysis"])
        self.assertEqual(data["latest_analysis"]["id"], self.run.pk)

    def test_get_study_area_summary_not_found(self):
        resp = self.client.get("/api/v1/study-areas/nonexistent-area/summary/")
        self.assertEqual(resp.status_code, 404)
        data = resp.json()
        self.assertIn("error", data)

    def test_get_study_area_features_geojson(self):
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/features/?category=parks")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["properties"]["name"], "Test City Park")

    def test_get_study_area_grid_geojson(self):
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/grid/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["properties"]["population_count"], 150.0)

    def test_get_analysis_run_detail(self):
        resp = self.client.get(f"/api/v1/analysis-runs/{self.run.pk}/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["id"], self.run.pk)
        self.assertEqual(data["status"], "succeeded")
        self.assertEqual(data["summary_metrics"]["eligible_population"], 150.0)

    def test_get_analysis_run_cells_geojson(self):
        resp = self.client.get(f"/api/v1/analysis-runs/{self.run.pk}/cells/?metric=score_15")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["properties"]["score_15"], 100.0)

    def test_get_analysis_run_export_csv(self):
        resp = self.client.get(f"/api/v1/analysis-runs/{self.run.pk}/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")
        self.assertIn("geopulse_run_", resp["Content-Disposition"])
        content = resp.content.decode("utf-8")
        self.assertIn("# GeoPulse Accessibility Export", content)
        self.assertIn("api_cell_0", content)

    def test_get_analysis_run_export_geojson(self):
        resp = self.client.get(f"/api/v1/analysis-runs/{self.run.pk}/export.geojson")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/geo+json")
        data = json.loads(resp.content)
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertIn("features", data)

    def test_post_trigger_analysis_run(self):
        def fake_matrix(origins, destinations):
            return MatrixResult(
                durations_seconds=[[200.0] * len(destinations) for _ in origins],
                distances_metres=[[300.0] * len(destinations) for _ in origins],
                raw={},
            )

        with patch("apps.accessibility.analysis.engine.pedestrian_matrix", fake_matrix):
            payload = {
                "study_area_slug": self.study_area.slug,
                "categories": ["parks"],
                "thresholds_minutes": [5, 10, 15],
            }
            resp = self.client.post(
                "/api/v1/analysis-runs/",
                data=json.dumps(payload),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 201)
            data = resp.json()
            self.assertIn("id", data)
            self.assertEqual(data["status"], "succeeded")

    def test_compare_runs(self):
        # Create second run
        run_b = AnalysisRun.objects.create(
            study_area=self.study_area,
            population_dataset=self.dataset,
            status=AnalysisRun.Status.SUCCEEDED,
            summary_metrics={
                "composite_scores": {"mean_score_15": 90.0},
                "categories": {
                    "parks": {
                        "cumulative_coverage": {
                            "15": {"coverage_pct": 95.0},
                        }
                    }
                },
            },
        )
        resp = self.client.get(f"/api/v1/compare/?run_a={self.run.pk}&run_b={run_b.pk}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("comparison", data)
        self.assertEqual(data["comparison"]["composite_diffs"]["mean_score_15"]["diff"], 10.0)

    def test_profiles_crud(self):
        # List profiles
        resp_list = self.client.get("/api/v1/profiles/")
        self.assertEqual(resp_list.status_code, 200)
        self.assertEqual(resp_list.json()["count"], 1)

        # Create profile
        payload = {
            "name": "Custom 10-Minute Profile",
            "category_weights": {"parks": 2.0, "transit": 1.0},
            "thresholds_minutes": [10],
        }
        resp_create = self.client.post(
            "/api/v1/profiles/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp_create.status_code, 201)
        self.assertEqual(AnalysisProfile.objects.count(), 2)
