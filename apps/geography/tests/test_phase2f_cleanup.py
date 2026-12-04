"""Tests for cleanup_artifacts management command (Phase 2F Gate F4)."""

from __future__ import annotations

import io
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from apps.geography.models import RegionalDataArtifact, StudyArea, StudyAreaDatasetLink


class CleanupArtifactsCommandTests(TestCase):
    def setUp(self):
        self.out = io.StringIO()

    def test_dry_run_default(self):
        """cleanup_artifacts defaults to dry-run and does not delete records."""
        # Create a stale unreferenced artifact
        art = RegionalDataArtifact.objects.create(
            artifact_type=RegionalDataArtifact.ArtifactType.OSM_EXTRACT,
            name="Temporary Test Extract",
            file_path="data/raw/pbf/test_temp.osm.pbf",
            file_size_bytes=1024 * 1024 * 5,
            status=RegionalDataArtifact.Status.STALE,
        )

        call_command("cleanup_artifacts", stdout=self.out)
        output = self.out.getvalue()
        self.assertIn("Mode: DRY-RUN", output)
        self.assertIn("Temporary Test Extract", output)
        self.assertIn("Would delete", output)

        # Artifact should still exist in DB because it was a dry-run
        self.assertTrue(RegionalDataArtifact.objects.filter(pk=art.pk).exists())

    def test_active_referenced_artifact_protected(self):
        """Artifacts with active StudyAreaDatasetLink are protected from deletion."""
        from django.contrib.gis.geos import MultiPolygon, Polygon

        poly = Polygon.from_bbox((77.30, 28.50, 77.35, 28.55))
        sa = StudyArea.objects.create(
            name="Active Protected StudyArea",
            slug="active-protected-sa",
            boundary=MultiPolygon(poly),
        )
        art = RegionalDataArtifact.objects.create(
            artifact_type=RegionalDataArtifact.ArtifactType.POPULATION_TILE,
            name="Protected Population Tile",
            file_path="data/raw/population/protected_tile.tif",
            file_size_bytes=1024 * 1024 * 20,
            status=RegionalDataArtifact.Status.READY,
        )
        StudyAreaDatasetLink.objects.create(
            study_area=sa,
            artifact=art,
            role="population_source",
            is_active=True,
        )

        call_command("cleanup_artifacts", "--execute", stdout=self.out)
        output = self.out.getvalue()
        self.assertIn("ACTIVE", output)
        self.assertTrue(RegionalDataArtifact.objects.filter(pk=art.pk).exists())
