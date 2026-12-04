"""Management command to audit, inventory, and safely clean up regional data artifacts (Phase 2F Gate F4)."""

from __future__ import annotations

import os
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.geography.models import RegionalDataArtifact, StudyAreaDatasetLink
from apps.geography.preparation.artifacts import discover_and_register_local_artifacts


class Command(BaseCommand):
    help = "Inventory regional data artifacts and clean up unreferenced scratch files (DRY-RUN by default)."

    def add_arguments(self, parser):
        parser.add_arguments = None
        parser.add_argument(
            "--execute",
            action="store_true",
            default=False,
            help="Actually delete unreferenced/stale artifacts from disk. Default is DRY-RUN.",
        )
        parser.add_argument(
            "--prune-stale",
            action="store_true",
            default=False,
            help="Target only artifacts explicitly marked as 'stale' or 'failed'.",
        )

    def handle(self, *args, **options):
        execute = options["execute"]
        prune_stale = options["prune_stale"]
        base_dir = Path(settings.BASE_DIR)

        # 1. Sync & Discover local artifacts
        discover_and_register_local_artifacts()

        artifacts = RegionalDataArtifact.objects.all().order_by("artifact_type", "name")
        self.stdout.write("=" * 78)
        self.stdout.write("  GeoPulse Regional Data Artifact Inventory & Storage Lifecycle")
        self.stdout.write("=" * 78)
        self.stdout.write(f"Mode: {'EXECUTE (Active Deletion)' if execute else 'DRY-RUN (Simulated Audit)'}")
        self.stdout.write("-" * 78)

        total_bytes = 0
        referenced_bytes = 0
        reclaimable_bytes = 0
        reclaimable_count = 0

        self.stdout.write(f"{'ID':<4} {'Type':<16} {'Size (MB)':<10} {'Refs':<6} {'Status':<8} {'Name':<32}")
        self.stdout.write("-" * 78)

        for art in artifacts:
            ref_count = art.study_area_links.filter(is_active=True).count()
            file_path = base_dir / art.file_path if art.file_path else None
            exists_on_disk = file_path.is_file() if file_path else False
            size_mb = (art.file_size_bytes / (1024 * 1024)) if art.file_size_bytes else 0.0
            total_bytes += art.file_size_bytes

            is_referenced = ref_count > 0
            if is_referenced:
                referenced_bytes += art.file_size_bytes
                status_label = "ACTIVE"
            else:
                status_label = "UNREF"

            self.stdout.write(
                f"{art.id:<4} {art.artifact_type:<16} {size_mb:<10.2f} {ref_count:<6} {status_label:<8} {art.name[:32]}"
            )

            # Determine eligibility for cleanup
            eligible = False
            if not is_referenced:
                if prune_stale:
                    eligible = art.status in [
                        RegionalDataArtifact.Status.STALE,
                        RegionalDataArtifact.Status.FAILED,
                    ]
                else:
                    # In normal cleanup, unreferenced artifacts with status 'stale' or 'failed' are eligible
                    eligible = art.status in [
                        RegionalDataArtifact.Status.STALE,
                        RegionalDataArtifact.Status.FAILED,
                    ]

            if eligible:
                reclaimable_count += 1
                reclaimable_bytes += art.file_size_bytes
                if execute and exists_on_disk:
                    try:
                        os.remove(file_path)
                        art.delete()
                        self.stdout.write(self.style.WARNING(f"  -> Deleted unreferenced artifact file: {file_path}"))
                    except Exception as exc:
                        self.stdout.write(self.style.ERROR(f"  -> Failed to delete {file_path}: {exc}"))
                elif not execute:
                    self.stdout.write(self.style.NOTICE(f"  -> [Dry-run] Would delete unreferenced file: {art.file_path}"))

        self.stdout.write("-" * 78)
        self.stdout.write(f"Total Discovered Artifacts:   {artifacts.count()}")
        self.stdout.write(f"Total Disk Usage:             {total_bytes / (1024 * 1024):.2f} MB")
        self.stdout.write(f"Protected (Active Refs):      {referenced_bytes / (1024 * 1024):.2f} MB")
        self.stdout.write(f"Reclaimable Storage:          {reclaimable_bytes / (1024 * 1024):.2f} MB ({reclaimable_count} candidate(s))")

        if not execute and reclaimable_count > 0:
            self.stdout.write(self.style.SUCCESS("\nTo delete reclaimable files, re-run with --execute."))
        self.stdout.write("=" * 78)
