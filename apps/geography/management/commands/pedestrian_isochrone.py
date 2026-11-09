"""
Management command: pedestrian_isochrone

Compute pedestrian reachability contours (isochrones) for a given origin
using the Valhalla routing engine and save the result as GeoJSON.

Usage
-----
    python manage.py pedestrian_isochrone \\
        --lon 77.370 --lat 28.620 \\
        --minutes 5 10 15

    # Custom output directory:
    python manage.py pedestrian_isochrone \\
        --lon 77.370 --lat 28.620 \\
        --minutes 5 10 --output-dir /tmp/isochrones

Important
---------
The polygons produced are **network-based walking isochrones** from the
Valhalla engine.  They represent areas reachable by walking along the
routable network within the specified time thresholds.

They are NOT straight-line buffers or approximate radius circles.

The result depends on Valhalla routing tiles being built for the study area.
See docs/ROUTING_SETUP.md for tile building instructions.
"""

from __future__ import annotations

import json
import os
import pathlib
from datetime import datetime, timezone

from django.core.management.base import BaseCommand, CommandError

from apps.geography.routing import (
    ValhallaConnectionError,
    ValhallaError,
    ValhallaHTTPError,
    ValhallaInvalidCoordinateError,
    ValhallaMissingConfigError,
    ValhallaResponseError,
    ValhallaTimeoutError,
    pedestrian_isochrone,
)

_DEFAULT_OUTPUT_DIR = pathlib.Path("data/exports/isochrones")


class Command(BaseCommand):
    help = (
        "Compute pedestrian reachability isochrones using the Valhalla routing engine "
        "and save the result as GeoJSON.  Routing tiles must be built first — "
        "see docs/ROUTING_SETUP.md."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--lon",
            type=float,
            required=True,
            metavar="LON",
            help="Origin longitude (WGS-84, decimal degrees).",
        )
        parser.add_argument(
            "--lat",
            type=float,
            required=True,
            metavar="LAT",
            help="Origin latitude (WGS-84, decimal degrees).",
        )
        parser.add_argument(
            "--minutes",
            type=int,
            nargs="+",
            required=True,
            metavar="MIN",
            help="Walking-time thresholds in minutes (e.g. --minutes 5 10 15).",
        )
        parser.add_argument(
            "--output-dir",
            type=pathlib.Path,
            default=_DEFAULT_OUTPUT_DIR,
            metavar="DIR",
            help=(
                f"Directory to write the GeoJSON output file "
                f"(default: {_DEFAULT_OUTPUT_DIR})."
            ),
        )
        parser.add_argument(
            "--base-url",
            type=str,
            default=None,
            metavar="URL",
            help="Override the Valhalla base URL (default: settings.VALHALLA_BASE_URL).",
        )
        parser.add_argument(
            "--timeout",
            type=float,
            default=30.0,
            metavar="SECONDS",
            help="HTTP request timeout in seconds (default: 30).",
        )

    def handle(self, *args, **options):
        lon = options["lon"]
        lat = options["lat"]
        minutes = options["minutes"]
        output_dir: pathlib.Path = options["output_dir"]
        base_url = options["base_url"]
        timeout = options["timeout"]

        # Validate contour values before hitting the network.
        for m in minutes:
            if m <= 0:
                raise CommandError(
                    f"Walking-time threshold must be a positive integer, got: {m}"
                )

        self.stdout.write(f"Requesting pedestrian isochrone for lon={lon}, lat={lat}")
        self.stdout.write(f"  Contours (minutes): {minutes}")

        try:
            result = pedestrian_isochrone(
                (lon, lat),
                minutes,
                base_url=base_url,
                timeout=timeout,
            )
        except ValhallaInvalidCoordinateError as exc:
            raise CommandError(f"Invalid coordinate or contour: {exc}") from exc
        except ValhallaMissingConfigError as exc:
            raise CommandError(
                f"Valhalla is not configured: {exc}\n"
                "See docs/ROUTING_SETUP.md for setup instructions."
            ) from exc
        except ValhallaConnectionError as exc:
            raise CommandError(
                f"Could not connect to Valhalla: {exc}\n"
                "Is the routing container running?  "
                "Start it with: docker compose --profile routing up -d valhalla"
            ) from exc
        except ValhallaTimeoutError as exc:
            raise CommandError(f"Valhalla request timed out: {exc}") from exc
        except ValhallaHTTPError as exc:
            raise CommandError(
                f"Valhalla returned HTTP {exc.status_code}.  "
                "Are routing tiles built?  "
                "See docs/ROUTING_SETUP.md."
            ) from exc
        except ValhallaResponseError as exc:
            raise CommandError(f"Valhalla response error: {exc}") from exc
        except ValhallaError as exc:
            raise CommandError(f"Valhalla error: {exc}") from exc

        # Validate GeoJSON FeatureCollection structure before writing.
        if result.geojson.get("type") != "FeatureCollection":
            raise CommandError(
                "Valhalla did not return a valid GeoJSON FeatureCollection. "
                "The isochrone result cannot be saved."
            )

        # Build output path.
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CommandError(
                f"Could not create output directory {output_dir}: {exc}"
            ) from exc

        timestamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        minutes_tag = "-".join(str(m) for m in sorted(minutes))
        filename = f"isochrone_lon{lon}_lat{lat}_min{minutes_tag}_{timestamp}.geojson"
        output_path = output_dir / filename

        try:
            output_path.write_text(
                json.dumps(result.geojson, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            raise CommandError(
                f"Could not write GeoJSON to {output_path}: {exc}"
            ) from exc

        self.stdout.write(self.style.SUCCESS(
            f"\nIsochrone saved: {output_path}"
        ))
        self.stdout.write(f"  Contours returned: {len(result.contours)}")
        self.stdout.write(
            self.style.WARNING(
                "Note: these are network-based walking isochrones, "
                "not straight-line buffers."
            )
        )
