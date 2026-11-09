"""
Management command: pedestrian_route

Compute a pedestrian route between two coordinates using the Valhalla routing
engine and print the result.

Usage
-----
    python manage.py pedestrian_route \\
        --origin-lon 77.370 --origin-lat 28.620 \\
        --destination-lon 77.375 --destination-lat 28.625

    # JSON output for scripting:
    python manage.py pedestrian_route \\
        --origin-lon 77.370 --origin-lat 28.620 \\
        --destination-lon 77.375 --destination-lat 28.625 \\
        --json

Important
---------
This command reports a **network-based pedestrian route** produced by the
Valhalla engine.  The duration is the routing engine's estimate for walking
along the navigable path — it is NOT a straight-line or buffer approximation.

The result depends entirely on whether Valhalla routing tiles are built for
the study area.  See docs/ROUTING_SETUP.md for tile building instructions.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from apps.geography.routing import (
    ValhallaConnectionError,
    ValhallaError,
    ValhallaHTTPError,
    ValhallaInvalidCoordinateError,
    ValhallaMissingConfigError,
    ValhallaResponseError,
    ValhallaTimeoutError,
    route_pedestrian,
)


class Command(BaseCommand):
    help = (
        "Compute a pedestrian route between two coordinates using the Valhalla "
        "routing engine.  Routing tiles must be built first — see docs/ROUTING_SETUP.md."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--origin-lon",
            type=float,
            required=True,
            metavar="LON",
            help="Origin longitude (WGS-84, decimal degrees).",
        )
        parser.add_argument(
            "--origin-lat",
            type=float,
            required=True,
            metavar="LAT",
            help="Origin latitude (WGS-84, decimal degrees).",
        )
        parser.add_argument(
            "--destination-lon",
            type=float,
            required=True,
            metavar="LON",
            help="Destination longitude (WGS-84, decimal degrees).",
        )
        parser.add_argument(
            "--destination-lat",
            type=float,
            required=True,
            metavar="LAT",
            help="Destination latitude (WGS-84, decimal degrees).",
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
            default=10.0,
            metavar="SECONDS",
            help="HTTP request timeout in seconds (default: 10).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="output_json",
            help="Emit machine-readable JSON instead of human-readable text.",
        )

    def handle(self, *args, **options):
        origin = (options["origin_lon"], options["origin_lat"])
        destination = (options["destination_lon"], options["destination_lat"])
        base_url = options["base_url"]
        timeout = options["timeout"]
        output_json = options["output_json"]

        try:
            result = route_pedestrian(
                origin,
                destination,
                base_url=base_url,
                timeout=timeout,
            )
        except ValhallaInvalidCoordinateError as exc:
            raise CommandError(f"Invalid coordinate: {exc}") from exc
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

        duration_minutes = result.duration_seconds / 60.0
        distance_km = result.distance_metres / 1000.0

        if output_json:
            payload = {
                "engine": "valhalla",
                "costing": "pedestrian",
                "origin": {"lon": origin[0], "lat": origin[1]},
                "destination": {"lon": destination[0], "lat": destination[1]},
                "duration_seconds": result.duration_seconds,
                "duration_minutes": round(duration_minutes, 2),
                "distance_metres": result.distance_metres,
                "distance_km": round(distance_km, 3),
                "has_shape": result.shape is not None,
                "point_count": len(result.coordinates),
                "geometry": result.geojson_geometry,
                "leg_count": len(result.legs),
            }
            self.stdout.write(json.dumps(payload, indent=2))
        else:
            self.stdout.write(self.style.SUCCESS("Pedestrian routing result (Valhalla)"))
            self.stdout.write(f"  Engine:      {base_url or 'settings.VALHALLA_BASE_URL (default)'}")
            self.stdout.write(f"  Origin:      lon={origin[0]}, lat={origin[1]}")
            self.stdout.write(f"  Destination: lon={destination[0]}, lat={destination[1]}")
            self.stdout.write("")
            self.stdout.write(f"  Duration:    {duration_minutes:.1f} min  ({result.duration_seconds:.0f} s)")
            self.stdout.write(f"  Distance:    {distance_km:.3f} km  ({result.distance_metres:.0f} m)")
            self.stdout.write(f"  Points:      {len(result.coordinates)} coordinates decoded")
            self.stdout.write(f"  Legs:        {len(result.legs)}")
            self.stdout.write(f"  Shape:       {'present (encoded polyline)' if result.shape else 'absent'}")
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING(
                    "Note: duration is a network-based pedestrian routing estimate, "
                    "not a straight-line or buffer approximation."
                )
            )
