"""Django management command: import_population.

Imports a GHS-POP (or compatible) raster tile into the GeoPulse
population grid.

Example usage
-------------
Minimal (requires the raster to already be clipped to a sensible region)::

    python manage.py import_population \\
        --study-area noida-sector-62 \\
        --raster data/raw/population/GHS_POP_E2025_GLOBE_R2023A_54009_100_V1_0_R5_C20_noida.tif

With checksum verification::

    python manage.py import_population \\
        --study-area noida-sector-62 \\
        --raster data/raw/population/GHS_POP_E2025_...tif \\
        --expected-sha256 <64-hex-chars>

Override epoch for a different product::

    python manage.py import_population \\
        --study-area noida-sector-62 \\
        --raster data/raw/population/ind_ppp_2020_constrained.tif \\
        --product worldpop_constrained \\
        --publisher worldpop \\
        --reference-epoch 2020 \\
        --epoch-kind estimate \\
        --native-crs EPSG:4326

Data acquisition note
---------------------
Download the GHS-POP tile covering Noida from:
  https://human-settlement.emergency.copernicus.eu/ghs_pop2023.php

Select:
  - Release: R2023A
  - Epoch: 2025
  - Resolution: 100 m
  - CRS: Mollweide (EPSG:54009)
  - Tile: R5_C20 (covers Northern India including Delhi NCR)

The downloaded file will be named::

    GHS_POP_E2025_GLOBE_R2023A_54009_100_V1_0_R5_C20.tif

Store it in ``data/raw/population/`` (outside Git — this directory is in
``.gitignore``).  Optionally clip it first with::

    gdalwarp -te <xmin> <ymin> <xmax> <ymax> \\
        -t_srs EPSG:54009 \\
        GHS_POP_E2025_GLOBE_R2023A_54009_100_V1_0_R5_C20.tif \\
        GHS_POP_E2025_GLOBE_R2023A_54009_100_V1_0_R5_C20_noida.tif

(Clipping is optional; the service reads only the windowed intersection with
the study area even from the full tile.)

Attribution required by CC BY 4.0
----------------------------------
Schiavina M., Freire S., Carioli A., MacManus K. (2023):
GHS-POP R2023A - GHS population grid multitemporal (1975-2030), R2023A.
European Commission, Joint Research Centre (JRC).
DOI: 10.2905/2FF68A52-5B5B-4A22-8F40-C41DA8332CFE
"""

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.accessibility.exceptions import (
    PopulationIngestionError,
    RasterChecksumMismatchError,
    RasterCRSError,
    RasterFileNotFoundError,
    RasterNoValidCellsError,
    StudyAreaNotFoundError,
)
from apps.accessibility.population.constants import (
    GHS_POP_2025_EPOCH,
    GHS_POP_2025_EPOCH_KIND,
    GHS_POP_CITATION,
    GHS_POP_LICENSE,
    GHS_POP_NATIVE_CRS,
    GHS_POP_NATIVE_RESOLUTION_M,
    GHS_POP_PRODUCT_NAME,
    GHS_POP_PUBLISHER,
    GHS_POP_SOURCE_URL,
)
from apps.accessibility.population.service import PopulationIngestionService


class Command(BaseCommand):
    help = (
        "Import a population raster tile (GHS-POP or compatible) into GridCell records "
        "for a given StudyArea.  Repeat imports are idempotent."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--study-area",
            dest="study_area_slug",
            required=True,
            help="Slug of the target StudyArea (e.g. 'noida-sector-62').",
        )
        parser.add_argument(
            "--raster",
            dest="raster_path",
            required=True,
            help="Path to the source GeoTIFF raster file.",
        )
        parser.add_argument(
            "--expected-sha256",
            dest="expected_sha256",
            default=None,
            help=(
                "Optional SHA-256 hex digest of the raster file.  "
                "If provided, the import will fail before reading any pixels "
                "if the file does not match."
            ),
        )
        parser.add_argument(
            "--product",
            dest="product",
            default=GHS_POP_PRODUCT_NAME,
            help=f"Product identifier (default: {GHS_POP_PRODUCT_NAME}).",
        )
        parser.add_argument(
            "--publisher",
            dest="publisher",
            default=GHS_POP_PUBLISHER,
            help=f"Publisher identifier (default: {GHS_POP_PUBLISHER}).",
        )
        parser.add_argument(
            "--reference-epoch",
            dest="reference_epoch",
            type=int,
            default=GHS_POP_2025_EPOCH,
            help=f"Reference year of the population data (default: {GHS_POP_2025_EPOCH}).",
        )
        parser.add_argument(
            "--epoch-kind",
            dest="epoch_kind",
            default=GHS_POP_2025_EPOCH_KIND,
            choices=["estimate", "projection"],
            help=(
                "Whether the epoch is a census-calibrated estimate or a modelled "
                f"projection (default: {GHS_POP_2025_EPOCH_KIND})."
            ),
        )
        parser.add_argument(
            "--native-resolution-m",
            dest="native_resolution_m",
            type=int,
            default=GHS_POP_NATIVE_RESOLUTION_M,
            help=f"Native raster resolution in metres (default: {GHS_POP_NATIVE_RESOLUTION_M}).",
        )
        parser.add_argument(
            "--native-crs",
            dest="native_crs",
            default=GHS_POP_NATIVE_CRS,
            help=f"Source raster CRS as EPSG string (default: {GHS_POP_NATIVE_CRS}).",
        )

    def handle(self, *args, **options):
        study_area_slug: str = options["study_area_slug"]
        raster_path = Path(options["raster_path"])
        expected_sha256: str | None = options.get("expected_sha256")

        self.stdout.write(
            f"Population ingestion for study area '{study_area_slug}' "
            f"from: {raster_path}"
        )
        self.stdout.write(
            f"  Product:         {options['product']}"
        )
        self.stdout.write(
            f"  Reference epoch: {options['reference_epoch']} "
            f"({options['epoch_kind']})"
        )
        self.stdout.write(
            f"  Native CRS:      {options['native_crs']}"
        )
        if expected_sha256:
            self.stdout.write(f"  Expected SHA-256: {expected_sha256}")

        service = PopulationIngestionService()

        try:
            result = service.run(
                study_area_slug=study_area_slug,
                raster_path=raster_path,
                product=options["product"],
                publisher=options["publisher"],
                reference_epoch=options["reference_epoch"],
                epoch_kind=options["epoch_kind"],
                native_resolution_m=options["native_resolution_m"],
                native_crs=options["native_crs"],
                source_url=GHS_POP_SOURCE_URL,
                citation=GHS_POP_CITATION,
                license_name=GHS_POP_LICENSE,
                expected_sha256=expected_sha256,
            )
        except StudyAreaNotFoundError as exc:
            raise CommandError(str(exc)) from exc
        except RasterFileNotFoundError as exc:
            raise CommandError(f"Raster file not found: {exc}") from exc
        except RasterChecksumMismatchError as exc:
            raise CommandError(f"Checksum verification failed: {exc}") from exc
        except RasterCRSError as exc:
            raise CommandError(f"CRS error: {exc}") from exc
        except RasterNoValidCellsError as exc:
            raise CommandError(f"No valid cells: {exc}") from exc
        except PopulationIngestionError as exc:
            raise CommandError(f"Population ingestion failed: {exc}") from exc
        except Exception as exc:
            raise CommandError(
                f"Unexpected failure during population ingestion: {exc}"
            ) from exc

        # --- report ---
        ds = result.dataset
        self.stdout.write(self.style.SUCCESS("\nPopulation ingestion completed."))
        self.stdout.write(f"  Dataset:              {ds.name}")
        self.stdout.write(f"  Epoch kind:           {ds.get_epoch_kind_display()}")
        self.stdout.write(f"  Reference epoch:      {ds.reference_epoch}")
        self.stdout.write(f"  Native CRS:           {ds.native_crs}")
        self.stdout.write(f"  Raw file SHA-256:     {ds.raw_file_sha256}")
        self.stdout.write(f"  Duration:             {result.duration_seconds:.2f}s")
        self.stdout.write("")
        self.stdout.write(f"  Cells processed:      {result.cells_processed}")
        self.stdout.write(f"  Cells created:        {result.cells_created}")
        self.stdout.write(f"  Cells updated:        {result.cells_updated}")
        self.stdout.write(f"  Cells unchanged:      {result.cells_unchanged}")
        self.stdout.write(f"  NoData cells skipped: {result.nodata_cells_skipped}")
        self.stdout.write(
            f"  Total population:     {result.total_population:,.1f}"
        )

        if result.warnings:
            self.stdout.write(
                self.style.WARNING(f"\n  Warnings ({len(result.warnings)}):")
            )
            for w in result.warnings[:10]:
                self.stdout.write(f"    - {w}")
            if len(result.warnings) > 10:
                self.stdout.write(
                    f"    ... and {len(result.warnings) - 10} more."
                )

        self.stdout.write("")
        self.stdout.write(self.style.WARNING("  DISCLOSURE:"))
        from apps.accessibility.population.constants import GHS_POP_DISCLOSURE
        for line in GHS_POP_DISCLOSURE.split(". "):
            if line.strip():
                self.stdout.write(f"    {line.strip()}.")

        self.stdout.write(f"\n  Citation: {ds.citation}")
        self.stdout.write(f"  License:  {ds.license_name}")
