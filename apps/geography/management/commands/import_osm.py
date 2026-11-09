"""Django management command to ingest OpenStreetMap features for a bounded study area."""

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.geography.ingestion import OSMIngestionService
from apps.geography.ingestion.constants import (
    DEFAULT_OVERPASS_ENDPOINT,
    DEFAULT_TIMEOUT_SECONDS,
)
from apps.geography.ingestion.exceptions import (
    IngestionError,
    StudyAreaNotFoundError,
)


class Command(BaseCommand):
    help = "Ingest OpenStreetMap facilities for a bounded StudyArea using Overpass QL or cached file."

    def add_arguments(self, parser):
        parser.add_argument(
            "--study-area",
            dest="study_area_slug",
            required=True,
            help="Slug of the target StudyArea (e.g. 'noida-sector-62').",
        )
        parser.add_argument(
            "--from-file",
            dest="from_file",
            default=None,
            help="Path to a local cached Overpass JSON response file (skips live API queries).",
        )
        parser.add_argument(
            "--endpoint",
            dest="endpoint",
            default=DEFAULT_OVERPASS_ENDPOINT,
            help=f"Overpass API interpreter endpoint (default: {DEFAULT_OVERPASS_ENDPOINT}).",
        )
        parser.add_argument(
            "--timeout",
            dest="timeout",
            type=float,
            default=DEFAULT_TIMEOUT_SECONDS,
            help=f"Network/socket timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
        )

    def handle(self, *args, **options):
        study_area_slug = options["study_area_slug"]
        from_file = options.get("from_file")
        endpoint = options["endpoint"]
        timeout = options["timeout"]

        self.stdout.write(
            f"Initiating OSM ingestion for study area '{study_area_slug}'..."
        )
        if from_file:
            from_path = Path(from_file)
            if not from_path.exists():
                raise CommandError(
                    f"Specified --from-file does not exist: {from_file}"
                )
            self.stdout.write(f"Using local cached payload: {from_file}")
        else:
            self.stdout.write(f"Querying Overpass endpoint: {endpoint}")

        service = OSMIngestionService(endpoint=endpoint, timeout=timeout)

        try:
            result = service.run(
                study_area_slug=study_area_slug, from_file=from_file
            )
        except StudyAreaNotFoundError as exc:
            raise CommandError(str(exc)) from exc
        except IngestionError as exc:
            raise CommandError(f"OSM ingestion failed: {exc}") from exc
        except Exception as exc:
            raise CommandError(
                f"Unexpected failure during OSM ingestion: {exc}"
            ) from exc

        batch = result.batch
        self.stdout.write(
            self.style.SUCCESS(
                f"\nOSM Ingestion completed with status: {batch.status.upper()}"
            )
        )
        self.stdout.write(f"ImportBatch ID:   {batch.pk}")
        self.stdout.write(f"Elements Received:{result.elements_received}")
        self.stdout.write(f"Parsed Features:  {result.parsed_count}")
        self.stdout.write(f"Created:          {result.created_count}")
        self.stdout.write(f"Updated:          {result.updated_count}")
        self.stdout.write(f"Unchanged:        {result.unchanged_count}")
        self.stdout.write(f"Skipped:          {result.skipped_count}")
        self.stdout.write(f"Duration:         {result.duration_seconds:.2f}s")
        self.stdout.write(f"Attribution:      {batch.attribution}")
        if batch.raw_payload_path:
            self.stdout.write(f"Raw Payload:      {batch.raw_payload_path}")

        if result.skipped_elements:
            self.stdout.write(self.style.WARNING("\nSkipped Elements Sample:"))
            for item in result.skipped_elements[:5]:
                self.stdout.write(
                    f" - {item.osm_type}/{item.osm_id}: {item.reason}"
                )
            if len(result.skipped_elements) > 5:
                self.stdout.write(
                    f"   ... and {len(result.skipped_elements) - 5} more."
                )
