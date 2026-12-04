"""API views for the reports app (Phase 2E).

Endpoints:
  GET  /api/v1/reports/                   list owner's reports
  POST /api/v1/reports/                   request a new report
  GET  /api/v1/reports/<id>/              retrieve one report's metadata
  GET  /api/v1/reports/<id>/download/     stream the PDF file
  POST /api/v1/reports/<id>/retry/        re-queue a failed/succeeded report
  DELETE /api/v1/reports/<id>/            delete report + file

Workspace summary:
  GET  /api/v1/workspace/summary/         counts of owned resources

All endpoints require the user to be logged in (session auth + CSRF for
unsafe methods).  Anonymous users receive 401.  A user cannot access another
user's report by guessing IDs — 404 is returned (not 403, to avoid leaking
existence).
"""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.http import (
    FileResponse,
    HttpRequest,
    HttpResponse,
    JsonResponse,
)
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_http_methods

logger = logging.getLogger(__name__)

_DEDUP_WINDOW_SECONDS = 300  # 5 minutes


def _json_401(msg: str = "Authentication required.") -> JsonResponse:
    return JsonResponse({"error": msg}, status=401)


def _require_auth(request: HttpRequest):
    """Return None if authenticated, else a 401 response."""
    if not request.user.is_authenticated:
        return _json_401()
    return None


def _report_to_json(report) -> dict:
    """Serialise a Report to a JSON-safe dict (never expose file_path)."""
    return {
        "id": report.pk,
        "report_type": report.report_type,
        "report_type_display": report.get_report_type_display(),
        "status": report.status,
        "related_run_id": report.related_run_id,
        "related_scenario_id": report.related_scenario_id,
        "size_bytes": report.size_bytes,
        "retry_count": report.retry_count,
        "error_message": report.error_message if report.status == "failed" else "",
        "created_at": report.created_at.isoformat(),
        "completed_at": report.completed_at.isoformat() if report.completed_at else None,
        "download_url": f"/api/v1/reports/{report.pk}/download/" if report.status == "succeeded" else None,
    }


@require_http_methods(["GET", "POST"])
def reports_collection(request: HttpRequest) -> JsonResponse:
    """GET: list; POST: create a new report request."""
    guard = _require_auth(request)
    if guard:
        return guard

    from apps.reports.models import Report
    from apps.reports.tasks import enqueue_report
    from apps.accessibility.models import AnalysisRun, FacilityPlacementScenario

    if request.method == "GET":
        reports = Report.objects.filter(owner=request.user).order_by("-created_at")[:50]
        return JsonResponse({"reports": [_report_to_json(r) for r in reports]})

    # POST — parse and validate body
    import json as _json
    try:
        body = _json.loads(request.body)
    except Exception:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    report_type = body.get("report_type", "")
    run_id = body.get("run_id")
    scenario_id = body.get("scenario_id")

    VALID_TYPES = {
        "accessibility_audit": ("run_id",),
        "gap_analysis": ("run_id",),
        "placement_scenario": ("scenario_id",),
    }
    if report_type not in VALID_TYPES:
        return JsonResponse(
            {"error": f"Invalid report_type. Choose one of: {', '.join(VALID_TYPES)}."},
            status=400,
        )

    # Validate that the referenced object exists and is accessible
    run = None
    scenario = None
    if report_type in ("accessibility_audit", "gap_analysis"):
        if not run_id:
            return JsonResponse({"error": "run_id is required for this report_type."}, status=400)
        try:
            run = AnalysisRun.objects.get(pk=run_id)
        except AnalysisRun.DoesNotExist:
            return JsonResponse({"error": "AnalysisRun not found."}, status=404)
        # Access control: owner or null (demo) run only
        if run.owner is not None and run.owner_id != request.user.pk:
            return JsonResponse({"error": "AnalysisRun not found."}, status=404)
        if run.status != "succeeded":
            return JsonResponse({"error": "AnalysisRun must be in succeeded status."}, status=400)
    elif report_type == "placement_scenario":
        if not scenario_id:
            return JsonResponse({"error": "scenario_id is required for this report_type."}, status=400)
        try:
            scenario = FacilityPlacementScenario.objects.get(pk=scenario_id)
        except FacilityPlacementScenario.DoesNotExist:
            return JsonResponse({"error": "FacilityPlacementScenario not found."}, status=404)
        if scenario.owner is not None and scenario.owner_id != request.user.pk:
            return JsonResponse({"error": "FacilityPlacementScenario not found."}, status=404)

    # Duplicate-submission guard
    fingerprint = Report.make_fingerprint(report_type, run_id, scenario_id)
    recent_duplicate = (
        Report.objects.filter(
            owner=request.user,
            parameter_fingerprint=fingerprint,
            status__in=["queued", "running"],
        )
        .filter(created_at__gte=timezone.now() - timezone.timedelta(seconds=_DEDUP_WINDOW_SECONDS))
        .first()
    )
    if recent_duplicate:
        return JsonResponse(
            {"report": _report_to_json(recent_duplicate), "deduplicated": True},
            status=200,
        )

    # Create the report record
    report = Report.objects.create(
        owner=request.user,
        report_type=report_type,
        related_run=run,
        related_scenario=scenario,
        parameter_fingerprint=fingerprint,
        status=Report.Status.QUEUED,
    )

    # Enqueue Celery task (falls back to synchronous if Redis unavailable)
    task_id = enqueue_report(report.pk)
    if task_id:
        report.celery_task_id = task_id
        report.save(update_fields=["celery_task_id"])

    return JsonResponse({"report": _report_to_json(report)}, status=201)


@require_http_methods(["GET"])
def report_detail(request: HttpRequest, report_id: int) -> JsonResponse:
    """Retrieve metadata for a single report."""
    guard = _require_auth(request)
    if guard:
        return guard

    from apps.reports.models import Report

    report = get_object_or_404(Report, pk=report_id, owner=request.user)
    return JsonResponse({"report": _report_to_json(report)})


@require_http_methods(["GET"])
def report_download(request: HttpRequest, report_id: int) -> HttpResponse:
    """Stream the generated PDF file."""
    guard = _require_auth(request)
    if guard:
        return guard

    from apps.reports.models import Report

    report = get_object_or_404(Report, pk=report_id, owner=request.user)
    if report.status != Report.Status.SUCCEEDED:
        return JsonResponse({"error": "Report is not ready for download."}, status=409)
    if not report.file_exists():
        return JsonResponse({"error": "Report file not found on disk."}, status=404)

    file_path = Path(report.file_path)
    response = FileResponse(
        file_path.open("rb"),
        content_type="application/pdf",
    )
    safe_name = f"geopulse_report_{report.pk}_{report.report_type}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    return response


@require_http_methods(["POST"])
def report_retry(request: HttpRequest, report_id: int) -> JsonResponse:
    """Re-queue a failed or succeeded report for regeneration."""
    guard = _require_auth(request)
    if guard:
        return guard

    from apps.reports.models import Report
    from apps.reports.tasks import enqueue_report

    report = get_object_or_404(Report, pk=report_id, owner=request.user)
    if report.status == Report.Status.RUNNING:
        return JsonResponse({"error": "Report is currently running; wait for it to finish."}, status=409)

    report.status = Report.Status.QUEUED
    report.error_message = ""
    report.file_path = ""
    report.file_checksum = ""
    report.size_bytes = None
    report.completed_at = None
    report.save(update_fields=[
        "status", "error_message", "file_path", "file_checksum",
        "size_bytes", "completed_at",
    ])

    task_id = enqueue_report(report.pk)
    if task_id:
        report.celery_task_id = task_id
        report.save(update_fields=["celery_task_id"])

    return JsonResponse({"report": _report_to_json(report)})


@require_http_methods(["DELETE"])
def report_delete(request: HttpRequest, report_id: int) -> JsonResponse:
    """Delete a report and its file."""
    guard = _require_auth(request)
    if guard:
        return guard

    from apps.reports.models import Report

    report = get_object_or_404(Report, pk=report_id, owner=request.user)
    if report.status == Report.Status.RUNNING:
        return JsonResponse({"error": "Report is currently running; cannot delete."}, status=409)

    # Remove file from disk
    if report.file_path:
        try:
            Path(report.file_path).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove report file %s: %s", report.file_path, exc)

    report.delete()
    return JsonResponse({"deleted": True}, status=200)


@require_http_methods(["GET"])
def workspace_summary(request: HttpRequest) -> JsonResponse:
    """Return counts of the authenticated user's owned resources."""
    guard = _require_auth(request)
    if guard:
        return guard

    from apps.accessibility.models import AnalysisRun, AnalysisProfile, FacilityPlacementScenario
    from apps.reports.models import Report

    # Demo (null-owner) runs are always readable; don't count them as "owned"
    owned_runs = AnalysisRun.objects.filter(owner=request.user).count()
    demo_runs = AnalysisRun.objects.filter(owner__isnull=True).count()
    owned_profiles = AnalysisProfile.objects.filter(owner=request.user).count()
    system_profiles = AnalysisProfile.objects.filter(owner__isnull=True).count()
    owned_scenarios = FacilityPlacementScenario.objects.filter(owner=request.user).count()
    reports_by_status = {
        r["status"]: r["cnt"]
        for r in Report.objects.filter(owner=request.user)
        .values("status")
        .annotate(cnt=__import__("django.db.models", fromlist=["Count"]).Count("id"))
    }

    return JsonResponse({
        "owned_runs": owned_runs,
        "demo_runs": demo_runs,
        "owned_profiles": owned_profiles,
        "system_profiles": system_profiles,
        "owned_scenarios": owned_scenarios,
        "reports": reports_by_status,
    })
