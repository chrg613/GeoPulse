import json
import urllib.error
import urllib.request

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection


class Command(BaseCommand):
    help = "Print database, PostGIS geospatial library versions, and optionally verify routing service."

    def add_arguments(self, parser):
        parser.add_argument(
            "--check-routing",
            action="store_true",
            help="Also verify configuration and reachability of the Valhalla routing service.",
        )

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("GeoPulse requires PostgreSQL with PostGIS.")

        query = """
            SELECT
                version(),
                PostGIS_Full_Version(),
                PostGIS_GEOS_Version(),
                PostGIS_PROJ_Version()
        """

        try:
            with connection.cursor() as cursor:
                cursor.execute(query)
                postgres, postgis, geos, proj = cursor.fetchone()

        except DatabaseError as exc:
            raise CommandError(f"PostGIS query failed: {exc}") from exc

        self.stdout.write(self.style.SUCCESS(
            "GeoPulse spatial stack is reachable."
        ))
        self.stdout.write(f"PostgreSQL: {postgres.splitlines()[0]}")
        self.stdout.write(f"PostGIS: {postgis}")
        self.stdout.write(f"GEOS: {geos}")
        self.stdout.write(f"PROJ: {proj}")

        if options["check_routing"]:
            base_url = getattr(settings, "VALHALLA_BASE_URL", "http://localhost:8002")
            self.stdout.write("")
            self.stdout.write(f"Checking Valhalla routing engine at: {base_url}")
            status_url = f"{base_url.rstrip('/')}/status"
            try:
                req = urllib.request.Request(
                    status_url,
                    headers={"User-Agent": "GeoPulse-Check/1.0"},
                )
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    status_data = json.loads(resp.read().decode("utf-8"))
                self.stdout.write(
                    self.style.SUCCESS(f"Valhalla is reachable at {base_url}.")
                )
                if "tileset_last_modified" in status_data:
                    self.stdout.write(
                        f"  Tileset last modified: {status_data['tileset_last_modified']}"
                    )
                else:
                    self.stdout.write(
                        self.style.WARNING("  Warning: /status returned without tileset_last_modified.")
                    )
            except urllib.error.URLError as exc:
                self.stdout.write(
                    self.style.WARNING(
                        f"Valhalla service is NOT reachable at {base_url}: {exc.reason}\n"
                        f"If running under Docker Compose, ensure the container is started with:\n"
                        f"  docker compose --profile routing up -d valhalla"
                    )
                )
            except Exception as exc:
                self.stdout.write(
                    self.style.WARNING(f"Valhalla check failed: {exc}")
                )
