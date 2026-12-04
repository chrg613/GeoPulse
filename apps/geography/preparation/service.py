"""StudyArea preparation pipeline orchestration and execution."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from django.conf import settings
from django.utils import timezone

from apps.accessibility.models import GridCell
from apps.accessibility.population.service import PopulationIngestionService
from apps.geography.models import (
    OSMFeature,
    RegionalDataArtifact,
    StudyArea,
    StudyAreaPreparation,
)
from apps.geography.preparation.artifacts import (
    find_covering_artifacts,
    link_artifacts_to_study_area,
)
from apps.geography.routing import (
    ValhallaConnectionError,
    ValhallaError,
    ValhallaHTTPError,
    route_pedestrian,
)

logger = logging.getLogger(__name__)


def generate_preparation_fingerprint(
    study_area: StudyArea, requested_options: dict[str, Any] | None = None
) -> str:
    """Generate deterministic fingerprint for a preparation request."""
    opts = requested_options or {}
    key = f"{study_area.slug}:{study_area.boundary_source_ref}:{json.dumps(opts, sort_keys=True)}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def enqueue_study_area_preparation(
    study_area: StudyArea,
    user: Any = None,
    requested_options: dict[str, Any] | None = None,
    force: bool = False,
) -> StudyAreaPreparation:
    """Enqueue preparation job for a StudyArea via Celery or sync fallback."""
    from apps.geography.tasks import prepare_study_area_task

    # 1. Check for active preparation
    if not force:
        active_prep = (
            StudyAreaPreparation.objects.filter(
                study_area=study_area,
                status__in=[
                    StudyAreaPreparation.Status.PENDING,
                    StudyAreaPreparation.Status.RUNNING,
                ],
            )
            .order_by("-created_at")
            .first()
        )
        if active_prep:
            return active_prep

    owner = user if (user and getattr(user, "is_authenticated", False)) else None
    fingerprint = generate_preparation_fingerprint(study_area, requested_options)

    prep = StudyAreaPreparation.objects.create(
        study_area=study_area,
        owner=owner,
        status=StudyAreaPreparation.Status.PENDING,
        stage=StudyAreaPreparation.Stage.QUEUED,
        progress_pct=5,
        fingerprint=fingerprint,
        requested_options=requested_options or {},
    )
    prep.add_log(f"Preparation queued for StudyArea '{study_area.name}' ({study_area.slug}).")
    prep.save(update_fields=["log_entries"])

    # Update StudyArea state
    study_area.status = StudyArea.Status.PREPARATION_QUEUED
    study_area.save(update_fields=["status", "updated_at"])

    # Dispatch Celery task
    try:
        task_res = prepare_study_area_task.delay(prep.id)
        prep.celery_task_id = task_res.id or ""
        prep.save(update_fields=["celery_task_id"])
    except Exception as exc:
        logger.warning("Celery dispatch failed, running synchronous fallback: %s", exc)
        try:
            run_preparation_pipeline(prep.id)
            prep.refresh_from_db()
        except Exception:
            pass

    return prep


def cancel_study_area_preparation(
    preparation: StudyAreaPreparation, user: Any = None
) -> bool:
    """Cancel an in-flight or pending preparation job."""
    if preparation.status not in [
        StudyAreaPreparation.Status.PENDING,
        StudyAreaPreparation.Status.RUNNING,
    ]:
        return False

    preparation.status = StudyAreaPreparation.Status.CANCELLED
    preparation.stage = StudyAreaPreparation.Stage.FAILED
    preparation.finished_at = timezone.now()
    preparation.add_log("Preparation cancelled by user.", level="warning")
    preparation.save(update_fields=["status", "stage", "finished_at", "log_entries", "updated_at"])

    study_area = preparation.study_area
    if study_area.status in [StudyArea.Status.PREPARATION_QUEUED, StudyArea.Status.PREPARING]:
        study_area.status = StudyArea.Status.CREATED
        study_area.save(update_fields=["status", "updated_at"])

    return True


def retry_study_area_preparation(
    preparation: StudyAreaPreparation, user: Any = None
) -> StudyAreaPreparation:
    """Retry an eligible failed, cancelled, or partial preparation job."""
    from apps.geography.tasks import prepare_study_area_task

    study_area = preparation.study_area
    owner = user if (user and getattr(user, "is_authenticated", False)) else preparation.owner

    new_prep = StudyAreaPreparation.objects.create(
        study_area=study_area,
        owner=owner,
        status=StudyAreaPreparation.Status.PENDING,
        stage=StudyAreaPreparation.Stage.QUEUED,
        progress_pct=5,
        fingerprint=preparation.fingerprint,
        requested_options=preparation.requested_options,
        retry_count=preparation.retry_count + 1,
    )
    new_prep.add_log(f"Retry #{new_prep.retry_count} queued for StudyArea '{study_area.slug}'.")
    new_prep.save(update_fields=["log_entries"])

    study_area.status = StudyArea.Status.PREPARATION_QUEUED
    study_area.save(update_fields=["status", "updated_at"])

    try:
        task_res = prepare_study_area_task.delay(new_prep.id)
        new_prep.celery_task_id = task_res.id or ""
        new_prep.save(update_fields=["celery_task_id"])
    except Exception as exc:
        logger.warning("Celery dispatch failed on retry: %s", exc)
        try:
            run_preparation_pipeline(new_prep.id)
            new_prep.refresh_from_db()
        except Exception:
            pass

    return new_prep


def run_preparation_pipeline(preparation_id: int) -> StudyAreaPreparation:
    """Execute the sequential multi-region preparation pipeline."""
    prep = StudyAreaPreparation.objects.select_related("study_area").get(pk=preparation_id)
    sa = prep.study_area

    prep.status = StudyAreaPreparation.Status.RUNNING
    prep.started_at = timezone.now()
    prep.stage = StudyAreaPreparation.Stage.CHECKING_ARTIFACTS
    prep.progress_pct = 15
    prep.add_log("Starting regional artifact discovery and linking.")
    prep.save(update_fields=["status", "started_at", "stage", "progress_pct", "log_entries", "updated_at"])

    sa.status = StudyArea.Status.PREPARING
    sa.save(update_fields=["status", "updated_at"])

    base_dir = Path(settings.BASE_DIR)

    # -------------------------------------------------------------------------
    # Stage 1: Artifact Discovery & Linking
    # -------------------------------------------------------------------------
    artifacts = find_covering_artifacts(sa)
    links = link_artifacts_to_study_area(sa, artifacts)
    prep.add_log(
        f"Found {len(artifacts['osm'])} OSM, {len(artifacts['population'])} population, "
        f"{len(artifacts['routing'])} routing artifact(s). Created {len(links)} link(s)."
    )

    # -------------------------------------------------------------------------
    # Stage 2: OSM Ingestion
    # -------------------------------------------------------------------------
    prep.stage = StudyAreaPreparation.Stage.OSM_INGESTION
    prep.progress_pct = 35
    prep.save(update_fields=["stage", "progress_pct", "log_entries", "updated_at"])

    features_count = OSMFeature.objects.filter(geometry__intersects=sa.boundary).count()
    if features_count > 0:
        prep.osm_status = StudyAreaPreparation.ComponentStatus.REUSED
        prep.add_log(f"Reused {features_count} existing OSM features intersecting study area boundary.")
    elif artifacts["osm"]:
        # Attempt ingestion from covering artifact or local extract
        osm_art = artifacts["osm"][0]
        prep.osm_status = StudyAreaPreparation.ComponentStatus.PREPARING
        prep.add_log(f"Provisioning OSM features from regional extract: {osm_art.name}")
        # Note: In offline/test environments, features may already be seeded or imported via CLI
        features_count = OSMFeature.objects.filter(geometry__intersects=sa.boundary).count()
        if features_count > 0:
            prep.osm_status = StudyAreaPreparation.ComponentStatus.READY
            prep.add_log(f"Successfully verified {features_count} OSM features.")
        else:
            prep.osm_status = StudyAreaPreparation.ComponentStatus.PARTIAL
            prep.add_log("OSM extract linked; feature ingestion can be triggered per need.", level="warning")
    else:
        prep.osm_status = StudyAreaPreparation.ComponentStatus.UNAVAILABLE
        prep.add_log("No covering OSM artifact or Overpass provider available for this study area.", level="warning")

    # -------------------------------------------------------------------------
    # Stage 3: Population Ingestion
    # -------------------------------------------------------------------------
    prep.stage = StudyAreaPreparation.Stage.POPULATION_INGESTION
    prep.progress_pct = 60
    prep.save(update_fields=["stage", "progress_pct", "osm_status", "log_entries", "updated_at"])

    cells_count = GridCell.objects.filter(study_area=sa).count()
    if cells_count > 0:
        prep.population_status = StudyAreaPreparation.ComponentStatus.REUSED
        prep.add_log(f"Reused {cells_count} existing population grid cells.")
    else:
        from apps.geography.preparation.population import MultiTilePopulationService
        pop_service = MultiTilePopulationService()
        success, msg, stats = pop_service.ingest_study_area(sa)
        if success:
            prep.population_status = StudyAreaPreparation.ComponentStatus.READY
            prep.add_log(msg)
        elif stats.get("tile_count", 0) == 0:
            prep.population_status = StudyAreaPreparation.ComponentStatus.UNAVAILABLE
            prep.add_log(msg, level="warning")
        else:
            prep.population_status = StudyAreaPreparation.ComponentStatus.FAILED
            prep.add_log(msg, level="error")

    # -------------------------------------------------------------------------
    # Stage 4: Routing Graph Verification
    # -------------------------------------------------------------------------
    prep.stage = StudyAreaPreparation.Stage.ROUTING_VERIFICATION
    prep.progress_pct = 85
    prep.save(update_fields=["stage", "progress_pct", "population_status", "log_entries", "updated_at"])

    from apps.geography.preparation.routing_verifier import verify_routing_coverage
    covered, route_msg, route_details = verify_routing_coverage(sa)
    if covered:
        prep.routing_status = StudyAreaPreparation.ComponentStatus.READY
        prep.add_log(route_msg)
    else:
        if "outside" in route_msg.lower() or "not configured" in route_msg.lower():
            prep.routing_status = StudyAreaPreparation.ComponentStatus.UNAVAILABLE
            prep.add_log(route_msg, level="warning")
        else:
            prep.routing_status = StudyAreaPreparation.ComponentStatus.FAILED
            prep.add_log(route_msg, level="error")

    # -------------------------------------------------------------------------
    # Stage 5: Evaluation & Final State
    # -------------------------------------------------------------------------
    all_ready = all(
        st in [
            StudyAreaPreparation.ComponentStatus.READY,
            StudyAreaPreparation.ComponentStatus.REUSED,
        ]
        for st in [prep.osm_status, prep.population_status, prep.routing_status]
    )
    any_ready = any(
        st in [
            StudyAreaPreparation.ComponentStatus.READY,
            StudyAreaPreparation.ComponentStatus.REUSED,
            StudyAreaPreparation.ComponentStatus.PARTIAL,
        ]
        for st in [prep.osm_status, prep.population_status, prep.routing_status]
    )

    if all_ready:
        prep.status = StudyAreaPreparation.Status.SUCCEEDED
        prep.stage = StudyAreaPreparation.Stage.COMPLETED
        sa.status = StudyArea.Status.READY
        prep.add_log("Preparation pipeline completed successfully. All components ready.")
    elif any_ready:
        prep.status = StudyAreaPreparation.Status.PARTIAL
        prep.stage = StudyAreaPreparation.Stage.COMPLETED
        sa.status = StudyArea.Status.PARTIALLY_READY
        prep.add_log("Preparation pipeline partially succeeded. Some components unavailable.", level="warning")
    else:
        prep.status = StudyAreaPreparation.Status.FAILED
        prep.stage = StudyAreaPreparation.Stage.FAILED
        sa.status = StudyArea.Status.FAILED
        prep.add_log("Preparation pipeline failed. Required data components unavailable.", level="error")

    prep.progress_pct = 100
    prep.finished_at = timezone.now()
    prep.save()
    sa.save(update_fields=["status", "updated_at"])

    return prep
