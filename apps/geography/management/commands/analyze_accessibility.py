"""
Django management command: analyze_accessibility

Usage
-----
python manage.py analyze_accessibility --lon <LON> --lat <LAT> [options]

Examples
--------
# Human-readable summary from a Noida Sector 62 residential coordinate:
python manage.py analyze_accessibility --lon 77.368 --lat 28.624

# JSON output with custom thresholds and category filter:
python manage.py analyze_accessibility \\
    --lon 77.368 --lat 28.624 \\
    --minutes 5 10 15 \\
    --category healthcare education \\
    --json

# Save JSON result to file:
python manage.py analyze_accessibility \\
    --lon 77.368 --lat 28.624 \\
    --json \\
    --output /tmp/accessibility_result.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.geography.accessibility import (
    ACCESS_POLICY_ALL,
    ACCESS_POLICY_EXCLUDE_PRIVATE,
    ACCESS_POLICY_PUBLIC,
    VALID_ACCESS_POLICIES,
    ReachabilityStatus,
    analyze_accessibility,
)
from apps.geography.routing import ValhallaError, ValhallaInvalidCoordinateError


class Command(BaseCommand):
    help = (
        "Analyse pedestrian accessibility from an origin coordinate using Valhalla routing. "
        "Reports cumulative reachability within specified walking-time thresholds."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--lon",
            type=float,
            required=True,
            metavar="LONGITUDE",
            help="Origin longitude in WGS 84 (EPSG:4326).",
        )
        parser.add_argument(
            "--lat",
            type=float,
            required=True,
            metavar="LATITUDE",
            help="Origin latitude in WGS 84 (EPSG:4326).",
        )
        parser.add_argument(
            "--minutes",
            nargs="+",
            type=int,
            default=[5, 10, 15],
            metavar="MINUTES",
            help="Walking-time thresholds in minutes (default: 5 10 15).",
        )
        parser.add_argument(
            "--category",
            nargs="*",
            metavar="CATEGORY",
            default=None,
            help=(
                "Restrict analysis to these categories "
                "(parks, education, healthcare, transit, civic, other). "
                "Omit to include all."
            ),
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=500,
            metavar="N",
            help="Maximum number of OSM features to include (default: 500).",
        )
        parser.add_argument(
            "--access-policy",
            choices=sorted(VALID_ACCESS_POLICIES),
            default=ACCESS_POLICY_ALL,
            dest="access_policy",
            help=(
                "Access restriction policy: "
                "'all' (default) includes all features; "
                "'public' includes only public/permissive/unspecified; "
                "'exclude_private' excludes private/customers/restricted."
            ),
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="output_json",
            help="Output structured JSON instead of human-readable text.",
        )
        parser.add_argument(
            "--output",
            type=str,
            default=None,
            metavar="PATH",
            help=(
                "Save JSON output to this file path. "
                "Implies --json. Parent directories must exist."
            ),
        )
        parser.add_argument(
            "--no-aggregate-transit",
            action="store_false",
            dest="aggregate_transit",
            default=True,
            help=(
                "Disable logical transit destination aggregation "
                "(evaluate raw OSM transit elements independently)."
            ),
        )

    def handle(self, *args, **options) -> None:
        lon: float = options["lon"]
        lat: float = options["lat"]
        thresholds: list[int] = options["minutes"]
        categories: list[str] | None = options.get("category")
        limit: int = options["limit"]
        access_policy: str = options["access_policy"]
        output_json: bool = options["output_json"]
        output_path: str | None = options.get("output")
        aggregate_transit: bool = options["aggregate_transit"]

        if output_path:
            output_json = True

        # --- Run analysis ---
        try:
            result = analyze_accessibility(
                origin=(lon, lat),
                thresholds_minutes=thresholds,
                categories=categories if categories else None,
                access_policy=access_policy,
                max_features=limit,
                aggregate_transit=aggregate_transit,
            )
        except ValhallaInvalidCoordinateError as exc:
            raise CommandError(f"Invalid coordinate: {exc}") from exc
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        except ValhallaError as exc:
            raise CommandError(
                f"Valhalla routing error: {exc}\n"
                "Ensure the Valhalla container is running: "
                "docker compose --profile routing up -d valhalla"
            ) from exc

        # --- Render output ---
        if output_json:
            self._render_json(result.to_dict(), output_path)
        else:
            self._render_human(result)

    # ------------------------------------------------------------------
    # JSON renderer
    # ------------------------------------------------------------------

    def _render_json(self, data: dict, output_path: str | None) -> None:
        """Write JSON to stdout or file."""
        payload = json.dumps(data, indent=2, ensure_ascii=False)
        if output_path:
            path = Path(output_path)
            path.write_text(payload, encoding="utf-8")
            self.stdout.write(
                self.style.SUCCESS(f"JSON result saved to {path}")
            )
        else:
            self.stdout.write(payload)

    # ------------------------------------------------------------------
    # Human-readable renderer
    # ------------------------------------------------------------------

    def _render_human(self, result) -> None:
        """Write a formatted human-readable accessibility report."""
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS("=" * 76))
        self.stdout.write(self.style.SUCCESS(" GeoPulse Pedestrian Accessibility Analysis"))
        self.stdout.write(self.style.SUCCESS("=" * 76))

        self.stdout.write(
            f"  Origin       : {result.origin[0]:.6f}, {result.origin[1]:.6f} (lon, lat)"
        )
        self.stdout.write(f"  Timestamp    : {result.analysis_timestamp}")
        self.stdout.write(f"  Engine       : {result.routing_engine} / {result.travel_profile}")
        self.stdout.write(
            f"  Thresholds   : {result.thresholds_minutes} min (cumulative reachability)"
        )
        if result.source_batch_id:
            self.stdout.write(f"  Source batch : {result.source_batch_id}")

        # --- Routing Diagnostics ---
        self.stdout.write("")
        self.stdout.write(self.style.HTTP_INFO("-" * 76))
        self.stdout.write(self.style.HTTP_INFO(" Routing Diagnostics"))
        self.stdout.write(self.style.HTTP_INFO("-" * 76))
        max_thresh = max(result.thresholds_minutes) if result.thresholds_minutes else 0
        snap_warn_count = sum(1 for f in result.features if f.snap_warning)

        self.stdout.write(f"  Total candidate facilities          : {result.total_candidates}")
        self.stdout.write(f"  Successfully routed facilities      : {result.successfully_routed_count}")
        self.stdout.write(
            f"    - Reachable within threshold (≤{max_thresh}m): {result.reachable_within_threshold_count}"
        )
        self.stdout.write(
            f"    - Beyond maximum threshold (>{max_thresh}m) : {len(result.beyond_max_threshold)}"
        )
        self.stdout.write(f"  Unroutable facilities (no path)     : {len(result.unroutable)}")
        self.stdout.write(f"  Unsnappable facilities (no edge)    : {len(result.unsnappable)}")
        self.stdout.write(f"  Invalid candidate geometries        : {len(result.invalid_candidates)}")
        if snap_warn_count:
            self.stdout.write(
                self.style.WARNING(f"  Excessive snap warnings (>300m)     : {snap_warn_count}")
            )
        else:
            self.stdout.write(f"  Excessive snap warnings (>300m)     : 0")

        # --- Cumulative Summary table ---
        self.stdout.write("")
        self.stdout.write(self.style.HTTP_INFO("-" * 76))
        self.stdout.write(self.style.HTTP_INFO(" Cumulative Reachability Summary"))
        self.stdout.write(self.style.HTTP_INFO("-" * 76))

        all_categories = [c.value for c in __import__(
            "apps.geography.models", fromlist=["OSMFeature"]
        ).OSMFeature.Category]

        col_w = 11
        header = f"{'Category':<14}"
        for band in result.bands:
            header += f"  {'≤' + str(band.threshold_minutes) + 'min':>{col_w}}"
        beyond_label = f">{max_thresh}min"
        header += f"  {beyond_label:>{col_w}}"
        header += f"  {'Unroutable':>{col_w}}"
        header += f"  {'Invalid':>{col_w}}"
        self.stdout.write(header)
        self.stdout.write("-" * len(header))

        # Count per category
        beyond_by_cat: dict[str, int] = {}
        for feat in result.beyond_max_threshold:
            beyond_by_cat[feat.category] = beyond_by_cat.get(feat.category, 0) + 1

        unroutable_by_cat: dict[str, int] = {}
        for feat in result.unroutable + result.unsnappable:
            unroutable_by_cat[feat.category] = unroutable_by_cat.get(feat.category, 0) + 1

        invalid_by_cat: dict[str, int] = {}
        for feat in result.invalid_candidates:
            invalid_by_cat[feat.category] = invalid_by_cat.get(feat.category, 0) + 1

        for cat in all_categories:
            row = f"{cat:<14}"
            for band in result.bands:
                count = band.counts_by_category.get(cat, 0)
                row += f"  {count:>{col_w}}"
            row += f"  {beyond_by_cat.get(cat, 0):>{col_w}}"
            row += f"  {unroutable_by_cat.get(cat, 0):>{col_w}}"
            row += f"  {invalid_by_cat.get(cat, 0):>{col_w}}"
            self.stdout.write(row)

        # Total row
        self.stdout.write("-" * len(header))
        totals_row = f"{'TOTAL':<14}"
        for band in result.bands:
            totals_row += f"  {len(band.features):>{col_w}}"
        totals_row += f"  {len(result.beyond_max_threshold):>{col_w}}"
        totals_row += f"  {len(result.unroutable) + len(result.unsnappable):>{col_w}}"
        totals_row += f"  {len(result.invalid_candidates):>{col_w}}"
        self.stdout.write(self.style.SUCCESS(totals_row))

        # --- Top 10 nearest reachable features ---
        routed_features = [
            f for f in result.features if f.duration_seconds is not None
        ]
        routed_features.sort(key=lambda r: r.duration_seconds or 0)

        if routed_features:
            self.stdout.write("")
            self.stdout.write(self.style.HTTP_INFO("-" * 76))
            self.stdout.write(self.style.HTTP_INFO(" Top 10 Nearest Features (by walking time)"))
            self.stdout.write(self.style.HTTP_INFO("-" * 76))
            top = routed_features[:10]
            for i, feat in enumerate(top, 1):
                mins = feat.duration_minutes
                mins_str = f"{mins:.1f} min" if mins is not None else "—"
                dist_str = (
                    f"{feat.distance_metres:.0f} m"
                    if feat.distance_metres is not None
                    else "—"
                )
                snap_flag = " ⚠ SNAP" if feat.snap_warning else ""
                name = feat.name or f"[{feat.osm_type}/{feat.osm_id}]"
                self.stdout.write(
                    f"  {i:>2}. {name:<36} {mins_str:>10}  {dist_str:>9}  "
                    f"[{feat.category}]{snap_flag}"
                )

        # --- Snap warnings ---
        snap_warned = [f for f in result.features if f.snap_warning]
        if snap_warned:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING("-" * 76))
            self.stdout.write(self.style.WARNING(f" Snap Warnings ({len(snap_warned)} feature(s))"))
            self.stdout.write(self.style.WARNING("-" * 76))
            for feat in snap_warned[:10]:
                name = feat.name or f"[{feat.osm_type}/{feat.osm_id}]"
                self.stdout.write(
                    self.style.WARNING(
                        f"  ⚠  {name}: routing candidate snapped "
                        f"{feat.snap_distance_metres:.0f} m from mapped position"
                    )
                )

        # --- Logical Transit Destinations ---
        if result.logical_transit_destinations:
            self.stdout.write("")
            self.stdout.write(self.style.HTTP_INFO("-" * 76))
            self.stdout.write(self.style.HTTP_INFO(" Logical Transit Destinations (Aggregated Stop Areas)"))
            self.stdout.write(self.style.HTTP_INFO("-" * 76))
            for st in result.logical_transit_destinations:
                mins_str = (
                    f"{st.min_duration_minutes:.1f} min"
                    if st.min_duration_minutes is not None
                    else "—"
                )
                dist_str = (
                    f"{st.min_distance_metres:.0f} m"
                    if st.min_distance_metres is not None
                    else "—"
                )
                if st.best_candidate:
                    detail = f"via {st.best_candidate.name} ({len(st.access_candidates)} entrances evaluated)"
                else:
                    detail = f"status: {st.diagnostic_status} ({len(st.excluded_members)} members excluded)"
                self.stdout.write(
                    f"  • {st.name:<32} {mins_str:>10}  {dist_str:>9}  [{detail}]"
                )

        # --- Warnings ---
        if result.warnings:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING("-" * 76))
            self.stdout.write(self.style.WARNING(" Warnings"))
            self.stdout.write(self.style.WARNING("-" * 76))
            for w in result.warnings:
                self.stdout.write(self.style.WARNING(f"  ⚠  {w}"))

        # --- Limitations ---
        if result.limitations:
            self.stdout.write("")
            self.stdout.write(self.style.HTTP_INFO("-" * 76))
            self.stdout.write(self.style.HTTP_INFO(" Limitations"))
            self.stdout.write(self.style.HTTP_INFO("-" * 76))
            for lim in result.limitations:
                self.stdout.write(f"  •  {lim}")

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS("=" * 76))
