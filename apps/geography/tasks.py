"""Celery tasks for GeoPulse StudyArea preparation pipeline (Phase 2F)."""

from __future__ import annotations

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    max_retries=2,
    default_retry_delay=15,
    name="apps.geography.tasks.prepare_study_area_task",
)
def prepare_study_area_task(self, preparation_id: int) -> dict:
    """Execute asynchronous data preparation pipeline for a StudyArea."""
    from apps.geography.models import StudyAreaPreparation
    from apps.geography.preparation.service import run_preparation_pipeline

    try:
        prep = StudyAreaPreparation.objects.get(pk=preparation_id)
    except StudyAreaPreparation.DoesNotExist:
        logger.error("prepare_study_area_task: Preparation %d not found.", preparation_id)
        return {"status": "failed", "error": "Preparation record not found"}

    # Idempotency check: if already completed, exit cleanly
    if prep.status in [
        StudyAreaPreparation.Status.SUCCEEDED,
        StudyAreaPreparation.Status.PARTIAL,
        StudyAreaPreparation.Status.CANCELLED,
    ]:
        logger.info("prepare_study_area_task: %s already finished in state %s.", prep, prep.status)
        return {"status": prep.status, "id": prep.id}

    try:
        result_prep = run_preparation_pipeline(preparation_id)
        return {
            "status": result_prep.status,
            "id": result_prep.id,
            "study_area_slug": result_prep.study_area.slug,
            "progress_pct": result_prep.progress_pct,
        }
    except Exception as exc:
        logger.exception("prepare_study_area_task: failed with error: %s", exc)
        try:
            prep.refresh_from_db()
            prep.status = StudyAreaPreparation.Status.FAILED
            prep.stage = StudyAreaPreparation.Stage.FAILED
            prep.error_message = str(exc)
            prep.add_log(f"Unhandled pipeline error: {exc}", level="error")
            prep.save()
        except Exception:
            pass
        return {"status": "failed", "error": str(exc)}
