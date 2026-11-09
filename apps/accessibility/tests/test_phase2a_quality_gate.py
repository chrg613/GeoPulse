"""Tests for Phase 2A Quality Gate — Correctness, Consistency, and Course Readiness."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from django.contrib import admin
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.test import Client, TestCase
from django.urls import reverse

from apps.accessibility.forms import AnalysisProfileForm
from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    GridCell,
    PopulationDataset,
)
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea


class Phase2AQualityGateTestCase(TestCase):
    """Regression test suite for Phase 2A requirements."""

    def setUp(self) -> None:
        self.client = Client()

        # Create StudyArea
        poly = Polygon(((77.36, 28.61), (77.38, 28.61), (77.38, 28.63), (77.36, 28.63), (77.36, 28.61)))
        self.study_area = StudyArea.objects.create(
            name="Noida Sector 62 Pilot",
            slug="noida-sector-62",
            boundary=MultiPolygon(poly),
            metadata={"is_query_bbox": True},
        )
        self.other_area = StudyArea.objects.create(
            name="Delhi Central Pilot",
            slug="delhi-central",
            boundary=MultiPolygon(poly),
        )

        # Create ImportBatch
        self.batch = ImportBatch.objects.create(
            source_kind="ghsl",
            status="succeeded",
            feature_count=100,
        )

        # Create Population Dataset & GridCell
        self.dataset = PopulationDataset.objects.create(
            name="GHS-POP R2023A 2025 100m EPSG:54009",
            product=PopulationDataset.Product.GHS_POP,
            reference_epoch=2025,
            epoch_kind=PopulationDataset.EpochKind.PROJECTION,
            native_crs="EPSG:54009",
            native_resolution_m=100.0,
            raw_file_sha256="9dfb4fcd9d668d18476839358cf5f03f736f8a846c483d3e64f78aa249f3bebe",
            license_name="CC BY 4.0",
            source_batch=self.batch,
        )
        self.cell_1 = GridCell.objects.create(
            population_source=self.dataset,
            study_area=self.study_area,
            grid_key="R5169_C1928",
            geometry=poly,
            population_count=120.5,
            raw_population=120.5,
            area_fraction=1.0,
            cell_area_m2=10000.0,
            col=1928,
            row=5169,
        )
        self.cell_zero = GridCell.objects.create(
            population_source=self.dataset,
            study_area=self.study_area,
            grid_key="R5169_C1929",
            geometry=poly,
            population_count=0.0,
            raw_population=0.0,
            area_fraction=1.0,
            cell_area_m2=10000.0,
            col=1929,
            row=5169,
        )

        # Create Profiles
        self.profile_default = AnalysisProfile.objects.create(
            name="Balanced 15-Minute Walk",
            description="Equal 1.0 weights",
            category_weights={"parks": 1.0, "transit": 1.0, "education": 1.0, "healthcare": 1.0, "civic": 1.0},
            thresholds_minutes=[5, 10, 15],
            is_default=True,
        )
        self.profile_custom = AnalysisProfile.objects.create(
            name="Transit Heavy Scenario",
            description="Prioritizes public transit",
            category_weights={"parks": 0.5, "transit": 3.0, "education": 1.0, "healthcare": 1.0, "civic": 0.5},
            thresholds_minutes=[5, 10, 15],
            is_default=False,
        )

        # Create Analysis Runs
        metrics = {
            "categories": {
                "parks": {
                    "destinations_count": 34,
                    "is_calculable": True,
                    "cumulative_coverage": {
                        "5": {"coverage_pct": 20.0, "covered_population": 24.1},
                        "10": {"coverage_pct": 60.0, "covered_population": 72.3},
                        "15": {"coverage_pct": 90.0, "covered_population": 108.4},
                    },
                    "travel_time_minutes": {"p50_median": 8.0, "p90": 14.0},
                },
                "transit": {
                    "destinations_count": 17,
                    "is_calculable": True,
                    "cumulative_coverage": {
                        "5": {"coverage_pct": 15.0, "covered_population": 18.0},
                        "10": {"coverage_pct": 50.0, "covered_population": 60.2},
                        "15": {"coverage_pct": 85.0, "covered_population": 102.4},
                    },
                    "travel_time_minutes": {"p50_median": 9.5, "p90": 15.2},
                },
                "education": {"destinations_count": 5, "is_calculable": True, "cumulative_coverage": {}, "travel_time_minutes": {}},
                "healthcare": {"destinations_count": 1, "is_calculable": True, "cumulative_coverage": {}, "travel_time_minutes": {}},
                "civic": {"destinations_count": 4, "is_calculable": True, "cumulative_coverage": {}, "travel_time_minutes": {}},
            },
            "composite_scores": {
                "mean_score_5": 15.8,
                "mean_score_10": 47.0,
                "mean_score_15": 75.0,
                "gini_coefficient_15": 0.1601,
            },
        }

        self.run_1 = AnalysisRun.objects.create(
            study_area=self.study_area,
            profile=self.profile_default,
            population_dataset=self.dataset,
            status=AnalysisRun.Status.SUCCEEDED,
            requested_config={"thresholds_minutes": [5, 10, 15], "category_weights": self.profile_default.category_weights},
            summary_metrics=metrics,
            source_manifest={"study_area": {"name": self.study_area.name}},
            config_fingerprint="fp1",
        )

        self.run_2 = AnalysisRun.objects.create(
            study_area=self.study_area,
            profile=self.profile_custom,
            population_dataset=self.dataset,
            status=AnalysisRun.Status.SUCCEEDED,
            requested_config={"thresholds_minutes": [5, 10, 15], "category_weights": self.profile_custom.category_weights},
            summary_metrics=metrics,
            source_manifest={"study_area": {"name": self.study_area.name}},
            config_fingerprint="fp2",
        )

    # 1. Global Context Processor Tests
    def test_context_processor_provides_study_areas_across_all_views(self) -> None:
        """Every view receives all_study_areas and active study_area in context."""
        urls = [
            reverse("overview"),
            reverse("explore"),
            reverse("analyze_new"),
            reverse("analysis_results", kwargs={"run_id": self.run_1.pk}),
            reverse("compare"),
            reverse("data_quality"),
            reverse("profiles"),
        ]
        for url in urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, f"Failed at {url}")
            self.assertIn("all_study_areas", response.context)
            self.assertTrue(response.context["all_study_areas"].exists())
            self.assertIn("study_area", response.context)
            self.assertIsNotNone(response.context["study_area"])
            self.assertEqual(response.context["study_area"].slug, "noida-sector-62")

    def test_context_processor_respects_query_param_selection(self) -> None:
        """Query parameter switches active study area."""
        response = self.client.get(f"{reverse('overview')}?study_area=delhi-central")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["study_area"].slug, "delhi-central")

    # 2. Compare Page Rejection & Comparability Rules
    def test_compare_view_rejects_self_comparison(self) -> None:
        """Selecting identical run IDs shows validation error and does not produce diffs."""
        response = self.client.get(f"{reverse('compare')}?run_a={self.run_1.pk}&run_b={self.run_1.pk}")
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context["comparison_error"])
        self.assertIn("cannot be compared with itself", response.context["comparison_error"])
        self.assertIsNone(response.context["diff_data"])
        self.assertContains(response, "Self-comparison rejected")

    def test_compare_api_rejects_self_comparison(self) -> None:
        """GET /api/v1/compare/?run_a=X&run_b=X returns HTTP 400 Bad Request."""
        response = self.client.get(f"{reverse('api_v1:compare_runs')}?run_a={self.run_1.pk}&run_b={self.run_1.pk}")
        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertEqual(payload["error"]["code"], "invalid_comparison")

    def test_compare_view_identifies_scenario_comparison(self) -> None:
        """Different weighting profiles on identical study area are marked as scenario comparison."""
        response = self.client.get(f"{reverse('compare')}?run_a={self.run_1.pk}&run_b={self.run_2.pk}")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["comparison_error"])
        self.assertTrue(response.context["is_scenario_comparison"])
        self.assertContains(response, "Valid Scenario Comparison")

    # 3. Data Quality & Batch Semantics
    def test_data_quality_view_displays_distinct_datasets_and_ids(self) -> None:
        """Data Quality page displays each dataset with ID and cell count."""
        response = self.client.get(reverse("data_quality"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"Dataset #{self.dataset.pk}")
        self.assertContains(response, "2 cells ingested")
        self.assertContains(response, self.dataset.raw_file_sha256[:16])

    def test_data_quality_handles_ghsl_raster_batches_cleanly(self) -> None:
        """GHSL population raster batches are audited without OSM auditor failure."""
        ImportBatch.objects.create(
            source_kind="ghsl",
            status="succeeded",
            feature_count=476,
            metadata={
                "product": "ghs_pop",
                "reference_epoch": 2025,
                "cells_created": 476,
                "cells_unchanged": 0,
                "total_population": 76204.1,
                "raster_file": "GHS_POP_E2025.tif",
            },
        )
        response = self.client.get(reverse("data_quality"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "GHSL Raster")
        self.assertContains(response, "RASTER_VERIFIED")

    # 4. Count Semantics & Overview Denominators
    def test_overview_semantics_differentiates_raw_osm_from_destinations(self) -> None:
        """Overview context breaks down populated vs total cells and raw features vs destinations."""
        response = self.client.get(reverse("overview"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_cells"], 2)
        self.assertEqual(response.context["populated_cells"], 1)
        self.assertEqual(response.context["zero_pop_cells"], 1)
        self.assertEqual(response.context["analysis_destinations_count"], 61)
        self.assertContains(response, "Count Semantics Reconciliation")

    # 5. Result Metric Selector Completeness
    def test_result_view_contains_all_categories_in_metric_selector(self) -> None:
        """Result page dropdown contains all categories present in the run."""
        response = self.client.get(reverse("analysis_results", kwargs={"run_id": self.run_1.pk}))
        self.assertEqual(response.status_code, 200)
        for cat in ("parks", "transit", "education", "healthcare", "civic"):
            self.assertContains(response, f'value="{cat}"')

    # 6. Profile ModelForm Validation
    def test_profile_form_validation(self) -> None:
        """Form rejects non-ascending thresholds and zero total weights."""
        # Non-ascending thresholds
        form_bad_t = AnalysisProfileForm(
            data={"name": "Bad Thresholds", "thresholds_str": "15, 10, 5", "weight_parks": 1.0}
        )
        self.assertFalse(form_bad_t.is_valid())
        self.assertIn("thresholds_str", form_bad_t.errors)

        # All-zero weights
        form_bad_w = AnalysisProfileForm(
            data={
                "name": "Zero Weights",
                "thresholds_str": "5, 10, 15",
                "weight_parks": 0.0,
                "weight_transit": 0.0,
                "weight_education": 0.0,
                "weight_healthcare": 0.0,
                "weight_civic": 0.0,
            }
        )
        self.assertFalse(form_bad_w.is_valid())
        self.assertIn("__all__", form_bad_w.errors)

        # Valid form
        form_valid = AnalysisProfileForm(
            data={
                "name": "Valid Profile",
                "thresholds_str": "5, 10, 15",
                "weight_parks": 1.0,
                "weight_transit": 2.0,
                "weight_education": 1.0,
                "weight_healthcare": 1.0,
                "weight_civic": 1.0,
                "method_version": "v1.0",
            }
        )
        self.assertTrue(form_valid.is_valid(), form_valid.errors)
        profile = form_valid.save()
        self.assertEqual(profile.thresholds_minutes, [5, 10, 15])
        self.assertEqual(profile.category_weights["transit"], 2.0)

    # 7. Profile CRUD Views
    def test_profile_crud_lifecycle(self) -> None:
        """Create, edit, and delete custom profiles while protecting system defaults."""
        # Create
        create_resp = self.client.post(
            reverse("profiles"),
            data={
                "name": "CRUD Test Profile",
                "thresholds_str": "5, 10, 15",
                "weight_parks": 2.0,
                "weight_transit": 1.0,
                "weight_education": 1.0,
                "weight_healthcare": 1.0,
                "weight_civic": 1.0,
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        created = AnalysisProfile.objects.get(name="CRUD Test Profile")
        self.assertEqual(created.category_weights["parks"], 2.0)

        # Edit
        edit_url = reverse("profile_edit", kwargs={"profile_id": created.pk})
        edit_resp = self.client.post(
            edit_url,
            data={
                "name": "CRUD Test Profile (Updated)",
                "thresholds_str": "5, 10, 20",
                "weight_parks": 3.0,
                "weight_transit": 1.0,
                "weight_education": 1.0,
                "weight_healthcare": 1.0,
                "weight_civic": 1.0,
                "method_version": "v1.0",
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        created.refresh_from_db()
        self.assertEqual(created.name, "CRUD Test Profile (Updated)")
        self.assertEqual(created.thresholds_minutes, [5, 10, 20])
        self.assertEqual(created.category_weights["parks"], 3.0)

        # Protect default from deletion
        default_del_resp = self.client.post(reverse("profile_delete", kwargs={"profile_id": self.profile_default.pk}))
        self.assertEqual(default_del_resp.status_code, 302)
        self.assertTrue(AnalysisProfile.objects.filter(pk=self.profile_default.pk).exists())

        # Reject GET on delete endpoint
        get_del_resp = self.client.get(reverse("profile_delete", kwargs={"profile_id": created.pk}))
        self.assertEqual(get_del_resp.status_code, 405)

        # Delete custom
        del_resp = self.client.post(reverse("profile_delete", kwargs={"profile_id": created.pk}))
        self.assertEqual(del_resp.status_code, 302)
        self.assertFalse(AnalysisProfile.objects.filter(pk=created.pk).exists())

    # 8. Django Admin Model Registration
    def test_core_models_registered_in_django_admin(self) -> None:
        """All core models must be registered in the Django Admin site."""
        from apps.accessibility.models import (
            AnalysisProfile,
            AnalysisRun,
            CellAccessibilityResult,
            GridCell,
            PopulationDataset,
        )
        from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea

        models_to_check = [
            StudyArea,
            ImportBatch,
            OSMFeature,
            OSMRelationMember,
            PopulationDataset,
            GridCell,
            AnalysisProfile,
            AnalysisRun,
            CellAccessibilityResult,
        ]
        for m in models_to_check:
            self.assertTrue(admin.site.is_registered(m), f"Model {m.__name__} is not registered in Django Admin.")
