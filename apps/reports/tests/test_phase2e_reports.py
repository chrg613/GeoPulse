"""Tests for GeoPulse Phase 2E: Authentication, Workspaces, PDF Reports, and Tasks."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch, MagicMock

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Polygon, Point
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    FacilityPlacementCandidate,
    FacilityPlacementScenario,
    FacilityPlacementSelection,
    GridCell,
    PopulationDataset,
)
from apps.geography.models import ImportBatch, StudyArea
from apps.reports.models import Report
from apps.reports.renderers import (
    render_accessibility_audit,
    render_gap_report,
    render_placement_report,
)
from apps.reports.tasks import render_report, enqueue_report

User = get_user_model()


def _make_study_area(slug: str = "noida-sec-62") -> StudyArea:
    batch = ImportBatch.objects.create(
        source_kind="overpass",
        source_url="https://overpass-api.de/api/interpreter",
        status="succeeded",
    )
    poly = Polygon(((77.35, 28.60), (77.38, 28.60), (77.38, 28.64), (77.35, 28.64), (77.35, 28.60)))
    mpoly = MultiPolygon(poly)
    sa = StudyArea.objects.create(
        slug=slug,
        name=f"Study Area {slug}",
        boundary=mpoly,
        source_batch=batch,
    )
    return sa


def _make_pop_dataset(study_area: StudyArea) -> PopulationDataset:
    batch = study_area.source_batch
    raw_hash = hashlib.sha256(b"dummy_raster_bytes").hexdigest()
    ds, _ = PopulationDataset.objects.get_or_create(
        raw_file_sha256=raw_hash,
        defaults={
            "name": "GHS-POP Test 2025",
            "product": PopulationDataset.Product.GHS_POP,
            "publisher": PopulationDataset.Publisher.JRC,
            "reference_epoch": 2025,
            "epoch_kind": PopulationDataset.EpochKind.PROJECTION,
            "native_resolution_m": 100,
            "native_crs": "EPSG:54009",
            "source_url": "https://ghsl.jrc.ec.europa.eu",
            "citation": "European Commission, JRC (2023): GHS-POP R2023A.",
            "raw_file_path": "/tmp/dummy.tif",
            "source_batch": batch,
        },
    )
    return ds


def _make_run(study_area: StudyArea, pop_dataset: PopulationDataset, owner=None, status="succeeded") -> AnalysisRun:
    run = AnalysisRun.objects.create(
        study_area=study_area,
        population_dataset=pop_dataset,
        owner=owner,
        status=status,
        config_fingerprint=hashlib.sha256(f"{study_area.slug}:{owner}:{timezone.now()}".encode()).hexdigest(),
        requested_config={
            "categories": ["parks", "transit", "healthcare", "education", "civic"],
            "thresholds_minutes": [5, 10, 15],
            "category_weights": {"parks": 1.0, "transit": 1.0},
        },
        method_version="v1.0",
        summary_metrics={
            "total_population": 50000.0,
            "eligible_population": 48000.0,
            "scores": {"score_5": 30.0, "score_10": 55.0, "score_15": 75.0},
            "category_coverage": {
                "parks": {"covered": 40000, "percentage": 80.0},
                "transit": {"covered": 35000, "percentage": 70.0},
            },
        },
        started_at=timezone.now(),
        completed_at=timezone.now(),
        duration_seconds=12.5,
    )
    return run


def _make_cells_and_results(run: AnalysisRun, count: int = 5):
    for i in range(count):
        cell, _ = GridCell.objects.get_or_create(
            study_area=run.study_area,
            population_source=run.population_dataset,
            col=i,
            row=0,
            defaults={
                "grid_key": f"test_cell_{run.study_area.slug}_{i}",
                "geometry": Polygon(((77.35 + i*0.001, 28.60), (77.351 + i*0.001, 28.60), (77.351 + i*0.001, 28.601), (77.35 + i*0.001, 28.601), (77.35 + i*0.001, 28.60))),
                "population_count": 100.0,
                "raw_population": 100.0,
                "area_fraction": 1.0,
                "cell_area_m2": 10000.0,
            },
        )
        CellAccessibilityResult.objects.create(
            run=run,
            grid_cell=cell,
            scores={"score_5": 50.0, "score_10": 70.0, "score_15": 90.0},
            category_results={
                "parks": {"min_duration_minutes": 5.0, "status": "covered"},
                "transit": {"min_duration_minutes": 12.0, "status": "covered"},
                "healthcare": {"min_duration_minutes": 18.0, "status": "underserved"},
                "education": {"min_duration_minutes": 8.0, "status": "covered"},
                "civic": {"min_duration_minutes": None, "status": "unknown"},
            },
        )


def _make_scenario(run: AnalysisRun, owner=None) -> FacilityPlacementScenario:
    sc = FacilityPlacementScenario.objects.create(
        baseline_run=run,
        owner=owner,
        category="healthcare",
        threshold_minutes=15,
        k_facilities=2,
        algorithm_version="greedy_maximum_coverage_v1",
        input_fingerprint="test_fp_123",
        status=FacilityPlacementScenario.Status.SUCCEEDED,
        summary={
            "baseline_covered_population": 20000.0,
            "additional_population_covered": 8000.0,
            "total_scenario_covered_population": 28000.0,
            "scenario_coverage_pct": 56.0,
        },
    )
    cand = FacilityPlacementCandidate.objects.create(
        scenario=sc,
        candidate_index=1,
        submitted_point=Point(77.36, 28.61),
        snapped_point=Point(77.3601, 28.6101),
        snap_distance_m=12.4,
        status="valid",
    )
    FacilityPlacementSelection.objects.create(
        scenario=sc,
        candidate=cand,
        selection_order=1,
        marginal_population=8000.0,
        cumulative_population=8000.0,
        newly_covered_cell_ids=[1, 2],
        cell_outcomes=[],
    )
    return sc


class TestAuthenticationAndWorkspaces(TestCase):
    """Test Workstream A: Authentication, workspaces, and ownership security."""

    def setUp(self):
        self.user_a = User.objects.create_user(username="alice", password="Password123!")
        self.user_b = User.objects.create_user(username="bob", password="Password123!")
        self.study_area = _make_study_area()
        self.pop_ds = _make_pop_dataset(self.study_area)

        # Runs
        self.demo_run = _make_run(self.study_area, self.pop_ds, owner=None)  # Shared demo run
        self.alice_run = _make_run(self.study_area, self.pop_ds, owner=self.user_a)  # Private to alice
        _make_cells_and_results(self.demo_run)
        _make_cells_and_results(self.alice_run)

        # Scenarios
        self.demo_scenario = _make_scenario(self.demo_run, owner=None)
        self.alice_scenario = _make_scenario(self.alice_run, owner=self.user_a)

        # Profiles
        self.sys_profile = AnalysisProfile.objects.create(
            name="System Default Profile", is_default=True, owner=None, category_weights={"parks": 1.0}
        )
        self.alice_profile = AnalysisProfile.objects.create(
            name="Alice Private Profile", is_default=False, owner=self.user_a, category_weights={"healthcare": 2.0}
        )

    def test_demo_run_accessible_anonymously_and_authenticated(self):
        """Shared demo runs (owner=None) remain accessible to anonymous and all users."""
        client = Client()
        # Anonymous
        resp = client.get(reverse("analysis_results", args=[self.demo_run.pk]))
        self.assertEqual(resp.status_code, 200)

        # Authenticated Bob
        client.force_login(self.user_b)
        resp = client.get(reverse("analysis_results", args=[self.demo_run.pk]))
        self.assertEqual(resp.status_code, 200)

    def test_private_run_inaccessible_to_other_users(self):
        """Alice's run must return 404 to anonymous and to Bob."""
        client = Client()
        # Anonymous
        resp = client.get(reverse("analysis_results", args=[self.alice_run.pk]))
        self.assertEqual(resp.status_code, 404)

        # Bob
        client.force_login(self.user_b)
        resp = client.get(reverse("analysis_results", args=[self.alice_run.pk]))
        self.assertEqual(resp.status_code, 404)

        # Alice herself can access
        client.force_login(self.user_a)
        resp = client.get(reverse("analysis_results", args=[self.alice_run.pk]))
        self.assertEqual(resp.status_code, 200)

    def test_private_run_api_inaccessible_to_other_users(self):
        """API endpoints must return 404 for another user's private run."""
        client = Client()
        client.force_login(self.user_b)

        # Detail
        resp = client.get(reverse("api_v1:analysis_run_detail", args=[self.alice_run.pk]))
        self.assertEqual(resp.status_code, 404)

        # Cells
        resp = client.get(reverse("api_v1:analysis_run_cells", args=[self.alice_run.pk]))
        self.assertEqual(resp.status_code, 404)

        # Exports
        resp = client.get(reverse("api_v1:analysis_run_export_csv", args=[self.alice_run.pk]))
        self.assertEqual(resp.status_code, 404)
        resp = client.get(reverse("api_v1:analysis_run_export_geojson", args=[self.alice_run.pk]))
        self.assertEqual(resp.status_code, 404)

        # Gaps
        resp = client.get(reverse("api_v1:analysis_run_gaps", args=[self.alice_run.pk]))
        self.assertEqual(resp.status_code, 404)

    def test_private_scenario_inaccessible_to_other_users(self):
        """Placement scenario detail and exports must return 404 to other users."""
        client = Client()
        client.force_login(self.user_b)

        # View
        resp = client.get(reverse("facility_scenario_detail", args=[self.alice_scenario.pk]))
        self.assertEqual(resp.status_code, 404)

        # API Detail
        resp = client.get(reverse("api_v1:placement_scenario_detail", args=[self.alice_scenario.pk]))
        self.assertEqual(resp.status_code, 404)

        # API Cells
        resp = client.get(reverse("api_v1:placement_scenario_cells", args=[self.alice_scenario.pk]))
        self.assertEqual(resp.status_code, 404)

        # API Export
        resp = client.get(reverse("api_v1:placement_scenario_export", args=[self.alice_scenario.pk]))
        self.assertEqual(resp.status_code, 404)

    def test_system_default_profile_cannot_be_deleted(self):
        """Protected system profile cannot be deleted by non-staff users."""
        client = Client()
        client.force_login(self.user_a)
        resp = client.post(reverse("profile_delete", args=[self.sys_profile.pk]))
        self.assertRedirects(resp, reverse("profiles"))
        self.assertTrue(AnalysisProfile.objects.filter(pk=self.sys_profile.pk).exists())

    def test_user_cannot_delete_another_users_profile(self):
        """Bob cannot delete Alice's private profile."""
        client = Client()
        client.force_login(self.user_b)
        resp = client.post(reverse("profile_delete", args=[self.alice_profile.pk]))
        self.assertEqual(resp.status_code, 404)
        self.assertTrue(AnalysisProfile.objects.filter(pk=self.alice_profile.pk).exists())

    def test_user_can_delete_own_profile(self):
        """Alice can delete her own profile."""
        client = Client()
        client.force_login(self.user_a)
        resp = client.post(reverse("profile_delete", args=[self.alice_profile.pk]))
        self.assertRedirects(resp, reverse("profiles"))
        self.assertFalse(AnalysisProfile.objects.filter(pk=self.alice_profile.pk).exists())

    def test_workspace_dashboard_requires_login(self):
        """Anonymous user trying to access /workspace/ redirected to /login/."""
        client = Client()
        resp = client.get(reverse("workspace_dashboard"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp.url)

    def test_workspace_summary_api(self):
        """Workspace summary API returns accurate resource counts for authenticated user."""
        client = Client()
        client.force_login(self.user_a)
        resp = client.get(reverse("workspace_summary"))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["owned_runs"], 1)
        self.assertGreaterEqual(data["demo_runs"], 1)
        self.assertEqual(data["owned_profiles"], 1)
        self.assertEqual(data["owned_scenarios"], 1)


class TestReportGenerationAndTasks(TestCase):
    """Test Workstream B & C: PDF reports, Celery tasks, and file lifecycle."""

    def setUp(self):
        self.user = User.objects.create_user(username="charlie", password="Password123!")
        self.other_user = User.objects.create_user(username="david", password="Password123!")
        self.study_area = _make_study_area("noida-sec-62-rpt")
        self.pop_ds = _make_pop_dataset(self.study_area)
        self.run = _make_run(self.study_area, self.pop_ds, owner=self.user)
        _make_cells_and_results(self.run)
        self.scenario = _make_scenario(self.run, owner=self.user)

    def test_renderers_produce_valid_pdf_bytes(self):
        """Test that all 3 renderers produce valid PDF headers (%PDF-)."""
        # 1. Audit
        rpt_audit = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.ACCESSIBILITY_AUDIT,
            related_run=self.run,
            parameter_fingerprint="test_fp_audit",
        )
        pdf_audit = render_accessibility_audit(rpt_audit)
        self.assertTrue(pdf_audit.startswith(b"%PDF-"))
        self.assertGreater(len(pdf_audit), 1000)

        # 2. Gap
        rpt_gap = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.GAP_ANALYSIS,
            related_run=self.run,
            parameter_fingerprint="test_fp_gap",
        )
        pdf_gap = render_gap_report(rpt_gap)
        self.assertTrue(pdf_gap.startswith(b"%PDF-"))
        self.assertGreater(len(pdf_gap), 1000)

        # 3. Placement
        rpt_place = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.PLACEMENT_SCENARIO,
            related_scenario=self.scenario,
            parameter_fingerprint="test_fp_place",
        )
        pdf_place = render_placement_report(rpt_place)
        self.assertTrue(pdf_place.startswith(b"%PDF-"))
        self.assertGreater(len(pdf_place), 1000)

    def test_render_report_celery_task_lifecycle(self):
        """Test render_report Celery task transitions state and saves PDF on disk."""
        rpt = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.ACCESSIBILITY_AUDIT,
            related_run=self.run,
            parameter_fingerprint="test_celery_task",
        )
        res = render_report(rpt.pk)
        self.assertEqual(res["status"], "succeeded")

        rpt.refresh_from_db()
        self.assertEqual(rpt.status, Report.Status.SUCCEEDED)
        self.assertTrue(Path(rpt.file_path).exists())
        self.assertGreater(rpt.size_bytes, 1000)
        self.assertEqual(len(rpt.file_checksum), 64)

        # Clean up created file
        Path(rpt.file_path).unlink(missing_ok=True)

    def test_duplicate_report_submission_deduplicated(self):
        """Rapid duplicate submissions return the existing in-flight report."""
        client = Client()
        client.force_login(self.user)

        payload = {"report_type": "accessibility_audit", "run_id": self.run.pk}
        resp1 = client.post(reverse("reports_collection"), data=json.dumps(payload), content_type="application/json")
        self.assertEqual(resp1.status_code, 201)
        r1_id = resp1.json()["report"]["id"]

        # Duplicate call
        resp2 = client.post(reverse("reports_collection"), data=json.dumps(payload), content_type="application/json")
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(resp2.json().get("deduplicated"))
        self.assertEqual(resp2.json()["report"]["id"], r1_id)

    def test_download_permissions(self):
        """Only owner can download report; other user receives 404."""
        rpt = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.ACCESSIBILITY_AUDIT,
            related_run=self.run,
            parameter_fingerprint="test_download_perm",
        )
        render_report(rpt.pk)

        # Other user
        client = Client()
        client.force_login(self.other_user)
        resp = client.get(reverse("report_download", args=[rpt.pk]))
        self.assertEqual(resp.status_code, 404)

        # Owner
        client.force_login(self.user)
        resp = client.get(reverse("report_download", args=[rpt.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertIn("attachment", resp["Content-Disposition"])

        # Clean up
        rpt.refresh_from_db()
        Path(rpt.file_path).unlink(missing_ok=True)

    def test_delete_report_removes_file_and_db_record(self):
        """DELETE /api/v1/reports/<id>/ removes DB row and disk file."""
        rpt = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.ACCESSIBILITY_AUDIT,
            related_run=self.run,
            parameter_fingerprint="test_delete_rpt",
        )
        render_report(rpt.pk)
        rpt.refresh_from_db()
        fpath = Path(rpt.file_path)
        self.assertTrue(fpath.exists())

        client = Client()
        client.force_login(self.user)
        resp = client.delete(reverse("report_delete", args=[rpt.pk]))
        self.assertEqual(resp.status_code, 200)

        self.assertFalse(Report.objects.filter(pk=rpt.pk).exists())
        self.assertFalse(fpath.exists())


class ReportDataIntegrityRegressionTests(TestCase):
    """Phase 2E.1 regression tests for populated, fallback, empty, and missing analysis data."""

    def setUp(self):
        self.user = User.objects.create_user(username="audit_tester", password="TestPassword123!")
        self.sa = _make_study_area("noida-regression")
        self.ds = _make_pop_dataset(self.sa)

    def test_accessibility_audit_populated_modern_engine_metrics(self):
        """Audit report correctly extracts and formats real engine summary_metrics."""
        run = AnalysisRun.objects.create(
            study_area=self.sa,
            population_dataset=self.ds,
            owner=self.user,
            status="succeeded",
            config_fingerprint="fingerprint_populated_modern",
            method_version="v1.0",
            summary_metrics={
                "eligible_population": 76204.1,
                "populated_cells_count": 468,
                "total_cells_count": 476,
                "composite_scores": {
                    "mean_score_5": 15.85,
                    "mean_score_10": 46.97,
                    "mean_score_15": 74.95,
                    "quantiles_15": {"p10": 40.0, "p50": 80.0, "p90": 100.0},
                    "gini_coefficient_15": 0.1601,
                },
                "categories": {
                    "parks": {
                        "is_calculable": True,
                        "destinations_count": 34,
                        "routed_population": 76204.1,
                        "unrouted_population": 0.0,
                        "cumulative_coverage": {
                            "15": {"coverage_pct": 100.0, "covered_population": 76204.1},
                        },
                        "travel_time_minutes": {"p50_median": 5.98, "p90": 10.02},
                    },
                    "transit": {
                        "is_calculable": True,
                        "destinations_count": 17,
                        "routed_population": 76204.1,
                        "unrouted_population": 0.0,
                        "cumulative_coverage": {
                            "15": {"coverage_pct": 83.52, "covered_population": 63645.1},
                        },
                        "travel_time_minutes": {"p50_median": 8.2, "p90": 16.8},
                    },
                    "healthcare": {
                        "is_calculable": True,
                        "destinations_count": 1,
                        "routed_population": 76204.1,
                        "unrouted_population": 0.0,
                        "cumulative_coverage": {
                            "15": {"coverage_pct": 53.85, "covered_population": 41035.5},
                        },
                        "travel_time_minutes": {"p50_median": 14.27, "p90": 20.45},
                    },
                    "education": {
                        "is_calculable": True,
                        "destinations_count": 5,
                        "routed_population": 76204.1,
                        "unrouted_population": 0.0,
                        "cumulative_coverage": {
                            "15": {"coverage_pct": 58.3, "covered_population": 44429.5},
                        },
                        "travel_time_minutes": {"p50_median": 13.95, "p90": 21.87},
                    },
                    "civic": {
                        "is_calculable": True,
                        "destinations_count": 4,
                        "routed_population": 76204.1,
                        "unrouted_population": 0.0,
                        "cumulative_coverage": {
                            "15": {"coverage_pct": 79.08, "covered_population": 60265.5},
                        },
                        "travel_time_minutes": {"p50_median": 11.37, "p90": 16.42},
                    },
                },
            },
            started_at=timezone.now(),
            completed_at=timezone.now(),
            duration_seconds=5.37,
        )
        report = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.ACCESSIBILITY_AUDIT,
            related_run=run,
            parameter_fingerprint="test_pop_modern_fp",
        )

        from apps.reports.renderers import _extract_audit_metrics
        kpis = _extract_audit_metrics(run)
        self.assertTrue(kpis["has_data"])
        self.assertEqual(kpis["resident_population"], 76204.1)
        self.assertEqual(kpis["mean_score_15"], 74.95)
        self.assertEqual(kpis["mean_score_10"], 46.97)
        self.assertEqual(kpis["mean_score_5"], 15.85)
        self.assertEqual(kpis["populated_cells"], 468)
        self.assertEqual(kpis["total_cells"], 476)

        # Check category rows
        cat_map = {r["category"]: r for r in kpis["category_rows"]}
        self.assertEqual(cat_map["parks"]["covered_residents"], 76204.1)
        self.assertEqual(cat_map["parks"]["coverage_share"], 100.0)
        self.assertEqual(cat_map["transit"]["covered_residents"], 63645.1)
        self.assertEqual(cat_map["transit"]["coverage_share"], 83.52)
        self.assertEqual(cat_map["healthcare"]["covered_residents"], 41035.5)
        self.assertEqual(cat_map["healthcare"]["coverage_share"], 53.85)

        # Render PDF
        pdf_bytes = render_accessibility_audit(report)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        self.assertGreater(len(pdf_bytes), 5000)

    def test_accessibility_audit_fallback_to_cell_results_when_summary_empty(self):
        """When summary_metrics is empty, audit report aggregates CellAccessibilityResult records."""
        run = AnalysisRun.objects.create(
            study_area=self.sa,
            population_dataset=self.ds,
            owner=self.user,
            status="succeeded",
            config_fingerprint="fingerprint_fallback_cells",
            method_version="v1.0",
            summary_metrics={},
            started_at=timezone.now(),
            completed_at=timezone.now(),
        )

        # Create grid cells and results
        poly = Polygon(((77.36, 28.61), (77.37, 28.61), (77.37, 28.62), (77.36, 28.62), (77.36, 28.61)))
        c1, _ = GridCell.objects.get_or_create(
            study_area=self.sa,
            grid_key="regr_c1",
            defaults={
                "population_source": self.ds,
                "geometry": poly,
                "population_count": 150.0,
                "raw_population": 150.0,
                "cell_area_m2": 10000.0,
                "area_fraction": 1.0,
                "col": 0,
                "row": 0,
            },
        )
        c2, _ = GridCell.objects.get_or_create(
            study_area=self.sa,
            grid_key="regr_c2",
            defaults={
                "population_source": self.ds,
                "geometry": poly,
                "population_count": 250.0,
                "raw_population": 250.0,
                "cell_area_m2": 10000.0,
                "area_fraction": 1.0,
                "col": 1,
                "row": 0,
            },
        )

        CellAccessibilityResult.objects.create(
            run=run,
            grid_cell=c1,
            scores={"score_5": 20.0, "score_10": 50.0, "score_15": 80.0},
            category_results={
                "parks": {"status": "reachable", "min_duration_minutes": 8.0},
                "transit": {"status": "reachable", "min_duration_minutes": 12.0},
                "healthcare": {"status": "beyond_threshold", "min_duration_minutes": 25.0},
                "education": {"status": "beyond_threshold", "min_duration_minutes": 30.0},
                "civic": {"status": "unreachable", "min_duration_minutes": None},
            },
        )
        CellAccessibilityResult.objects.create(
            run=run,
            grid_cell=c2,
            scores={"score_5": 40.0, "score_10": 60.0, "score_15": 90.0},
            category_results={
                "parks": {"status": "reachable", "min_duration_minutes": 5.0},
                "transit": {"status": "beyond_threshold", "min_duration_minutes": 18.0},
                "healthcare": {"status": "beyond_threshold", "min_duration_minutes": 22.0},
                "education": {"status": "reachable", "min_duration_minutes": 14.0},
                "civic": {"status": "reachable", "min_duration_minutes": 10.0},
            },
        )

        from apps.reports.renderers import _extract_audit_metrics
        kpis = _extract_audit_metrics(run)
        self.assertTrue(kpis["has_data"])
        self.assertEqual(kpis["resident_population"], 400.0)
        self.assertEqual(kpis["populated_cells"], 2)
        self.assertEqual(kpis["total_cells"], 2)
        self.assertEqual(kpis["mean_score_5"], 30.0)
        self.assertEqual(kpis["mean_score_10"], 55.0)
        self.assertEqual(kpis["mean_score_15"], 85.0)

        cat_map = {r["category"]: r for r in kpis["category_rows"]}
        self.assertEqual(cat_map["parks"]["covered_residents"], 400.0)
        self.assertEqual(cat_map["parks"]["coverage_share"], 100.0)
        self.assertEqual(cat_map["transit"]["covered_residents"], 150.0)
        self.assertEqual(cat_map["transit"]["coverage_share"], 37.5)

        report = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.ACCESSIBILITY_AUDIT,
            related_run=run,
            parameter_fingerprint="test_fallback_fp",
        )
        pdf_bytes = render_accessibility_audit(report)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))

    def test_accessibility_audit_empty_run_graceful_handling(self):
        """Completely empty analysis run (0 cells, empty summary) renders gracefully without crash."""
        run = AnalysisRun.objects.create(
            study_area=self.sa,
            population_dataset=self.ds,
            owner=self.user,
            status="succeeded",
            config_fingerprint="fingerprint_empty_run",
            method_version="v1.0",
            summary_metrics={},
            started_at=timezone.now(),
            completed_at=timezone.now(),
        )
        report = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.ACCESSIBILITY_AUDIT,
            related_run=run,
            parameter_fingerprint="test_empty_run_fp",
        )

        from apps.reports.renderers import _extract_audit_metrics
        kpis = _extract_audit_metrics(run)
        self.assertFalse(kpis["has_data"])
        self.assertEqual(kpis["resident_population"], 0.0)
        self.assertEqual(kpis["mean_score_15"], 0.0)
        self.assertEqual(kpis["total_cells"], 0)

        pdf_bytes = render_accessibility_audit(report)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        self.assertGreater(len(pdf_bytes), 1000)

    def test_missing_related_objects_raise_value_error(self):
        """Reports missing related analysis objects raise ValueError rather than corrupting."""
        rpt_audit = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.ACCESSIBILITY_AUDIT,
            related_run=None,
            parameter_fingerprint="missing_run_audit",
        )
        with self.assertRaises(ValueError):
            render_accessibility_audit(rpt_audit)

        rpt_gap = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.GAP_ANALYSIS,
            related_run=None,
            parameter_fingerprint="missing_run_gap",
        )
        with self.assertRaises(ValueError):
            render_gap_report(rpt_gap)

        rpt_scen = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.PLACEMENT_SCENARIO,
            related_scenario=None,
            parameter_fingerprint="missing_scen",
        )
        with self.assertRaises(ValueError):
            render_placement_report(rpt_scen)

    def test_placement_report_data_binding(self):
        """Facility placement report binds normalized summary KPIs correctly."""
        run = _make_run(self.sa, self.ds, owner=self.user)
        scen = FacilityPlacementScenario.objects.create(
            baseline_run=run,
            category="healthcare",
            threshold_minutes=15,
            k_facilities=2,
            owner=self.user,
            status=FacilityPlacementScenario.Status.SUCCEEDED,
            algorithm_version="greedy_maximum_coverage_v1",
            summary={
                "category": "healthcare",
                "threshold_minutes": 15,
                "k_selected": 1,
                "k_requested": 2,
                "baseline_covered_population": 41035.5,
                "additional_population": 1470.0,
                "scenario_covered_population": 42505.5,
                "scenario_coverage_pct": 55.78,
                "assessed_coverage_pct": 53.85,
                "total_population": 76204.1,
                "baseline_unknown_population": 0.0,
            },
        )
        cand = FacilityPlacementCandidate.objects.create(
            scenario=scen,
            candidate_index=1,
            submitted_point=Point(77.36, 28.62, srid=4326),
            status="valid",
        )
        FacilityPlacementSelection.objects.create(
            scenario=scen,
            candidate=cand,
            selection_order=1,
            marginal_population=1470.0,
            cumulative_population=42505.5,
        )
        report = Report.objects.create(
            owner=self.user,
            report_type=Report.ReportType.PLACEMENT_SCENARIO,
            related_scenario=scen,
            parameter_fingerprint="placement_binding_fp",
        )

        pdf_bytes = render_placement_report(report)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        self.assertGreater(len(pdf_bytes), 5000)
