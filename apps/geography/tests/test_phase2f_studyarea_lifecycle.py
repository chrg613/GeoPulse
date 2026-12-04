"""Unit and integration tests for StudyArea creation, lifecycle, and preparation (Phase 2F Gate F2)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import Client, TestCase
from django.urls import reverse

from apps.geography.models import (
    RegionalDataArtifact,
    StudyArea,
    StudyAreaDatasetLink,
    StudyAreaPreparation,
)
from apps.geography.preparation.service import (
    cancel_study_area_preparation,
    enqueue_study_area_preparation,
    run_preparation_pipeline,
)
from apps.geography.routing import RouteResult, ValhallaHTTPError

User = get_user_model()


class StudyAreaCreationAndLifecycleTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user_alice = User.objects.create_user(username="alice", password="password123")
        self.user_bob = User.objects.create_user(username="bob", password="password123")

        # Create a valid GeoJSON polygon for tests (Noida Sector 18 area)
        self.valid_polygon_geojson = {
            "type": "Polygon",
            "coordinates": [
                [
                    [77.320, 28.565],
                    [77.328, 28.565],
                    [77.328, 28.575],
                    [77.320, 28.575],
                    [77.320, 28.565],
                ]
            ],
        }

    def test_create_study_area_success(self):
        """Valid boundary payload creates a StudyArea with status 'created'."""
        self.client.force_login(self.user_alice)
        payload = {
            "name": "Noida Sector 18 Commercial Hub",
            "boundary": self.valid_polygon_geojson,
            "boundary_kind": "locality",
            "boundary_source_ref": "osm:way:998877",
            "city": "Noida",
            "state": "Uttar Pradesh",
            "country_code": "IN",
        }
        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertEqual(data["name"], "Noida Sector 18 Commercial Hub")
        self.assertEqual(data["slug"], "noida-sector-18-commercial-hub")
        self.assertEqual(data["status"], "created")
        self.assertEqual(data["boundary_kind"], "locality")
        self.assertEqual(data["boundary_source_ref"], "osm:way:998877")
        self.assertGreater(data["area_km2"], 0.0)

        # Check DB
        sa = StudyArea.objects.get(slug=data["slug"])
        self.assertEqual(sa.owner, self.user_alice)
        self.assertAlmostEqual(sa.area_km2, data["area_km2"], places=2)

    def test_create_study_area_missing_fields(self):
        """Missing name or boundary returns 400."""
        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps({"name": ""}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "missing_name")

        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps({"name": "Test Area"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "missing_boundary")

    def test_create_study_area_invalid_geometry(self):
        """Unclosed or self-intersecting polygon returns 400 invalid_boundary."""
        bowtie_geojson = {
            "type": "Polygon",
            "coordinates": [
                [
                    [77.32, 28.56],
                    [77.34, 28.58],
                    [77.32, 28.58],
                    [77.34, 28.56],
                    [77.32, 28.56],
                ]
            ],
        }
        payload = {
            "name": "Invalid Bowtie Area",
            "boundary": bowtie_geojson,
        }
        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "invalid_boundary")

    def test_duplicate_detection_by_source_ref(self):
        """Attempting to create another StudyArea with identical boundary_source_ref raises 409."""
        payload = {
            "name": "Area One",
            "boundary": self.valid_polygon_geojson,
            "boundary_source_ref": "osm:relation:445566",
        }
        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)

        # Second attempt with same source ref
        payload2 = {
            "name": "Area Two Duplicate",
            "boundary": self.valid_polygon_geojson,
            "boundary_source_ref": "osm:relation:445566",
        }
        resp2 = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps(payload2),
            content_type="application/json",
        )
        self.assertEqual(resp2.status_code, 409)
        self.assertEqual(resp2.json()["code"], "duplicate_study_area")
        self.assertEqual(resp2.json()["existing_slug"], "area-one")

    def test_duplicate_detection_by_spatial_overlap(self):
        """Attempting to create another StudyArea with >98% spatial overlap raises 409."""
        payload = {
            "name": "First Region",
            "boundary": self.valid_polygon_geojson,
        }
        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)

        # Same boundary, slightly different name
        payload2 = {
            "name": "First Region Slightly Renamed",
            "boundary": self.valid_polygon_geojson,
        }
        resp2 = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps(payload2),
            content_type="application/json",
        )
        self.assertEqual(resp2.status_code, 409)
        self.assertEqual(resp2.json()["code"], "duplicate_study_area")

        # But with allow_duplicate=True, creation succeeds
        payload2["allow_duplicate"] = True
        resp3 = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps(payload2),
            content_type="application/json",
        )
        self.assertEqual(resp3.status_code, 201)

    def test_study_area_detail_endpoint(self):
        """GET /api/v1/study-areas/<slug>/ returns metadata, geometry, and status."""
        poly = Polygon.from_bbox((77.35, 28.60, 77.38, 28.63))
        sa = StudyArea.objects.create(
            name="Indirapuram Pilot",
            slug="indirapuram-pilot",
            boundary=MultiPolygon(poly),
            status=StudyArea.Status.READY,
            boundary_kind=StudyArea.BoundaryKind.LOCALITY,
            area_km2=2.45,
        )

        resp = self.client.get(f"/api/v1/study-areas/{sa.slug}/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["name"], "Indirapuram Pilot")
        self.assertEqual(data["status"], "ready")
        self.assertEqual(data["geometry"]["type"], "MultiPolygon")
        self.assertEqual(len(data["bbox"]), 4)

    def test_study_area_private_access_control(self):
        """Private StudyArea is accessible to owner, forbidden to other users."""
        poly = Polygon.from_bbox((77.35, 28.60, 77.38, 28.63))
        sa = StudyArea.objects.create(
            name="Alice Private AOI",
            slug="alice-private-aoi",
            boundary=MultiPolygon(poly),
            owner=self.user_alice,
            status=StudyArea.Status.CREATED,
        )

        # Anonymous cannot access
        resp = self.client.get(f"/api/v1/study-areas/{sa.slug}/")
        self.assertEqual(resp.status_code, 403)

        # Bob cannot access
        self.client.force_login(self.user_bob)
        resp = self.client.get(f"/api/v1/study-areas/{sa.slug}/")
        self.assertEqual(resp.status_code, 403)

        # Alice can access
        self.client.force_login(self.user_alice)
        resp = self.client.get(f"/api/v1/study-areas/{sa.slug}/")
        self.assertEqual(resp.status_code, 200)


class StudyAreaPreparationPipelineTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(username="researcher", password="password123")
        self.client.force_login(self.user)

        poly = Polygon.from_bbox((77.35, 28.60, 77.38, 28.63))
        self.sa = StudyArea.objects.create(
            name="Noida Test Zone",
            slug="noida-test-zone",
            boundary=MultiPolygon(poly),
            owner=self.user,
            status=StudyArea.Status.CREATED,
            area_km2=2.5,
        )

    def test_prepare_endpoint_and_idempotency(self):
        """POST /prepare/ queues a job and repeated calls return the active job."""
        with patch("apps.geography.tasks.prepare_study_area_task.delay") as mock_delay:
            mock_delay.return_value = MagicMock(id="celery-task-1234")
            resp = self.client.post(
                f"/api/v1/study-areas/{self.sa.slug}/prepare/",
                data=json.dumps({"options": {"routing_profile": "pedestrian"}}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 202)
            data = resp.json()
            prep_id = data["preparation_id"]
            self.assertEqual(data["status"], "pending")
            self.assertEqual(data["stage"], "queued")

            # Check StudyArea status updated
            self.sa.refresh_from_db()
            self.assertEqual(self.sa.status, StudyArea.Status.PREPARATION_QUEUED)

            # Second POST should return same active preparation without creating duplicate job
            resp2 = self.client.post(
                f"/api/v1/study-areas/{self.sa.slug}/prepare/",
                data=json.dumps({}),
                content_type="application/json",
            )
            self.assertEqual(resp2.status_code, 202)
            self.assertEqual(resp2.json()["preparation_id"], prep_id)
            self.assertEqual(StudyAreaPreparation.objects.filter(study_area=self.sa).count(), 1)

    def test_preparation_status_endpoint(self):
        """GET /preparation/ returns stage, component status, and log entries."""
        prep = StudyAreaPreparation.objects.create(
            study_area=self.sa,
            owner=self.user,
            status=StudyAreaPreparation.Status.RUNNING,
            stage=StudyAreaPreparation.Stage.OSM_INGESTION,
            osm_status=StudyAreaPreparation.ComponentStatus.PREPARING,
            population_status=StudyAreaPreparation.ComponentStatus.QUEUED,
            routing_status=StudyAreaPreparation.ComponentStatus.QUEUED,
            progress_pct=40,
        )
        prep.add_log("Ingesting OSM ways and relations.")
        prep.save()

        resp = self.client.get(f"/api/v1/study-areas/{self.sa.slug}/preparation/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["preparation"]["id"], prep.id)
        self.assertEqual(data["preparation"]["status"], "running")
        self.assertEqual(data["preparation"]["stage"], "osm_ingestion")
        self.assertEqual(data["preparation"]["progress_pct"], 40)
        self.assertEqual(len(data["preparation"]["log_entries"]), 1)

    def test_cancel_preparation_endpoint(self):
        """POST /cancel/ cancels in-flight job and resets StudyArea status."""
        prep = StudyAreaPreparation.objects.create(
            study_area=self.sa,
            owner=self.user,
            status=StudyAreaPreparation.Status.RUNNING,
            stage=StudyAreaPreparation.Stage.POPULATION_INGESTION,
            progress_pct=60,
        )
        self.sa.status = StudyArea.Status.PREPARING
        self.sa.save()

        resp = self.client.post(f"/api/v1/study-areas/{self.sa.slug}/preparation/cancel/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["cancelled"])

        prep.refresh_from_db()
        self.assertEqual(prep.status, StudyAreaPreparation.Status.CANCELLED)

        self.sa.refresh_from_db()
        self.assertEqual(self.sa.status, StudyArea.Status.CREATED)

    def test_retry_preparation_endpoint(self):
        """POST /retry/ creates a new preparation run and increments retry_count."""
        prep = StudyAreaPreparation.objects.create(
            study_area=self.sa,
            owner=self.user,
            status=StudyAreaPreparation.Status.FAILED,
            stage=StudyAreaPreparation.Stage.FAILED,
            retry_count=1,
            error_message="Network timeout during Overpass query",
        )

        with patch("apps.geography.tasks.prepare_study_area_task.delay") as mock_delay:
            mock_delay.return_value = MagicMock(id="retry-task-5678")
            resp = self.client.post(f"/api/v1/study-areas/{self.sa.slug}/preparation/retry/")
            self.assertEqual(resp.status_code, 202)
            data = resp.json()
            self.assertNotEqual(data["preparation_id"], prep.id)
            self.assertEqual(data["retry_count"], 2)

    @patch("apps.geography.preparation.routing_verifier.route_pedestrian")
    def test_run_preparation_pipeline_success(self, mock_route):
        """Running preparation pipeline to completion updates StudyArea to READY when all components are present."""
        from django.contrib.gis.geos import Point
        from apps.accessibility.models import GridCell, PopulationDataset
        from apps.geography.models import ImportBatch, OSMFeature

        # 1. Provision an OSM feature intersecting the study area
        batch = ImportBatch.objects.create(
            source_kind=ImportBatch.SourceKind.OVERPASS,
            source_url="https://overpass-api.de/api/interpreter",
            status=ImportBatch.Status.SUCCEEDED,
        )
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=555111,
            feature_class="amenity",
            category=OSMFeature.Category.PARKS,
            name="Sector Green Park",
            geometry=Point(77.36, 28.61, srid=4326),
            source_batch=batch,
        )

        # 2. Provision population dataset and grid cell
        pop_ds = PopulationDataset.objects.create(
            name="GHS-POP 2025 Test",
            product="ghs_pop",
            reference_epoch=2025,
            epoch_kind="projection",
            native_crs="EPSG:54009",
            native_resolution_m=100,
            raw_file_sha256="fakehash12345",
            source_batch=batch,
        )
        cell_poly = Polygon.from_bbox((77.355, 28.605, 77.365, 28.615))
        GridCell.objects.create(
            study_area=self.sa,
            population_source=pop_ds,
            grid_key="test_cell_1",
            geometry=cell_poly,
            population_count=120.0,
            raw_population=120.0,
            cell_area_m2=10000.0,
            col=0,
            row=0,
        )

        # Mock route pedestrian success
        mock_route.return_value = RouteResult(
            duration_seconds=120.0,
            distance_metres=150.0,
            shape="fake_shape",
            legs=[],
            raw={},
        )

        prep = StudyAreaPreparation.objects.create(
            study_area=self.sa,
            owner=self.user,
            status=StudyAreaPreparation.Status.PENDING,
            stage=StudyAreaPreparation.Stage.QUEUED,
        )

        # Run pipeline
        res_prep = run_preparation_pipeline(prep.id)
        self.assertEqual(res_prep.status, StudyAreaPreparation.Status.SUCCEEDED)
        self.assertEqual(res_prep.stage, StudyAreaPreparation.Stage.COMPLETED)
        self.assertEqual(res_prep.progress_pct, 100)

        self.sa.refresh_from_db()
        self.assertEqual(self.sa.status, StudyArea.Status.READY)

    @patch("apps.geography.preparation.routing_verifier.route_pedestrian")
    def test_run_preparation_pipeline_partial_when_some_components_unready(self, mock_route):
        """Pipeline marks PARTIAL when routing is verified but feature layers are absent."""
        mock_route.return_value = RouteResult(
            duration_seconds=120.0,
            distance_metres=150.0,
            shape="fake_shape",
            legs=[],
            raw={},
        )

        prep = StudyAreaPreparation.objects.create(
            study_area=self.sa,
            owner=self.user,
            status=StudyAreaPreparation.Status.PENDING,
            stage=StudyAreaPreparation.Stage.QUEUED,
        )

        res_prep = run_preparation_pipeline(prep.id)
        self.assertEqual(res_prep.status, StudyAreaPreparation.Status.PARTIAL)
        self.assertEqual(res_prep.stage, StudyAreaPreparation.Stage.COMPLETED)

        self.sa.refresh_from_db()
        self.assertEqual(self.sa.status, StudyArea.Status.PARTIALLY_READY)
