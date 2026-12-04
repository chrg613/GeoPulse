"""Tests for Multi-Region UI integration and template rendering (Phase 2F Gate F4)."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import Client, TestCase
from django.urls import reverse

from apps.geography.models import RegionalDataArtifact, StudyArea, StudyAreaDatasetLink

User = get_user_model()


class MultiRegionUITests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(username="urban_planner", password="password123")

        poly = Polygon.from_bbox((77.35, 28.60, 77.38, 28.63))
        self.sa = StudyArea.objects.create(
            name="Noida Sector 62 Pilot",
            slug="noida-sector-62",
            boundary=MultiPolygon(poly),
            status=StudyArea.Status.READY,
            area_km2=4.35,
        )

    def test_add_study_area_page_renders(self):
        """GET /study-areas/add/ renders location search and boundary preview UI."""
        resp = self.client.get(reverse("add_study_area"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Location Discovery")
        self.assertContains(resp, "previewMap")
        self.assertContains(resp, "locationSearchInput")
        self.assertContains(resp, "Confirm")

    def test_data_quality_page_renders_regional_artifacts(self):
        """GET /data/ renders Regional Data Artifacts & Storage Inventory."""
        # Create a sample artifact and link
        art = RegionalDataArtifact.objects.create(
            artifact_type=RegionalDataArtifact.ArtifactType.POPULATION_TILE,
            name="GHS-POP Northern Zone Tile",
            file_path="data/raw/population/ghs_test.tif",
            file_size_bytes=1024 * 1024 * 50,
            license_name="CC BY 4.0",
            attribution="JRC",
            status=RegionalDataArtifact.Status.READY,
        )
        StudyAreaDatasetLink.objects.create(
            study_area=self.sa,
            artifact=art,
            role="population_source",
            is_active=True,
        )

        resp = self.client.get(reverse("data_quality"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Regional Data Artifacts")
        self.assertContains(resp, "GHS-POP Northern Zone Tile")
        self.assertContains(resp, "POPULATION_SOURCE")

    def test_private_study_area_not_leaked_in_selector(self):
        """Private StudyArea is visible only to owner in the top command bar selector."""
        other_user = User.objects.create_user(username="other_analyst", password="password123")
        poly2 = Polygon.from_bbox((77.30, 28.50, 77.32, 28.52))
        private_sa = StudyArea.objects.create(
            name="Confidential Private AOI",
            slug="confidential-private-aoi",
            boundary=MultiPolygon(poly2),
            owner=self.user,
            status=StudyArea.Status.CREATED,
        )

        # Anonymous user should NOT see private study area in dropdown
        resp_anon = self.client.get(reverse("overview"))
        self.assertNotContains(resp_anon, "Confidential Private AOI")

        # Other user should NOT see private study area
        self.client.force_login(other_user)
        resp_other = self.client.get(reverse("overview"))
        self.assertNotContains(resp_other, "Confidential Private AOI")

        # Owner DOES see private study area
        self.client.force_login(self.user)
        resp_owner = self.client.get(reverse("overview"))
        self.assertContains(resp_owner, "Confidential Private AOI")
