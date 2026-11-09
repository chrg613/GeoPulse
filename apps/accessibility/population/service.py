"""Population raster ingestion service for GeoPulse.

This module ingests GHS-POP R2023A (and future compatible) raster files into the
``GridCell`` / ``PopulationDataset`` schema.

Design rules implemented here
------------------------------
1. The raw raster file is **never modified**; it is treated as an immutable snapshot.
2. NoData cells (sentinel value -200.0 for GHS-POP) are **skipped**; they are not
   stored with population = 0.  Zero-population cells (valid raster value == 0.0)
   ARE stored because they represent inhabited-but-empty pixels (parks, roads, water
   mapped within the study area).
3. No bilinear interpolation.  Population counts must remain additive integers/floats;
   we read raw pixel values with ``resampling=Resampling.nearest`` and never resample
   to a different grid.
4. Area-weighted allocation for boundary pixels is performed in EPSG:32643 (UTM
   Zone 43N) so that intersection areas are in square metres.
5. All geometry stored in the database is in EPSG:4326 for interchange consistency
   with the rest of GeoPulse.
6. Repeat imports of the same file (same SHA-256) are idempotent: existing
   ``GridCell`` rows identified by (study_area, population_source, col, row) are
   skipped (unchanged) or updated (changed population).
"""

from __future__ import annotations

import hashlib
import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from django.conf import settings
from django.contrib.gis.geos import GEOSGeometry, Polygon as GEOSPolygon
from django.db import transaction
from django.utils import timezone
from rasterio.crs import CRS
from rasterio.warp import transform_bounds
from shapely.geometry import box, mapping, shape
from shapely.ops import transform as shapely_transform
import pyproj

from apps.accessibility.exceptions import (
    PopulationDatabaseError,
    PopulationIngestionError,
    RasterChecksumMismatchError,
    RasterCRSError,
    RasterFileNotFoundError,
    RasterNoValidCellsError,
    StudyAreaNotFoundError,
)
from apps.accessibility.models import GridCell, PopulationDataset
from apps.accessibility.population.constants import (
    ANALYSIS_CRS,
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
from apps.geography.models import ImportBatch, StudyArea

logger = logging.getLogger(__name__)


@dataclass
class PopulationIngestionResult:
    """Summary of one completed population raster ingestion run.

    Invariant: cells_processed == cells_created + cells_updated + cells_unchanged.
    """

    dataset: PopulationDataset
    cells_processed: int
    cells_created: int
    cells_updated: int
    cells_unchanged: int
    nodata_cells_skipped: int
    total_population: float
    duration_seconds: float
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def compute_file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file without reading it all into memory."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):  # 1 MiB chunks
            h.update(chunk)
    return h.hexdigest()


def _normalize_crs(crs_str: str) -> str:
    """Normalize CRS strings for pyproj compatibility (e.g. EPSG:54009 -> ESRI:54009)."""
    normalized = str(crs_str).strip()
    if normalized.upper() in {"EPSG:54009", "54009"}:
        return "ESRI:54009"
    return normalized


def _make_transformer(src_crs: str, dst_crs: str) -> pyproj.Transformer:
    """Return a pyproj Transformer (always_xy=True for consistent lon/lat ordering)."""
    return pyproj.Transformer.from_crs(
        _normalize_crs(src_crs), _normalize_crs(dst_crs), always_xy=True
    )


def _pixel_box_in_src_crs(
    transform: "rasterio.transform.Affine",
    col: int,
    row: int,
) -> tuple[float, float, float, float]:
    """Return (xmin, ymin, xmax, ymax) of one pixel in the raster's native CRS."""
    xmin, ymax = transform * (col, row)
    xmax, ymin = transform * (col + 1, row + 1)
    return xmin, ymin, xmax, ymax


def _pixel_polygon_wgs84(
    col: int,
    row: int,
    raster_transform: "rasterio.transform.Affine",
    to_wgs84: pyproj.Transformer,
) -> tuple[GEOSGeometry, Any]:
    """Return the native pixel footprint as (GEOSGeometry, shapely_geom) in EPSG:4326."""
    xmin, ymin, xmax, ymax = _pixel_box_in_src_crs(raster_transform, col, row)
    shapely_box = box(xmin, ymin, xmax, ymax)
    shapely_wgs84 = shapely_transform(to_wgs84.transform, shapely_box)
    return GEOSGeometry(shapely_wgs84.wkt, srid=4326), shapely_wgs84


class PopulationIngestionService:
    """Ingest a population raster tile into the GridCell / PopulationDataset schema.

    Usage::

        service = PopulationIngestionService()
        result = service.run(
            study_area_slug="noida-sector-62",
            raster_path=Path("data/raw/population/GHS_POP_E2025_...tif"),
        )
    """

    def __init__(
        self,
        raw_data_dir: Path | None = None,
        nodata_value: float = GHS_POP_NODATA,
    ) -> None:
        base_dir = getattr(settings, "BASE_DIR", Path.cwd())
        self.raw_data_dir = raw_data_dir or (
            Path(base_dir) / "data" / "raw" / "population"
        )
        self.nodata_value = nodata_value

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def run(
        self,
        study_area_slug: str,
        raster_path: Path,
        *,
        # GHS-POP R2023A defaults – callers may override for other products
        product: str = GHS_POP_PRODUCT_NAME,
        publisher: str = GHS_POP_PUBLISHER,
        reference_epoch: int = GHS_POP_2025_EPOCH,
        epoch_kind: str = GHS_POP_2025_EPOCH_KIND,
        native_resolution_m: int = GHS_POP_NATIVE_RESOLUTION_M,
        native_crs: str = GHS_POP_NATIVE_CRS,
        source_url: str = GHS_POP_SOURCE_URL,
        citation: str = GHS_POP_CITATION,
        license_name: str = GHS_POP_LICENSE,
        expected_sha256: str | None = None,
    ) -> PopulationIngestionResult:
        """Execute the full ingestion pipeline for one raster tile.

        Args:
            study_area_slug: Unique slug of the target ``StudyArea``.
            raster_path: Absolute path to the source GeoTIFF.
            product: Product identifier (default: ``GHS_POP_PRODUCT_NAME``).
            publisher: Publisher identifier (default: ``GHS_POP_PUBLISHER``).
            reference_epoch: Reference year of the population data.
            epoch_kind: ``"estimate"`` or ``"projection"``.
            native_resolution_m: Nominal pixel size of the source raster in metres.
            native_crs: EPSG string of the source raster CRS.
            source_url: Official download page URL.
            citation: Full bibliographic citation (required in reports).
            license_name: License name (e.g. ``"CC BY 4.0"``).
            expected_sha256: Optional SHA-256 to verify before reading pixels.

        Returns:
            ``PopulationIngestionResult`` with fully reconciled counts.

        Raises:
            ``StudyAreaNotFoundError``: Study area slug not found.
            ``RasterFileNotFoundError``: Raster file missing from disk.
            ``RasterChecksumMismatchError``: SHA-256 mismatch.
            ``RasterCRSError``: Unrecognised or incompatible CRS.
            ``RasterNoValidCellsError``: Zero valid pixels inside study area.
            ``PopulationDatabaseError``: Database transaction failure.
        """
        start = time.time()
        raster_path = Path(raster_path).resolve()

        # 1. Resolve study area
        study_area = StudyArea.objects.filter(slug=study_area_slug).first()
        if not study_area:
            raise StudyAreaNotFoundError(
                f"StudyArea with slug '{study_area_slug}' not found."
            )

        # 2. Verify raster file exists
        if not raster_path.exists():
            raise RasterFileNotFoundError(
                f"Raster file not found: {raster_path}"
            )

        # 3. Compute and optionally verify SHA-256
        logger.info("Computing SHA-256 of %s …", raster_path.name)
        file_sha256 = compute_file_sha256(raster_path)
        if expected_sha256 and file_sha256 != expected_sha256.lower():
            raise RasterChecksumMismatchError(
                f"SHA-256 mismatch for {raster_path.name}: "
                f"expected={expected_sha256}, actual={file_sha256}"
            )

        # 4. Create ImportBatch (started) before touching pixels
        source_url_for_batch = f"file://{raster_path}"
        batch = ImportBatch.objects.create(
            source_kind="ghsl",
            source_url=source_url_for_batch,
            query_hash=file_sha256,
            status=ImportBatch.Status.STARTED,
            retrieved_at=timezone.now(),
            raw_payload_sha256=file_sha256,
            raw_payload_path=str(raster_path),
            attribution=citation[:255],
            metadata={
                "study_area_slug": study_area.slug,
                "raster_file": raster_path.name,
                "product": product,
                "reference_epoch": reference_epoch,
                "epoch_kind": epoch_kind,
                "disclosure": GHS_POP_DISCLOSURE,
            },
        )

        try:
            result = self._ingest_raster(
                study_area=study_area,
                raster_path=raster_path,
                file_sha256=file_sha256,
                batch=batch,
                product=product,
                publisher=publisher,
                reference_epoch=reference_epoch,
                epoch_kind=epoch_kind,
                native_resolution_m=native_resolution_m,
                native_crs=native_crs,
                source_url=source_url,
                citation=citation,
                license_name=license_name,
            )
            duration = round(time.time() - start, 2)
            result.duration_seconds = duration

            batch.status = ImportBatch.Status.SUCCEEDED
            batch.feature_count = result.cells_processed
            batch.metadata = {
                **batch.metadata,
                "cells_created": result.cells_created,
                "cells_updated": result.cells_updated,
                "cells_unchanged": result.cells_unchanged,
                "nodata_cells_skipped": result.nodata_cells_skipped,
                "total_population": result.total_population,
                "duration_seconds": duration,
                **result.metadata,
            }
            if result.warnings:
                batch.metadata["warnings"] = result.warnings
                batch.status = ImportBatch.Status.PARTIAL
            batch.save()

            logger.info(
                "Population ingestion finished for '%s' in %.2fs: "
                "created=%d updated=%d unchanged=%d nodata_skipped=%d "
                "total_pop=%.1f",
                study_area.slug,
                duration,
                result.cells_created,
                result.cells_updated,
                result.cells_unchanged,
                result.nodata_cells_skipped,
                result.total_population,
            )
            return result

        except Exception as exc:
            batch.status = ImportBatch.Status.FAILED
            batch.error_message = f"{type(exc).__name__}: {exc}"
            batch.metadata = {
                **batch.metadata,
                "failed_at": timezone.now().isoformat(),
                "error_type": type(exc).__name__,
                "error_message": str(exc),
            }
            batch.save()
            raise

    # ------------------------------------------------------------------
    # Internal pipeline
    # ------------------------------------------------------------------

    def _ingest_raster(
        self,
        study_area: StudyArea,
        raster_path: Path,
        file_sha256: str,
        batch: ImportBatch,
        product: str,
        publisher: str,
        reference_epoch: int,
        epoch_kind: str,
        native_resolution_m: int,
        native_crs: str,
        source_url: str,
        citation: str,
        license_name: str,
    ) -> PopulationIngestionResult:
        """Read the raster, intersect with study area, and persist cells."""
        with rasterio.open(raster_path) as src:
            self._validate_crs(src, native_crs)
            raster_meta = self._collect_raster_metadata(src)
            logger.info(
                "Raster opened: %s  CRS=%s  size=%dx%d  nodata=%s",
                raster_path.name,
                src.crs.to_string(),
                src.width,
                src.height,
                src.nodata,
            )

            # --- build coordinate transformers ---
            src_crs_str = src.crs.to_string()
            to_wgs84 = _make_transformer(src_crs_str, "EPSG:4326")
            to_utm = _make_transformer("EPSG:4326", ANALYSIS_CRS)

            # --- compute study area window in source raster space ---
            # Reproject study area boundary bbox to raster CRS
            study_bounds_wgs84 = study_area.boundary.extent  # (xmin,ymin,xmax,ymax)
            try:
                xmin_src, ymin_src, xmax_src, ymax_src = transform_bounds(
                    "EPSG:4326",
                    src_crs_str,
                    study_bounds_wgs84[0],
                    study_bounds_wgs84[1],
                    study_bounds_wgs84[2],
                    study_bounds_wgs84[3],
                )
            except Exception as exc:
                raise RasterCRSError(
                    f"Could not reproject study area bounds to raster CRS: {exc}"
                ) from exc

            # Convert bbox to rasterio Window and clamp to integer pixel bounds
            try:
                raw_window = src.window(xmin_src, ymin_src, xmax_src, ymax_src)
                col_off = max(0, math.floor(raw_window.col_off))
                row_off = max(0, math.floor(raw_window.row_off))
                col_max = min(src.width, math.ceil(raw_window.col_off + raw_window.width))
                row_max = min(src.height, math.ceil(raw_window.row_off + raw_window.height))
                win_width = max(0, col_max - col_off)
                win_height = max(0, row_max - row_off)
                window = rasterio.windows.Window(col_off, row_off, win_width, win_height)
            except Exception as exc:
                raise RasterNoValidCellsError(
                    f"Study area does not intersect raster extent: {exc}"
                ) from exc

            if win_width <= 0 or win_height <= 0:
                raise RasterNoValidCellsError(
                    "Clipped raster window for study area has zero extent."
                )

            # Read ONLY the windowed portion — no full raster in memory
            # band=1, nearest resampling (preserves counts, no interpolation)
            data = src.read(1, window=window)
            raster_transform = src.window_transform(window)

            logger.info(
                "Windowed read: %dx%d pixels (col_off=%d, row_off=%d)",
                win_width, win_height, col_off, row_off,
            )

        # --- build study area shapely polygon for intersection ---
        study_wkt = study_area.boundary.wkt
        study_shapely_wgs84 = shape(
            {"type": "MultiPolygon", "coordinates": []}  # placeholder
        )
        # Use GEOS → WKT → shapely for compatibility
        try:
            from shapely.wkt import loads as shapely_loads
            study_shapely_wgs84 = shapely_loads(study_wkt)
        except Exception as exc:
            raise PopulationIngestionError(
                f"Could not parse study area geometry: {exc}"
            ) from exc

        # --- create or retrieve PopulationDataset record ---
        dataset_name = (
            f"GHS-POP R2023A {reference_epoch} "
            f"{native_resolution_m}m {native_crs}"
        )
        dataset, ds_created = PopulationDataset.objects.get_or_create(
            raw_file_sha256=file_sha256,
            defaults={
                "name": dataset_name,
                "product": product,
                "publisher": publisher,
                "reference_epoch": reference_epoch,
                "epoch_kind": epoch_kind,
                "native_resolution_m": native_resolution_m,
                "native_crs": native_crs,
                "source_url": source_url,
                "citation": citation,
                "license_name": license_name,
                "raw_file_path": str(raster_path),
                "source_batch": batch,
                "metadata": {**raster_meta, "disclosure": GHS_POP_DISCLOSURE},
            },
        )
        if ds_created:
            logger.info("Created PopulationDataset pk=%d", dataset.pk)
        else:
            logger.info(
                "PopulationDataset pk=%d already exists (same SHA-256), "
                "proceeding to GridCell upsert.",
                dataset.pk,
            )

        # --- parse pixels and build GridCell records ---
        cells_to_create: list[GridCell] = []
        cells_to_update: list[tuple[GridCell, dict]] = []  # (existing, fields)
        cells_unchanged_count = 0
        nodata_count = 0
        warnings: list[str] = []

        # Pre-fetch existing cells for this (study_area, dataset) combo
        existing_map: dict[tuple[int, int], GridCell] = {
            (c.col, c.row): c
            for c in GridCell.objects.filter(
                study_area=study_area, population_source=dataset
            )
        }

        total_population = 0.0
        cells_processed = 0

        for local_row in range(win_height):
            for local_col in range(win_width):
                raw_value = float(data[local_row, local_col])

                # Skip NoData — do NOT store as zero
                if _is_nodata(raw_value, self.nodata_value):
                    nodata_count += 1
                    continue

                # Absolute raster indices (for grid_key and DB storage)
                abs_col = col_off + local_col
                abs_row = row_off + local_row

                # Pixel footprint in EPSG:4326
                pixel_geom_wgs84, pixel_shapely = _pixel_polygon_wgs84(
                    local_col, local_row, raster_transform, to_wgs84
                )

                # Intersect pixel with study area in WGS84
                try:
                    intersection = study_shapely_wgs84.intersection(pixel_shapely)
                except Exception as exc:
                    warnings.append(
                        f"Intersection error col={abs_col} row={abs_row}: {exc}"
                    )
                    continue

                if intersection.is_empty:
                    continue

                # Exact planar pixel area and intersection area in metric CRS (UTM Zone 43N)
                shapely_pixel_utm = shapely_transform(to_utm.transform, pixel_shapely)
                pixel_area_m2 = abs(shapely_pixel_utm.area)
                if pixel_area_m2 <= 0:
                    warnings.append(
                        f"Zero pixel area col={abs_col} row={abs_row}; skipping."
                    )
                    continue

                shapely_inter_utm = shapely_transform(to_utm.transform, intersection)
                inter_area_m2 = abs(shapely_inter_utm.area)
                if inter_area_m2 < 1.0:
                    continue

                area_fraction = min(max(inter_area_m2 / pixel_area_m2, 0.0), 1.0)
                if area_fraction < 1e-4:
                    continue
                allocated_population = raw_value * area_fraction

                # Store clipped geometry (intersection for edge pixels)
                if area_fraction >= 0.999:
                    stored_geom = pixel_geom_wgs84
                    area_fraction = 1.0
                    allocated_population = raw_value
                else:
                    try:
                        if intersection.geom_type == "Polygon":
                            stored_geom = GEOSGeometry(intersection.wkt, srid=4326)
                        elif intersection.geom_type == "MultiPolygon":
                            largest = max(intersection.geoms, key=lambda g: g.area)
                            stored_geom = GEOSGeometry(largest.wkt, srid=4326)
                        else:
                            stored_geom = pixel_geom_wgs84
                    except Exception:
                        stored_geom = pixel_geom_wgs84

                grid_key = (
                    f"{study_area.slug}_pop{dataset.pk}_c{abs_col}_r{abs_row}"
                )

                total_population += allocated_population
                cells_processed += 1

                existing = existing_map.get((abs_col, abs_row))
                if existing is None:
                    cells_to_create.append(
                        GridCell(
                            study_area=study_area,
                            population_source=dataset,
                            grid_key=grid_key,
                            geometry=stored_geom,
                            population_count=allocated_population,
                            raw_population=raw_value,
                            area_fraction=area_fraction,
                            cell_area_m2=pixel_area_m2,
                            col=abs_col,
                            row=abs_row,
                        )
                    )
                else:
                    changed = (
                        abs(existing.population_count - allocated_population) > 1e-9
                        or abs(existing.raw_population - raw_value) > 1e-9
                        or abs(existing.area_fraction - area_fraction) > 1e-9
                    )
                    if changed:
                        cells_to_update.append(
                            (
                                existing,
                                {
                                    "population_count": allocated_population,
                                    "raw_population": raw_value,
                                    "area_fraction": area_fraction,
                                    "cell_area_m2": pixel_area_m2,
                                    "geometry": stored_geom,
                                    "grid_key": grid_key,
                                },
                            )
                        )
                    else:
                        cells_unchanged_count += 1

        if cells_processed == 0 and nodata_count == 0:
            raise RasterNoValidCellsError(
                "No valid pixels found within the study area."
            )

        # --- persist in a single atomic transaction ---
        created_count = 0
        updated_count = 0
        try:
            with transaction.atomic():
                if cells_to_create:
                    GridCell.objects.bulk_create(cells_to_create, batch_size=500)
                    created_count = len(cells_to_create)

                for existing, updates in cells_to_update:
                    for attr, val in updates.items():
                        setattr(existing, attr, val)
                    existing.save(update_fields=list(updates.keys()))
                    updated_count += 1

        except Exception as exc:
            raise PopulationDatabaseError(
                f"Database transaction failed during GridCell upsert: {exc}"
            ) from exc

        return PopulationIngestionResult(
            dataset=dataset,
            cells_processed=cells_processed,
            cells_created=created_count,
            cells_updated=updated_count,
            cells_unchanged=cells_unchanged_count,
            nodata_cells_skipped=nodata_count,
            total_population=total_population,
            duration_seconds=0.0,  # filled in by caller
            warnings=warnings,
            metadata={
                **raster_meta,
                "window": {
                    "col_off": col_off,
                    "row_off": row_off,
                    "width": win_width,
                    "height": win_height,
                },
            },
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_crs(src: "rasterio.DatasetReader", expected_crs: str) -> None:
        """Raise RasterCRSError if the raster CRS does not match the expected value."""
        if src.crs is None:
            raise RasterCRSError("Raster file has no CRS defined.")
        try:
            exp_crs = CRS.from_string(expected_crs)
            if src.crs == exp_crs:
                return
            src_epsg = src.crs.to_epsg()
            exp_epsg = exp_crs.to_epsg()
            if src_epsg is not None and exp_epsg is not None and src_epsg == exp_epsg:
                return
        except Exception:
            pass
        raise RasterCRSError(
            f"Raster CRS does not match expected {expected_crs}. "
            f"Source CRS: {src.crs.to_string()}"
        )

    @staticmethod
    def _collect_raster_metadata(src: "rasterio.DatasetReader") -> dict[str, Any]:
        """Collect provenance metadata from an open rasterio dataset."""
        return {
            "width": src.width,
            "height": src.height,
            "count": src.count,
            "dtype": str(src.dtypes[0]),
            "crs": src.crs.to_string() if src.crs else None,
            "nodata": src.nodata,
            "bounds": {
                "left": src.bounds.left,
                "bottom": src.bounds.bottom,
                "right": src.bounds.right,
                "top": src.bounds.top,
            },
            "transform": list(src.transform),
        }


def _is_nodata(value: float, nodata: float) -> bool:
    """Return True if *value* represents a NoData sentinel (exact float equality).

    GHS-POP uses -200.0 as the NoData sentinel.  We do NOT use np.isnan because
    GeoTIFF NoData may be represented as a specific integer-or-float sentinel rather
    than NaN in many products.  NaN is handled separately to be safe.
    """
    if np.isnan(value):
        return True
    return value == nodata
