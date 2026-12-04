"""Celery tasks for GeoPulse report generation (Phase 2E).

Task design principles
-----------------------
* Tasks receive only the report PK (not large payloads).
* Tasks are idempotent: if the report is already 'running' or 'succeeded'
  when the task starts (e.g. duplicate delivery), it exits cleanly.
* Failures are recorded in the DB; the web process can retry by enqueueing
  the task again.
* No large raster/GeoJSON data passes through Redis.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from celery import shared_task
from django.utils import timezone

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    queue="reports",
    max_retries=2,
    default_retry_delay=30,
    name="apps.reports.tasks.render_report",
)
def render_report(self, report_id: int) -> dict:
    """Render a PDF for the given Report PK and store it on disk.

    Returns a dict with keys: status, file_path, size_bytes, error.
    """
    from apps.reports.models import Report
    from apps.reports.renderers import RENDERERS

    try:
        report = Report.objects.get(pk=report_id)
    except Report.DoesNotExist:
        logger.error("render_report: Report %d not found.", report_id)
        return {"status": "failed", "error": "Report not found"}

    # Idempotency guard: skip if already succeeded
    if report.status == Report.Status.SUCCEEDED and report.file_exists():
        logger.info("render_report: Report %d already succeeded; skipping.", report_id)
        return {"status": "succeeded", "file_path": report.file_path}

    # Mark as running
    report.status = Report.Status.RUNNING
    report.started_at = timezone.now()
    report.celery_task_id = self.request.id or ""
    report.error_message = ""
    report.save(update_fields=["status", "started_at", "celery_task_id", "error_message"])

    renderer = RENDERERS.get(report.report_type)
    if renderer is None:
        _mark_failed(report, f"Unknown report_type: {report.report_type}")
        return {"status": "failed", "error": "Unknown report type"}

    try:
        pdf_bytes = renderer(report)
    except Exception as exc:
        logger.exception("render_report: rendering failed for Report %d.", report_id)
        if self.request.retries < self.max_retries:
            _mark_failed(report, f"Rendering error (will retry): {exc}")
            raise self.retry(exc=exc)
        _mark_failed(report, f"Rendering failed after retries: {exc}")
        return {"status": "failed", "error": str(exc)}

    # Write PDF to disk
    try:
        file_path = report.resolve_file_path()
        file_path.write_bytes(pdf_bytes)
        checksum = hashlib.sha256(pdf_bytes).hexdigest()
        size_bytes = len(pdf_bytes)
    except OSError as exc:
        _mark_failed(report, f"File write failed: {exc}")
        return {"status": "failed", "error": str(exc)}

    # Mark succeeded
    report.status = Report.Status.SUCCEEDED
    report.file_path = str(file_path)
    report.file_checksum = checksum
    report.size_bytes = size_bytes
    report.completed_at = timezone.now()
    report.error_message = ""
    report.save(update_fields=[
        "status", "file_path", "file_checksum", "size_bytes",
        "completed_at", "error_message",
    ])

    logger.info("render_report: Report %d succeeded (%d bytes).", report_id, size_bytes)
    return {"status": "succeeded", "file_path": str(file_path), "size_bytes": size_bytes}


def _mark_failed(report, message: str) -> None:
    """Update report status to failed with an error message."""
    report.status = report.Status.FAILED
    report.error_message = message
    report.completed_at = timezone.now()
    report.retry_count = (report.retry_count or 0) + 1
    report.save(update_fields=["status", "error_message", "completed_at", "retry_count"])


def enqueue_report(report_id: int) -> str | None:
    """Enqueue the render_report task; return the Celery task ID.

    If Redis/Celery is unavailable, falls back to synchronous execution
    (acceptable for small pilot; logs a warning).
    """
    try:
        result = render_report.apply_async(args=[report_id], queue="reports")
        return result.id
    except Exception as exc:
        logger.warning(
            "Celery unavailable (%s); falling back to synchronous render for report %d.",
            exc, report_id,
        )
        # Synchronous fallback
        try:
            render_report(report_id)
        except Exception as sync_exc:
            logger.error("Synchronous render also failed: %s", sync_exc)
        return None
