"""Django management command to find facilities near a given coordinate."""

import json
from django.core.management.base import BaseCommand, CommandError

from apps.geography.spatial import (
    SpatialQueryError,
    find_features_within_radius,
    find_nearest_features,
)


class Command(BaseCommand):
    help = (
        "Find OpenStreetMap facilities near a coordinate using PostGIS "
        "geodetic distance calculations."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--lon",
            type=float,
            required=True,
            help="Origin longitude in WGS 84 (e.g. 77.37).",
        )
        parser.add_argument(
            "--lat",
            type=float,
            required=True,
            help="Origin latitude in WGS 84 (e.g. 28.62).",
        )
        parser.add_argument(
            "--radius-m",
            dest="radius_m",
            type=float,
            default=None,
            help="Optional search radius in metres (e.g. 1000).",
        )
        parser.add_argument(
            "--category",
            type=str,
            default=None,
            help="Filter by category (e.g. parks, healthcare, transit, education, civic).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=10,
            help="Maximum number of features to display (default: 10).",
        )
        parser.add_argument(
            "--access",
            type=str,
            default=None,
            help="Optional access level filter (e.g. public, permissive, private).",
        )
        parser.add_argument(
            "--json",
            dest="as_json",
            action="store_true",
            default=False,
            help="Output results as JSON.",
        )

    def handle(self, *args, **options):
        lon = options["lon"]
        lat = options["lat"]
        radius_m = options["radius_m"]
        category = options["category"]
        limit = options["limit"]
        access = options["access"]
        as_json = options["as_json"]

        try:
            if radius_m is not None:
                results = find_features_within_radius(
                    lon=lon,
                    lat=lat,
                    radius_m=radius_m,
                    category=category,
                    limit=limit,
                    access=access,
                )
            else:
                results = find_nearest_features(
                    lon=lon,
                    lat=lat,
                    category=category,
                    limit=limit,
                    access=access,
                )
        except SpatialQueryError as exc:
            raise CommandError(str(exc)) from exc

        if as_json:
            payload = {
                "origin": {"lon": lon, "lat": lat},
                "radius_m": radius_m,
                "category": category,
                "limit": limit,
                "access": access,
                "count": len(results),
                "features": [r.to_dict() for r in results],
            }
            self.stdout.write(json.dumps(payload, indent=2))
            return

        self._print_terminal_report(
            lon=lon,
            lat=lat,
            radius_m=radius_m,
            category=category,
            limit=limit,
            access=access,
            results=results,
        )

    def _print_terminal_report(
        self,
        *,
        lon: float,
        lat: float,
        radius_m: float | None,
        category: str | None,
        limit: int,
        access: str | None,
        results: list,
    ):
        out = self.stdout.write
        style = self.style

        out(style.MIGRATE_HEADING("=" * 80))
        out(style.MIGRATE_HEADING("GEOPULSE NEARBY FACILITIES REPORT"))
        out(style.MIGRATE_HEADING("=" * 80))

        out(f"Origin Coordinates:    ({lon:.6f}, {lat:.6f}) [EPSG:4326]")
        if radius_m is not None:
            out(f"Search Radius:         {radius_m:,.1f} metres")
        else:
            out("Search Scope:          Nearest facilities (no radius cap)")
        if category:
            out(f"Category Filter:       {category}")
        if access:
            out(f"Access Filter:         {access}")
        out(f"Result Limit:          {limit}")
        out(f"Features Returned:     {len(results)}")
        out("-" * 80)

        if not results:
            out(style.WARNING("\nNo matching facilities found."))
            out("-" * 80)
            return

        header = f"{'#':<3} {'Distance':<10} {'Category':<12} {'Name':<26} {'OSM Element':<16} {'Type':<10}"
        out(style.SUCCESS(header))
        out("-" * 80)

        for idx, feat in enumerate(results, 1):
            if feat.distance_m >= 1000:
                dist_str = f"{feat.distance_m / 1000:.2f} km"
            else:
                dist_str = f"{feat.distance_m:.1f} m"

            name_str = feat.name if feat.name else "<unnamed>"
            if len(name_str) > 25:
                name_str = name_str[:22] + "..."

            osm_str = f"{feat.osm_type}/{feat.osm_id}"
            line = (
                f"{idx:<3} {dist_str:<10} {feat.category:<12} {name_str:<26} "
                f"{osm_str:<16} {feat.geometry_type:<10}"
            )
            out(line)

        out("-" * 80)
        out(
            style.NOTICE(
                "Notice: Distances shown are straight-line geodetic distances (metres on WGS84 spheroid).\n"
                "They do NOT represent pedestrian network travel times or walking accessibility."
            )
        )
        out(style.MIGRATE_HEADING("=" * 80))
