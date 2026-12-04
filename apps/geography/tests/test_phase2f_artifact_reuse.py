"""Unit tests for regional data artifact provisioning, multi-tile raster support, and routing verification (Gate F3)."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pyproj
import rasterio
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.test import TestCase, override_settings
from rasterio.crs import CRS
from rasterio.transform import from_bounds

from apps.accessibility.models import GridCell, PopulationDataset
from apps.geography.models import (
    ImportBatch,
    OSMFeature,
    RegionalDataArtifact,
    StudyArea,
    StudyAreaDatasetLink,
    StudyAreaPreparation,
)
from apps.geography.preparation.artifacts import (
    discover_and_register_local_artifacts,
    find_covering_artifacts,
    link_artifacts_to_study_area,
)
from apps.geography.preparation.population import (
    MultiTilePopulationService,
    find_intersecting_population_tiles,
)
from apps.geography.preparation.routing_verifier import verify_routing_coverage
from apps.geography.preparation.service import run_preparation_pipeline
from apps.geography.routing import RouteResult, ValhallaHTTPError

User = get_user_model()


class RegionalArtifactProvisioningTests(TestCase):
    def setUp(self):
        # 0. Provision isolated temporary artifact directory so CI never depends on gitignored data/
        self._temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp_dir.cleanup)
        base_dir = Path(self._temp_dir.name)

        pbf_path = base_dir / "data/raw/pbf/northern-zone-latest.osm.pbf"
        pbf_path.parent.mkdir(parents=True, exist_ok=True)
        pbf_path.write_bytes(b"synthetic-osm-pbf")

        valhalla_path = base_dir / "data/valhalla/custom_files/valhalla_tiles.tar"
        valhalla_path.parent.mkdir(parents=True, exist_ok=True)
        valhalla_path.write_bytes(b"synthetic-valhalla-tiles")

        pop_path = base_dir / "data/raw/population/GHS_POP_E2025_GLOBE_R2023A_54009_100_V1_0_R6_C26.tif"
        pop_path.parent.mkdir(parents=True, exist_ok=True)
        to_moll = pyproj.Transformer.from_crs("EPSG:4326", "ESRI:54009", always_xy=True)
        xmin, ymin = to_moll.transform(77.20, 28.45)
        xmax, ymax = to_moll.transform(77.50, 28.75)
        data = np.full((10, 10), 100.0, dtype=np.float32)
        with rasterio.open(
            pop_path,
            "w",
            driver="GTiff",
            height=10,
            width=10,
            count=1,
            dtype=data.dtype,
            crs=CRS.from_string("ESRI:54009"),
            transform=from_bounds(xmin, ymin, xmax, ymax, 10, 10),
            nodata=-200.0,
        ) as dst:
            dst.write(data, 1)

        self._override = override_settings(BASE_DIR=base_dir)
        self._override.enable()
        self.addCleanup(self._override.disable)

        # 1. Discover local artifacts on disk
        discover_and_register_local_artifacts()

        # 2. Create StudyArea in NCR (Noida Sector 18)
        poly_noida = Polygon.from_bbox((77.320, 28.565, 77.328, 28.575))
        self.sa_noida = StudyArea.objects.create(
            name="Noida Sector 18",
            slug="noida-sector-18",
            boundary=MultiPolygon(poly_noida),
            status=StudyArea.Status.CREATED,
            area_km2=0.85,
        )

        # 3. Create StudyArea outside NCR (e.g. Mumbai)
        poly_mumbai = Polygon.from_bbox((72.82, 18.95, 72.85, 18.98))
        self.sa_mumbai = StudyArea.objects.create(
            name="Mumbai Colaba",
            slug="mumbai-colaba",
            boundary=MultiPolygon(poly_mumbai),
            status=StudyArea.Status.CREATED,
            area_km2=1.2,
        )

    def test_local_artifacts_registered(self):
        """Discovered regional artifacts are registered with appropriate metadata."""
        artifacts = RegionalDataArtifact.objects.all()
        types = set(artifacts.values_list("artifact_type", flat=True))
        self.assertIn(RegionalDataArtifact.ArtifactType.OSM_EXTRACT, types)
        self.assertIn(RegionalDataArtifact.ArtifactType.POPULATION_TILE, types)
        self.assertIn(RegionalDataArtifact.ArtifactType.VALHALLA_GRAPH, types)

        pop_art = RegionalDataArtifact.objects.filter(
            artifact_type=RegionalDataArtifact.ArtifactType.POPULATION_TILE
        ).first()
        self.assertIsNotNone(pop_art)
        self.assertEqual(pop_art.license_name, "CC BY 4.0")
        self.assertIn("JRC", pop_art.attribution)
        self.assertEqual(pop_art.status, RegionalDataArtifact.Status.READY)

    def test_covering_artifacts_for_ncr_study_area(self):
        """Noida StudyArea correctly matches Northern Zone PBF, GHS-POP R6_C26, and Valhalla graph."""
        covering = find_covering_artifacts(self.sa_noida)
        self.assertGreater(len(covering["osm"]), 0)
        self.assertGreater(len(covering["population"]), 0)
        self.assertGreater(len(covering["routing"]), 0)

        # Linking
        links = link_artifacts_to_study_area(self.sa_noida, covering)
        self.assertGreater(len(links), 0)
        roles = {l.role for l in links}
        self.assertIn("osm_source", roles)
        self.assertIn("population_source", roles)
        self.assertIn("routing_graph", roles)

    def test_covering_artifacts_for_out_of_region_study_area(self):
        """StudyArea in Mumbai does NOT match NCR Valhalla graph."""
        covering = find_covering_artifacts(self.sa_mumbai)
        # NCR Valhalla graph extent does NOT cover Mumbai
        self.assertEqual(len(covering["routing"]), 0)

    @patch("apps.geography.preparation.routing_verifier.route_pedestrian")
    def test_routing_coverage_verification_inside_bounds(self, mock_route):
        """Routing check succeeds for area inside active graph bounds."""
        mock_route.return_value = RouteResult(
            duration_seconds=95.0,
            distance_metres=110.0,
            shape="abc",
            legs=[],
            raw={},
        )
        is_covered, msg, details = verify_routing_coverage(self.sa_noida)
        self.assertTrue(is_covered)
        self.assertIn("verified", msg.lower())
        self.assertTrue(details.get("snapped"))

    @patch("apps.geography.preparation.routing_verifier.route_pedestrian")
    def test_routing_coverage_verification_outside_bounds(self, mock_route):
        """Routing check marks out of bounds when Valhalla raises HTTP 400 No suitable edges."""
        mock_route.side_effect = ValhallaHTTPError(
            status_code=400,
            body='{"error_code":171,"error":"No suitable edges near location","status_code":400}',
        )
        is_covered, msg, details = verify_routing_coverage(self.sa_mumbai)
        self.assertFalse(is_covered)
        self.assertIn("outside", msg.lower())

    def test_artifact_reuse_across_multiple_study_areas(self):
        """Two separate StudyAreas in the same region share the same RegionalDataArtifact records."""
        poly2 = Polygon.from_bbox((77.360, 28.610, 77.370, 28.620))
        sa_second = StudyArea.objects.create(
            name="Indirapuram AOI",
            slug="indirapuram-aoi",
            boundary=MultiPolygon(poly2),
            status=StudyArea.Status.CREATED,
        )

        covering1 = find_covering_artifacts(self.sa_noida)
        covering2 = find_covering_artifacts(sa_second)

        # The pop artifact used by both must be identical
        pop_art_ids1 = {a.id for a in covering1["population"]}
        pop_art_ids2 = {a.id for a in covering2["population"]}
        self.assertTrue(pop_art_ids1.intersection(pop_art_ids2))

        # Links reference the exact same RegionalDataArtifact instances
        link_artifacts_to_study_area(self.sa_noida, covering1)
        link_artifacts_to_study_area(sa_second, covering2)

        noida_pop_link = StudyAreaDatasetLink.objects.get(study_area=self.sa_noida, role="population_source")
        second_pop_link = StudyAreaDatasetLink.objects.get(study_area=sa_second, role="population_source")
        self.assertEqual(noida_pop_link.artifact_id, second_pop_link.artifact_id)

    @patch("apps.geography.preparation.routing_verifier.route_pedestrian")
    def test_pipeline_idempotency_on_repeated_runs(self, mock_route):
        """Re-running preparation pipeline on an already prepared StudyArea retains READY without duplicating cells."""
        mock_route.return_value = RouteResult(
            duration_seconds=50.0,
            distance_metres=60.0,
            shape="abc",
            legs=[],
            raw={},
        )

        # Seed minimal features and cells for sa_noida
        batch = ImportBatch.objects.create(
            source_kind=ImportBatch.SourceKind.OVERPASS,
            source_url="https://overpass-api.de/api/interpreter",
            status=ImportBatch.Status.SUCCEEDED,
        )
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=98765,
            feature_class="amenity",
            category=OSMFeature.Category.PARKS,
            geometry=Point(77.324, 28.570, srid=4326),
            source_batch=batch,
        )
        pop_ds = PopulationDataset.objects.create(
            name="GHS-POP 2025",
            product="ghs_pop",
            reference_epoch=2025,
            epoch_kind="projection",
            native_crs="EPSG:54009",
            native_resolution_m=100,
            raw_file_sha256="checksum12345",
            source_batch=batch,
        )
        GridCell.objects.create(
            study_area=self.sa_noida,
            population_source=pop_ds,
            grid_key="noida_18_c1_r1",
            geometry=Polygon.from_bbox((77.321, 28.566, 77.327, 28.574)),
            population_count=250.0,
            raw_population=250.0,
            cell_area_m2=10000.0,
            col=1,
            row=1,
        )

        prep1 = StudyAreaPreparation.objects.create(
            study_area=self.sa_noida,
            status=StudyAreaPreparation.Status.PENDING,
            stage=StudyAreaPreparation.Stage.QUEUED,
        )
        res1 = run_preparation_pipeline(prep1.id)
        self.assertEqual(res1.status, StudyAreaPreparation.Status.SUCCEEDED)
        self.sa_noida.refresh_from_db()
        self.assertEqual(self.sa_noida.status, StudyArea.Status.READY)
        initial_cell_count = GridCell.objects.filter(study_area=self.sa_noida).count()

        # Run pipeline again
        prep2 = StudyAreaPreparation.objects.create(
            study_area=self.sa_noida,
            status=StudyAreaPreparation.Status.PENDING,
            stage=StudyAreaPreparation.Stage.QUEUED,
        )
        res2 = run_preparation_pipeline(prep2.id)
        self.assertEqual(res2.status, StudyAreaPreparation.Status.SUCCEEDED)
        # Ensure cell count did not duplicate
        self.assertEqual(GridCell.objects.filter(study_area=self.sa_noida).count(), initial_cell_count)
