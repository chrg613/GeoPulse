"""Automated tests for the population raster ingestion pipeline in GeoPulse.

All tests use synthetic GeoTIFF fixtures created on the fly in temporary directories.
No live external API calls or network downloads are made during these tests.
"""

import hashlib
import tempfile
from pathlib import Path

import numpy as np
import pyproj
import rasterio
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.core.management import call_command
from django.test import TestCase
from rasterio.crs import CRS
from rasterio.transform import from_origin
from shapely.geometry import box
from shapely.ops import transform as shapely_transform

from apps.accessibility.exceptions import (
    RasterChecksumMismatchError,
    RasterCRSError,
    RasterFileNotFoundError,
    StudyAreaNotFoundError,
)
from apps.accessibility.models import GridCell, PopulationDataset
from apps.accessibility.population.constants import (
    GHS_POP_2025_EPOCH,
    GHS_POP_2025_EPOCH_KIND,
    GHS_POP_CITATION,
    GHS_POP_DISCLOSURE,
    GHS_POP_LICENSE,
    GHS_POP_NATIVE_CRS,
    GHS_POP_NATIVE_RESOLUTION_M,
    GHS_POP_NODATA,
    GHS_POP_PRODUCT_NAME,
    GHS_POP_PUBLISHER,
    GHS_POP_SOURCE_URL,
)
from apps.accessibility.population.service import (
    PopulationIngestionService,
    compute_file_sha256,
)
from apps.geography.models import ImportBatch, StudyArea


def _create_synthetic_raster(
    file_path: Path,
    data: np.ndarray,
    origin_x: float = 7152000.0,
    origin_y: float = 3482000.0,
    pixel_size: float = 100.0,
    crs: str = "ESRI:54009",
    nodata: float = GHS_POP_NODATA,
) -> None:
    """Create a synthetic GeoTIFF raster in EPSG:54009 (Mollweide)."""
    height, width = data.shape
    transform = from_origin(origin_x, origin_y, pixel_size, pixel_size)
    with rasterio.open(
        file_path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=1,
        dtype=data.dtype,
        crs=CRS.from_string(crs),
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(data, 1)


class PopulationIngestionTests(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.raster_dir = Path(self.temp_dir.name)

        # Noida Mollweide origin coordinates
        self.origin_x = 7152000.0
        self.origin_y = 3482000.0
        self.pixel_size = 100.0

        # Create a 4x4 synthetic raster:
        # Row 0: [ 100.0,  50.0,   0.0, -200.0 ]   (positive, positive, zero, NoData)
        # Row 1: [  80.0, 120.0,  10.0,   25.0 ]   (all positive)
        # Row 2: [   0.0,   0.0,  40.0, -200.0 ]   (zero, zero, positive, NoData)
        # Row 3: [-200.0,  60.0,  70.0,   90.0 ]   (NoData, positive, positive, positive)
        self.data_4x4 = np.array(
            [
                [100.0, 50.0, 0.0, -200.0],
                [80.0, 120.0, 10.0, 25.0],
                [0.0, 0.0, 40.0, -200.0],
                [-200.0, 60.0, 70.0, 90.0],
            ],
            dtype=np.float32,
        )

        self.raster_path = self.raster_dir / "test_ghs_pop_mollweide.tif"
        _create_synthetic_raster(
            self.raster_path,
            self.data_4x4,
            origin_x=self.origin_x,
            origin_y=self.origin_y,
            pixel_size=self.pixel_size,
        )

        # Coordinate transformer to build a study area matching the raster pixels
        to_wgs84 = pyproj.Transformer.from_crs(
            "ESRI:54009", "EPSG:4326", always_xy=True
        )

        # Case A: Study area that fully encloses columns 0..2 of rows 0..2
        # (x from 7152000 to 7152300, y from 3481700 to 3482000)
        box_full_moll = box(
            self.origin_x,
            self.origin_y - 3 * self.pixel_size,
            self.origin_x + 3 * self.pixel_size,
            self.origin_y,
        )
        box_full_wgs84 = shapely_transform(to_wgs84.transform, box_full_moll)
        poly_full = Polygon(
            list(box_full_wgs84.exterior.coords),
            srid=4326,
        )
        self.study_area_full = StudyArea.objects.create(
            name="Noida Sector 62 Enclosing",
            slug="noida-sec-62-enclosing",
            boundary=MultiPolygon(poly_full, srid=4326),
        )

        # Case B: Study area that partially cuts through row 0 and column 0
        # (x from 7152050 to 7152250 -> half of col 0 and half of col 2)
        box_partial_moll = box(
            self.origin_x + 50.0,
            self.origin_y - 250.0,
            self.origin_x + 250.0,
            self.origin_y - 50.0,
        )
        box_partial_wgs84 = shapely_transform(
            to_wgs84.transform, box_partial_moll
        )
        poly_partial = Polygon(
            list(box_partial_wgs84.exterior.coords),
            srid=4326,
        )
        self.study_area_partial = StudyArea.objects.create(
            name="Noida Sector 62 Partial Boundary",
            slug="noida-sec-62-partial",
            boundary=MultiPolygon(poly_partial, srid=4326),
        )

        self.service = PopulationIngestionService()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_positive_and_zero_population_cells_and_nodata_skipping(self):
        """Verify valid positive population, true zeros, and NoData skipping."""
        result = self.service.run(
            study_area_slug=self.study_area_full.slug,
            raster_path=self.raster_path,
        )

        self.assertEqual(result.dataset.product, GHS_POP_PRODUCT_NAME)
        self.assertEqual(result.dataset.reference_epoch, GHS_POP_2025_EPOCH)
        self.assertEqual(result.dataset.epoch_kind, GHS_POP_2025_EPOCH_KIND)
        self.assertEqual(result.dataset.publisher, GHS_POP_PUBLISHER)

        # In columns 0..2 of rows 0..2:
        # (0,0): 100.0, (0,1): 50.0,  (0,2): 0.0 (zero preserved)
        # (1,0):  80.0, (1,1): 120.0, (1,2): 10.0
        # (2,0):   0.0, (2,1):   0.0, (2,2): 40.0 (zeros preserved)
        # Total valid cells = 9 (no NoData inside this 3x3 window)
        cells = GridCell.objects.filter(study_area=self.study_area_full)
        self.assertEqual(cells.count(), 9)

        # Check positive cell
        cell_100 = cells.get(col=0, row=0)
        self.assertAlmostEqual(cell_100.population_count, 100.0, places=3)
        self.assertAlmostEqual(cell_100.raw_population, 100.0, places=3)
        self.assertAlmostEqual(cell_100.area_fraction, 1.0, places=4)
        self.assertGreater(cell_100.cell_area_m2, 0)

        # Check true zero-population cells (must NOT be omitted)
        zero_cells = cells.filter(population_count=0.0)
        self.assertEqual(zero_cells.count(), 3)  # (0,2), (2,0), (2,1)
        for zc in zero_cells:
            self.assertEqual(zc.raw_population, 0.0)
            self.assertAlmostEqual(zc.area_fraction, 1.0, places=4)

        # Check total population sum matches expected
        expected_total = 100.0 + 50.0 + 0.0 + 80.0 + 120.0 + 10.0 + 0.0 + 0.0 + 40.0
        self.assertAlmostEqual(result.total_population, expected_total, places=2)

        # Verify ImportBatch was updated to SUCCEEDED
        batch = result.dataset.source_batch
        self.assertEqual(batch.status, ImportBatch.Status.SUCCEEDED)
        self.assertEqual(batch.feature_count, 9)
        self.assertIn("GHS-POP", batch.attribution)

    def test_area_weighted_boundary_allocation(self):
        """Verify boundary cells have population allocated by exact intersecting area fraction."""
        result = self.service.run(
            study_area_slug=self.study_area_partial.slug,
            raster_path=self.raster_path,
        )

        cells = GridCell.objects.filter(study_area=self.study_area_partial)
        self.assertGreater(cells.count(), 0)

        # In study_area_partial, pixel (col 0, row 0) has raw_value = 100.0.
        # Its x extends from 7152000 to 7152100, y from 3481900 to 3482000.
        # The partial study area covers x from 7152050 to 7152250, y from 3481750 to 3481950.
        # For pixel (0,0):
        # x overlap is 7152050 to 7152100 (50 m)
        # y overlap is 3481900 to 3481950 (50 m)
        # Overlapping area fraction should be ~ 0.25 (50x50 / 100x100)
        cell_0_0 = cells.get(col=0, row=0)
        self.assertAlmostEqual(cell_0_0.raw_population, 100.0, places=3)
        self.assertAlmostEqual(cell_0_0.area_fraction, 0.25, delta=0.05)
        self.assertAlmostEqual(
            cell_0_0.population_count, 100.0 * cell_0_0.area_fraction, places=2
        )

        # Raw population must remain 100.0 (preserved native count)
        self.assertEqual(cell_0_0.raw_population, 100.0)

    def test_nodata_cells_skipped_when_intersecting(self):
        """Verify NoData sentinel cells (-200.0) are skipped and not stored with pop=0."""
        # Create a study area over row 0, cols 2..3 (col 3 is NoData -200.0)
        to_wgs84 = pyproj.Transformer.from_crs(
            "ESRI:54009", "EPSG:4326", always_xy=True
        )
        box_nodata_moll = box(
            self.origin_x + 2 * self.pixel_size,
            self.origin_y - self.pixel_size,
            self.origin_x + 4 * self.pixel_size,
            self.origin_y,
        )
        box_wgs84 = shapely_transform(to_wgs84.transform, box_nodata_moll)
        poly = Polygon(list(box_wgs84.exterior.coords), srid=4326)
        sa = StudyArea.objects.create(
            name="NoData Test Area",
            slug="nodata-test-area",
            boundary=MultiPolygon(poly, srid=4326),
        )

        result = self.service.run(
            study_area_slug=sa.slug,
            raster_path=self.raster_path,
        )

        # Col 2 is 0.0 (stored), Col 3 is -200.0 (skipped)
        cells = GridCell.objects.filter(study_area=sa)
        self.assertEqual(cells.count(), 1)
        self.assertEqual(cells.first().col, 2)
        self.assertGreaterEqual(result.nodata_cells_skipped, 1)

    def test_deterministic_cell_identities(self):
        """Verify grid_key is deterministic and stable."""
        result = self.service.run(
            study_area_slug=self.study_area_full.slug,
            raster_path=self.raster_path,
        )

        cell = GridCell.objects.get(
            study_area=self.study_area_full, col=1, row=1
        )
        expected_key = (
            f"{self.study_area_full.slug}_pop{result.dataset.pk}_c1_r1"
        )
        self.assertEqual(cell.grid_key, expected_key)

    def test_reimport_idempotency(self):
        """Verify re-importing the same raster is completely idempotent."""
        # Run 1
        res1 = self.service.run(
            study_area_slug=self.study_area_full.slug,
            raster_path=self.raster_path,
        )
        self.assertEqual(res1.cells_created, 9)
        self.assertEqual(res1.cells_updated, 0)
        self.assertEqual(res1.cells_unchanged, 0)

        initial_count = GridCell.objects.filter(
            study_area=self.study_area_full
        ).count()
        self.assertEqual(initial_count, 9)

        # Run 2 (identical file)
        res2 = self.service.run(
            study_area_slug=self.study_area_full.slug,
            raster_path=self.raster_path,
        )
        self.assertEqual(res2.cells_created, 0)
        self.assertEqual(res2.cells_updated, 0)
        self.assertEqual(res2.cells_unchanged, 9)

        # GridCell count must remain strictly constant
        final_count = GridCell.objects.filter(
            study_area=self.study_area_full
        ).count()
        self.assertEqual(final_count, initial_count)

    def test_checksum_verification_failure(self):
        """Verify that a mismatched expected_sha256 raises an error before processing."""
        bogus_sha = "0" * 64
        with self.assertRaises(RasterChecksumMismatchError):
            self.service.run(
                study_area_slug=self.study_area_full.slug,
                raster_path=self.raster_path,
                expected_sha256=bogus_sha,
            )

        # No database records should have been created
        self.assertEqual(GridCell.objects.count(), 0)

    def test_raster_file_not_found(self):
        """Verify appropriate exception when raster file does not exist."""
        non_existent = self.raster_dir / "does_not_exist.tif"
        with self.assertRaises(RasterFileNotFoundError):
            self.service.run(
                study_area_slug=self.study_area_full.slug,
                raster_path=non_existent,
            )

    def test_study_area_not_found(self):
        """Verify appropriate exception when StudyArea does not exist."""
        with self.assertRaises(StudyAreaNotFoundError):
            self.service.run(
                study_area_slug="non-existent-study-area",
                raster_path=self.raster_path,
            )

    def test_crs_mismatch_raises_error(self):
        """Verify that an unexpected CRS raises RasterCRSError."""
        # Create a synthetic raster in EPSG:3857 (Web Mercator)
        bad_crs_path = self.raster_dir / "bad_crs.tif"
        _create_synthetic_raster(
            bad_crs_path,
            self.data_4x4,
            origin_x=0.0,
            origin_y=0.0,
            crs="EPSG:3857",
        )

        with self.assertRaises(RasterCRSError):
            self.service.run(
                study_area_slug=self.study_area_full.slug,
                raster_path=bad_crs_path,
                native_crs="EPSG:54009",  # expects Mollweide
            )

    def test_management_command_import_population(self):
        """Test the import_population management command end-to-end."""
        file_sha256 = compute_file_sha256(self.raster_path)
        call_command(
            "import_population",
            study_area_slug=self.study_area_full.slug,
            raster_path=str(self.raster_path),
            expected_sha256=file_sha256,
        )

        dataset = PopulationDataset.objects.get(raw_file_sha256=file_sha256)
        self.assertEqual(dataset.reference_epoch, GHS_POP_2025_EPOCH)
        self.assertEqual(dataset.epoch_kind, GHS_POP_2025_EPOCH_KIND)
        self.assertEqual(
            GridCell.objects.filter(study_area=self.study_area_full).count(), 9
        )
