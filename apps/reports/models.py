"""Report persistence models for GeoPulse Phase 2E.

Design decisions
----------------
* ``Report`` stores metadata only.  The actual PDF bytes live on the
  filesystem at ``GEOPULSE_REPORTS_DIR/<owner_id>/<report_id>_<checksum[:8]>.pdf``.
  Filesystem paths are NEVER exposed to end-users via the API; only the
  ``/api/v1/reports/<id>/download/`` endpoint streams the bytes.

* Status transitions: queued → running → succeeded | failed.
  ``regenerate`` moves a failed or succeeded report back to ``queued`` and
  enqueues a new Celery task.  A report already in ``running`` state cannot
  be regenerated until it finishes.

* Duplicate-submission prevention: each report has a ``parameter_fingerprint``
  (SHA-256 of run/scenario PK + report_type).  Submitting a second identical
  request within 5 minutes of an in-flight one returns the existing record
  rather than creating a duplicate.

* Ownership: only the ``owner`` can download, regenerate, or delete.  Demo
  runs (``AnalysisRun.owner`` is null) allow any authenticated user to
  generate a report owned by themselves.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from django.conf import settings
from django.db import models
from django.utils import timezone


def _reports_dir() -> Path:
    """Return (and create if needed) the directory where PDFs are stored."""
    base = Path(getattr(settings, "GEOPULSE_REPORTS_DIR", "/tmp/geopulse_reports"))
    base.mkdir(parents=True, exist_ok=True)
    return base


class Report(models.Model):
    """Metadata record for one generated PDF report.

    The PDF file itself is stored on the filesystem, not in the database.
    Use ``file_path`` only on the server side; never return it via the API.
    """

    class ReportType(models.TextChoices):
        ACCESSIBILITY_AUDIT = "accessibility_audit", "Infrastructure Accessibility Audit"
        GAP_ANALYSIS = "gap_analysis", "Infrastructure Gap Report"
        PLACEMENT_SCENARIO = "placement_scenario", "Facility Placement Scenario Report"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    # --- ownership ---
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="reports",
        help_text="User that requested this report.",
    )

    # --- report type ---
    report_type = models.CharField(
        max_length=32,
        choices=ReportType.choices,
        db_index=True,
    )

    # --- related objects (at most one is set) ---
    related_run = models.ForeignKey(
        "accessibility.AnalysisRun",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reports",
        help_text="AnalysisRun this report is derived from (Audit or Gap).",
    )
    related_scenario = models.ForeignKey(
        "accessibility.FacilityPlacementScenario",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reports",
        help_text="FacilityPlacementScenario this report is derived from.",
    )

    # --- duplicate-prevention fingerprint ---
    parameter_fingerprint = models.CharField(
        max_length=64,
        db_index=True,
        help_text="SHA-256 of (report_type, run_id or scenario_id).  Used to detect duplicate requests.",
    )

    # --- generated file ---
    file_path = models.CharField(
        max_length=500,
        blank=True,
        help_text="Absolute filesystem path to the generated PDF.  Not exposed via API.",
    )
    file_checksum = models.CharField(
        max_length=64,
        blank=True,
        help_text="SHA-256 hex digest of the generated PDF bytes.",
    )
    size_bytes = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="File size of the generated PDF in bytes.",
    )

    # --- job status ---
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
    )
    celery_task_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Celery task ID for status polling.",
    )
    error_message = models.TextField(blank=True)
    retry_count = models.PositiveSmallIntegerField(default=0)

    # --- timestamps ---
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Report #{self.pk} [{self.get_report_type_display()}, {self.status}]"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def make_fingerprint(report_type: str, run_id: int | None, scenario_id: int | None) -> str:
        """Return a deterministic SHA-256 fingerprint for duplicate detection."""
        raw = f"{report_type}:run={run_id}:scenario={scenario_id}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def resolve_file_path(self) -> Path:
        """Return the canonical filesystem path for this report's PDF."""
        owner_dir = _reports_dir() / str(self.owner_id)
        owner_dir.mkdir(parents=True, exist_ok=True)
        name = f"report_{self.pk}_{self.report_type}.pdf"
        return owner_dir / name

    def file_exists(self) -> bool:
        """Return True if the PDF file exists on disk."""
        if not self.file_path:
            return False
        return Path(self.file_path).exists()
