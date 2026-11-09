"""Django management command to audit an OpenStreetMap import batch."""

import json
from django.core.management.base import BaseCommand, CommandError

from apps.geography.audit import (
    ImportBatchNotFoundError,
    OSMImportAuditReport,
    OSMImportAuditor,
)


class Command(BaseCommand):
    help = "Run an extensive data quality audit on an OpenStreetMap ImportBatch."

    def add_arguments(self, parser):
        parser.add_argument(
            "positional_batch_id",
            nargs="?",
            type=int,
            default=None,
            help="Optional positional ImportBatch ID.",
        )
        parser.add_argument(
            "--batch",
            dest="batch_id",
            type=int,
            default=None,
            help="ID of the target ImportBatch (e.g. --batch 3).",
        )
        parser.add_argument(
            "--json",
            dest="as_json",
            action="store_true",
            default=False,
            help="Output audit results as a machine-readable JSON object.",
        )

    def handle(self, *args, **options):
        batch_id = options.get("batch_id") or options.get("positional_batch_id")
        if batch_id is None:
            raise CommandError("Please specify a batch ID via --batch <id>.")

        as_json = options.get("as_json", False)

        try:
            auditor = OSMImportAuditor(batch_id=batch_id)
            report = auditor.run()
        except ImportBatchNotFoundError as exc:
            raise CommandError(str(exc)) from exc
        except Exception as exc:
            raise CommandError(f"Audit failed unexpectedly: {exc}") from exc

        if as_json:
            self.stdout.write(json.dumps(report.to_dict(), indent=2))
        else:
            self._print_terminal_report(report)

    def _print_terminal_report(self, r: OSMImportAuditReport):
        out = self.stdout.write
        batch = r.batch

        out(self.style.MIGRATE_HEADING("=" * 80))
        out(self.style.MIGRATE_HEADING(f"GEOPULSE OSM IMPORT AUDIT REPORT — BATCH #{batch.pk}"))
        out(self.style.MIGRATE_HEADING("=" * 80))

        # 1. Provenance, Scope, and Status
        out("\n" + self.style.SUCCESS("1. IMPORT BATCH PROVENANCE & AUDIT SCOPE"))
        out("-" * 80)
        out(f"Batch ID:             {batch.pk}")
        status_color = self.style.SUCCESS if batch.status == "succeeded" else self.style.WARNING
        out(f"Status:               {status_color(batch.status.upper())}")
        out(f"Source Kind:          {batch.source_kind}")
        out(f"Source URL:           {batch.source_url}")
        out(f"Retrieved At:         {batch.retrieved_at.strftime('%Y-%m-%d %H:%M:%S UTC')}")
        osm_ts = batch.osm_timestamp.strftime('%Y-%m-%d %H:%M:%S UTC') if batch.osm_timestamp else "N/A"
        out(f"OSM Database Time:    {osm_ts}")
        out(f"Query Hash:           {batch.query_hash or 'N/A'}")
        out(f"Raw Payload SHA-256:  {batch.raw_payload_sha256 or 'N/A'}")

        if not r.raw_payload_file_exists:
            file_desc = "Missing from disk"
        elif r.raw_payload_sha256_match is True:
            file_desc = f"Verified (SHA-256 match, {r.raw_payload_file_size:,} bytes)"
        elif r.raw_payload_sha256_match is False:
            file_desc = self.style.ERROR(
                f"CHECKSUM MISMATCH (calculated {r.calculated_payload_sha256})"
            )
        else:
            size_str = f", {r.raw_payload_file_size:,} bytes" if r.raw_payload_file_size is not None else ""
            file_desc = f"Present on disk (no hash recorded{size_str})"

        out(f"Raw Payload Path:     {batch.raw_payload_path or 'N/A'} ({file_desc})")
        out(f"Attribution:          {batch.attribution}")

        if r.study_area:
            out(
                f"Associated StudyArea: {r.study_area.name} [slug: {r.study_area.slug}, id: {r.study_area.pk}] ({r.study_area_resolution_method})"
            )
        else:
            out(
                f"Associated StudyArea: {self.style.WARNING('None resolved (checked foreign key and metadata)')}"
            )

        # Audit Scope Summary
        out("\n" + self.style.HTTP_INFO("Audit Scope & Payload Reconciliation:"))
        if r.audit_scope == "complete_payload":
            out(f"  Scope Mode:                 {self.style.SUCCESS('COMPLETE PAYLOAD')} (Whole-payload audit including unchanged features)")
            out(f"  Raw Elements in Payload:    {r.payload_elements_count}")
            if r.parsed_elements_count is not None:
                out(f"  Parsed Elements:            {r.parsed_elements_count}")
            out(f"  Intentionally Skipped:      {len(r.skipped_elements_from_metadata)}")
            out(f"  Persisted in Database:      {r.persisted_features_count}")
            out(f"    • Created/Updated in Batch: {r.modified_in_batch_count} (source_batch={batch.pk})")
            out(f"    • Unchanged from Prior Batch: {r.unchanged_persisted_count} (source_batch preserved)")
            if r.missing_from_database_count > 0:
                out(self.style.ERROR(f"  Missing from Database:      {r.missing_from_database_count} (unpersisted payload elements)"))
            else:
                out(f"  Missing from Database:      0")
        else:
            out(f"  Scope Mode:                 {self.style.WARNING('SOURCE BATCH ONLY')} (Raw payload missing/unreadable)")
            out(f"  Persisted Features:         {r.persisted_features_count} (features directly associated via source_batch={batch.pk})")
            out(f"  Notice:                     Unchanged features from prior batches could not be resolved from raw payload.")

        meta = batch.metadata or {}
        if meta.get("duration_seconds"):
            out(f"Import Duration:      {meta['duration_seconds']}s")

        # 2. Category Counts
        out("\n" + self.style.SUCCESS(f"2. FEATURE COUNTS BY CATEGORY (Total in Scope: {r.total_features})"))
        out("-" * 80)
        out(f"{'Category':<20} {'Count':>10} {'Share':>10}")
        out("-" * 42)
        for cat, count in r.category_counts.items():
            pct = (count / r.total_features * 100) if r.total_features else 0.0
            out(f"{cat:<20} {count:>10} {pct:>9.1f}%")

        # 3. OSM Type Counts
        out("\n" + self.style.SUCCESS("3. FEATURE COUNTS BY OSM TYPE"))
        out("-" * 80)
        out(f"{'OSM Type':<20} {'Count':>10} {'Share':>10}")
        out("-" * 42)
        for osm_t, count in r.osm_type_counts.items():
            pct = (count / r.total_features * 100) if r.total_features else 0.0
            out(f"{osm_t:<20} {count:>10} {pct:>9.1f}%")

        # 4. Geometry Distribution
        out("\n" + self.style.SUCCESS("4. GEOMETRY TYPE DISTRIBUTION"))
        out("-" * 80)
        out(f"{'Geometry Type':<20} {'Count':>10} {'Share':>10}")
        out("-" * 42)
        if r.geometry_type_counts:
            for gtype, count in r.geometry_type_counts.items():
                pct = (count / r.total_features * 100) if r.total_features else 0.0
                out(f"{gtype:<20} {count:>10} {pct:>9.1f}%")
        else:
            out("No geometries present in this batch.")

        # 5. Missing and Invalid Geometries
        out("\n" + self.style.SUCCESS("5. GEOMETRY INTEGRITY & VALIDITY"))
        out("-" * 80)
        out(f"Ordinary Features Missing Geometry: {r.missing_geometry_count}")
        out(f"Invalid Geometries:                 {r.invalid_geometry_count}")
        out(f"Member-Backed Logical Relations:    {r.member_backed_relations_count}")
        if r.member_backed_relations_details:
            for rel in r.member_backed_relations_details:
                out(
                    f"  • {rel['osm_type']}/{rel['osm_id']} ({rel['name']}): "
                    f"{rel['members_count']} member(s), {rel['usable_members_count']} usable geom(s), "
                    f"{rel['unresolved_members_count']} unresolved ref(s)"
                )
        if r.missing_geometry_count == 0 and r.invalid_geometry_count == 0 and r.empty_relations_count == 0:
            out(self.style.SUCCESS("Geometry Check:       PASS (All spatial features valid; logical relations verified via members)"))
        else:
            reasons = []
            if r.missing_geometry_count > 0:
                reasons.append(f"{r.missing_geometry_count} ordinary missing")
            if r.invalid_geometry_count > 0:
                reasons.append(f"{r.invalid_geometry_count} invalid")
            if r.empty_relations_count > 0:
                reasons.append(f"{r.empty_relations_count} relation(s) without members")
            out(
                self.style.ERROR(
                    f"Geometry Check:       FAIL ({', '.join(reasons)})"
                )
            )
            for inv in r.invalid_geometries:
                out(f"  - {inv['osm_type']}/{inv['osm_id']} ({inv.get('name') or '<unnamed>'}): {inv['reason']}")

        # 6. Features Without Names
        out("\n" + self.style.SUCCESS("6. FEATURE NAMING & COMPLETENESS"))
        out("-" * 80)
        named_count = r.total_features - r.unnamed_count
        named_pct = (named_count / r.total_features * 100) if r.total_features else 0.0
        unnamed_pct = (r.unnamed_count / r.total_features * 100) if r.total_features else 0.0
        out(f"Named Features:       {named_count} ({named_pct:.1f}%)")
        out(f"Unnamed Features:     {r.unnamed_count} ({unnamed_pct:.1f}%)")
        if r.unnamed_by_category:
            out("\nUnnamed Breakdown by Category:")
            for cat, cnt in r.unnamed_by_category.items():
                total_cat = r.category_counts.get(cat, 0)
                cat_pct = (cnt / total_cat * 100) if total_cat else 0.0
                out(f"  - {cat:<16}: {cnt:>4} unnamed ({cat_pct:.1f}% of {cat})")

        if r.unnamed_sample:
            out("\nSample of Unnamed Features:")
            for smp in r.unnamed_sample[:5]:
                out(f"  - {smp['osm_type']}/{smp['osm_id']}: {smp['category']} [{smp['feature_class']}]")

        # 7. Duplicate OSM Identities
        out("\n" + self.style.SUCCESS("7. DUPLICATE OSM IDENTITIES"))
        out("-" * 80)
        out(f"Duplicate (osm_type, osm_id) in Scope:    {r.duplicate_identity_count}")
        out(f"Duplicate Identities Skipped in Batch:    {r.skipped_duplicates_count}")
        if r.duplicate_identity_count == 0 and r.skipped_duplicates_count == 0:
            out(self.style.SUCCESS("Duplicate Identity Check: PASS (Zero duplicate elements)"))
        else:
            if r.duplicate_identity_count > 0:
                out(self.style.ERROR("Found duplicate identities in database:"))
                for dup in r.duplicate_identities:
                    out(f"  - {dup['osm_type']}/{dup['osm_id']} appears {dup['count']} times")
            if r.skipped_duplicates_count > 0:
                out(
                    self.style.WARNING(
                        f"Note: {r.skipped_duplicates_count} duplicate elements were safely deduplicated during import."
                    )
                )

        # 8. Counts by Feature Class
        out("\n" + self.style.SUCCESS("8. COUNTS BY FEATURE CLASS"))
        out("-" * 80)
        out(f"{'Feature Class':<35} {'Category':<15} {'Count':>10}")
        out("-" * 62)
        for item in r.feature_class_counts:
            out(f"{item['feature_class']:<35} {item['category']:<15} {item['count']:>10}")

        # 9. Spatial Alignment (Inside vs Outside StudyArea)
        out("\n" + self.style.SUCCESS("9. SPATIAL ALIGNMENT WITH STUDY AREA"))
        out("-" * 80)
        if r.spatial_audit_available and r.study_area:
            out(f"Target StudyArea:             {r.study_area.name}")
            if r.is_query_bounding_box:
                out(
                    self.style.WARNING(
                        "NOTE: StudyArea is a rectangular query envelope / pilot window, not an official "
                        "administrative boundary. 100% spatial alignment confirms query bounds execution only."
                    )
                )

            valid_geom_total = r.total_features - r.missing_geometry_count
            within_pct = (r.strictly_within_count / valid_geom_total * 100) if valid_geom_total else 0.0
            border_pct = (r.boundary_intersecting_count / valid_geom_total * 100) if valid_geom_total else 0.0
            outside_pct = (r.outside_count / valid_geom_total * 100) if valid_geom_total else 0.0
            out(f"Strictly Within Boundary:     {r.strictly_within_count:>5} ({within_pct:.1f}%)")
            out(f"Intersecting / On Boundary:   {r.boundary_intersecting_count:>5} ({border_pct:.1f}%)")
            out(f"Outside StudyArea:            {r.outside_count:>5} ({outside_pct:.1f}%)")
            out(
                f"Total Intersecting StudyArea: {r.inside_count:>5} ({(r.inside_count / valid_geom_total * 100 if valid_geom_total else 0):.1f}%)"
            )
            if r.member_backed_relations_count > 0:
                out(
                    f"Logical Relations (member-backed): {r.member_backed_relations_count:>3} (geometry evaluated via station members)"
                )
            if r.missing_geometry_count > 0:
                out(
                    self.style.WARNING(
                        f"Missing Geometries (unaligned):   {r.missing_geometry_count} (ordinary features missing geometry cannot be tested)"
                    )
                )

            if r.outside_count == 0 and r.missing_geometry_count == 0:
                out(self.style.SUCCESS("Spatial Alignment Check:      PASS (All features intersect study area boundary)"))
            elif r.outside_count > 0:
                out(self.style.WARNING(f"Spatial Alignment Notice:     {r.outside_count} features fall outside the boundary."))
                out("Sample Features Outside Boundary:")
                for out_item in r.outside_sample[:5]:
                    out(
                        f"  - {out_item['osm_type']}/{out_item['osm_id']} ({out_item.get('name') or '<unnamed>'}): {out_item['category']} [{out_item['feature_class']}]"
                    )
        else:
            out(self.style.WARNING("Spatial alignment skipped: No StudyArea associated with this batch."))

        # 10. Suspicious Tags and Skipped Elements
        out("\n" + self.style.SUCCESS("10. SUSPICIOUS / UNSUPPORTED TAGS & SKIPPED ELEMENTS"))
        out("-" * 80)
        out(f"Skipped Elements During Ingestion: {len(r.skipped_elements_from_metadata)}")
        for sk in r.skipped_elements_from_metadata:
            out(f"  - {sk.get('osm_type', 'element')}/{sk.get('osm_id', 0)}: reason={sk.get('reason')}")
            if sk.get("tags"):
                out(f"    tags: {sk['tags']}")

        out(f"\nImported Features with Lifecycle/Suspicious Tags: {r.suspicious_tags_count}")
        for sus in r.suspicious_tags_sample[:8]:
            out(f"  - {sus['osm_type']}/{sus['osm_id']} ({sus['name']}) [{sus['category']}]: issues={', '.join(sus['issues'])}")
        if len(r.suspicious_tags_sample) > 8:
            out(f"    ... and {r.suspicious_tags_count - 8} more.")

        # Summary footer & Verdict
        out("\n" + self.style.MIGRATE_HEADING("=" * 80))
        if r.verdict_status == "FAIL":
            verdict_text = self.style.ERROR(f"AUDIT VERDICT: {r.verdict_status} ({r.verdict_summary})")
        elif r.verdict_status == "PASS_WITH_ADVISORIES":
            verdict_text = self.style.WARNING(f"AUDIT VERDICT: {r.verdict_status} ({r.verdict_summary})")
        else:
            verdict_text = self.style.SUCCESS(f"AUDIT VERDICT: {r.verdict_status} ({r.verdict_summary})")

        out(verdict_text)
        out(self.style.MIGRATE_HEADING("=" * 80))
