"""Tests for GeoPulse analyst platform template views."""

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


class PlatformViewsTests(TestCase):
    """Test suite for GeoPulse Django-served HTML platform."""

    def setUp(self):
        self.client = Client()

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
            name="Platform View Area (pilot window)",
            slug="platform-view-area",
            boundary=boundary,
        )

        self.batch = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            raw_payload_sha256="viewtestsha" * 5 + "1234",
        )

        self.dataset = PopulationDataset.objects.create(
            name="GHS-POP 2025 Test",
            product=PopulationDataset.Product.GHS_POP,
            publisher=PopulationDataset.Publisher.JRC,
            reference_epoch=2025,
            epoch_kind=PopulationDataset.EpochKind.PROJECTION,
            native_resolution_m=100,
            native_crs="EPSG:54009",
            source_url="https://example.com/pop",
            citation="JRC Schiavina 2023",
            raw_file_path="/tmp/pop.tif",
            raw_file_sha256="popsha123" * 7 + "h",
            source_batch=self.batch,
        )

        self.cell = GridCell.objects.create(
            study_area=self.study_area,
            population_source=self.dataset,
            grid_key="view_cell_0",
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
            population_count=100.0,
            raw_population=100.0,
            area_fraction=1.0,
            cell_area_m2=10000.0,
            col=0,
            row=0,
        )

        self.profile = AnalysisProfile.objects.create(
            name="Standard 15m City",
            category_weights={"parks": 1.0, "transit": 1.0},
            thresholds_minutes=[5, 10, 15],
            is_default=True,
        )

        self.run = AnalysisRun.objects.create(
            study_area=self.study_area,
            population_dataset=self.dataset,
            profile=self.profile,
            status=AnalysisRun.Status.SUCCEEDED,
            duration_seconds=2.4,
            summary_metrics={
                "eligible_population": 100.0,
                "composite_scores": {"mean_score_15": 85.0, "gini_coefficient_15": 0.08},
                "categories": {
                    "parks": {
                        "destinations_count": 5,
                        "is_calculable": True,
                        "cumulative_coverage": {
                            "5": {"coverage_pct": 50.0, "covered_population": 50.0},
                            "10": {"coverage_pct": 80.0, "covered_population": 80.0},
                            "15": {"coverage_pct": 100.0, "covered_population": 100.0},
                        },
                        "marginal_bands": [
                            {"label": "0–5m", "population": 50.0, "percentage": 50.0},
                            {"label": ">5–10m", "population": 30.0, "percentage": 30.0},
                            {"label": ">10–15m", "population": 20.0, "percentage": 20.0},
                            {"label": ">15m or unrouted", "population": 0.0, "percentage": 0.0},
                        ],
                        "travel_time_minutes": {"p50_median": 5.0, "p90": 11.0},
                    }
                },
            },
        )

    def test_overview_view_renders(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Platform View Area")
        self.assertContains(resp, "Eligible Population")
        self.assertContains(resp, "Recent Accessibility Runs")

    def test_explore_view_renders(self):
        resp = self.client.get(f"/explore/?study_area={self.study_area.slug}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Map Layers")
        self.assertContains(resp, "Parks & Recreation")
        self.assertContains(resp, "Thematic Analysis Layer")

    def test_analyze_new_view_renders_and_posts(self):
        # GET form
        resp_get = self.client.get(f"/analysis/new/?study_area={self.study_area.slug}")
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "Configure & Execute Accessibility Run")

        # POST execution
        def fake_matrix(origins, destinations):
            return MatrixResult(
                durations_seconds=[[200.0] * len(destinations) for _ in origins],
                distances_metres=[[300.0] * len(destinations) for _ in origins],
                raw={},
            )

        with patch("apps.accessibility.analysis.engine.pedestrian_matrix", fake_matrix):
            resp_post = self.client.post(
                "/analysis/new/",
                data={
                    "study_area_slug": self.study_area.slug,
                    "dataset_id": self.dataset.pk,
                    "profile_id": self.profile.pk,
                    "categories": ["parks"],
                    "thresholds": "5,10,15",
                    "weight_parks": "1.0",
                },
            )
            self.assertEqual(resp_post.status_code, 302)  # Redirects to results view!

    def test_analysis_results_view_renders(self):
        resp = self.client.get(f"/analysis/{self.run.pk}/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f"Analysis Run #{self.run.pk}")
        self.assertContains(resp, "Mean Score (15m)")
        self.assertContains(resp, "Category Opportunity & Cumulative Coverage")

    def test_compare_view_renders(self):
        run_b = AnalysisRun.objects.create(
            study_area=self.study_area,
            profile=self.profile,
            population_dataset=self.dataset,
            status=AnalysisRun.Status.SUCCEEDED,
            requested_config={"thresholds_minutes": [5, 10, 15]},
            summary_metrics=self.run.summary_metrics,
            source_manifest={"study_area": {"name": self.study_area.name}},
            config_fingerprint="fp-b",
        )
        resp = self.client.get(f"/compare/?run_a={self.run.pk}&run_b={run_b.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Side-by-Side Run Comparison")
        self.assertContains(resp, "Category Coverage Changes")

        # Verify self-comparison rejection
        resp_self = self.client.get(f"/compare/?run_a={self.run.pk}&run_b={self.run.pk}")
        self.assertEqual(resp_self.status_code, 200)
        self.assertContains(resp_self, "Self-comparison rejected")

    def test_data_quality_view_renders(self):
        resp = self.client.get("/data/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Data Quality & Provenance Audit")
        self.assertContains(resp, "GHS-POP R2023A")
        self.assertContains(resp, "Pilot Geometry Advisory")

    def test_profiles_view_renders_and_creates(self):
        # GET
        resp_get = self.client.get("/profiles/")
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "Standard 15m City")

        # POST new profile
        resp_post = self.client.post(
            "/profiles/",
            data={
                "name": "Health Priority Profile",
                "description": "Emphasis on healthcare facilities",
                "thresholds": "5,10,15",
                "weight_parks": "1.0",
                "weight_transit": "1.0",
                "weight_education": "1.0",
                "weight_healthcare": "3.0",
                "weight_civic": "1.0",
            },
        )
        self.assertEqual(resp_post.status_code, 302)
        self.assertTrue(AnalysisProfile.objects.filter(name="Health Priority Profile").exists())
