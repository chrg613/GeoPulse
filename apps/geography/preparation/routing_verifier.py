"""Routing coverage verification and graph compatibility checks for Phase 2F."""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings

from apps.geography.models import RegionalDataArtifact, StudyArea
from apps.geography.routing import (
    ValhallaConnectionError,
    ValhallaError,
    ValhallaHTTPError,
    ValhallaMissingConfigError,
    route_pedestrian,
)

logger = logging.getLogger(__name__)


def verify_routing_coverage(study_area: StudyArea) -> tuple[bool, str, dict[str, Any]]:
    """Verify that the active Valhalla routing engine covers the given StudyArea.

    Returns:
        (is_covered, diagnostic_message, details_dict)
    """
    base_url = getattr(settings, "VALHALLA_BASE_URL", "http://localhost:8002")
    if not base_url:
        return False, "VALHALLA_BASE_URL is not configured.", {"error": "missing_config"}

    # 1. Check registered routing graph artifacts
    covering_graphs = RegionalDataArtifact.objects.filter(
        artifact_type=RegionalDataArtifact.ArtifactType.VALHALLA_GRAPH,
        status=RegionalDataArtifact.Status.READY,
        coverage_extent__intersects=study_area.boundary,
    )

    details: dict[str, Any] = {
        "router_url": base_url,
        "covering_graph_count": covering_graphs.count(),
        "graph_names": list(covering_graphs.values_list("name", flat=True)),
    }

    # 2. Live point test at centroid
    centroid = study_area.boundary.centroid
    origin = (round(centroid.x, 5), round(centroid.y, 5))
    dest = (round(centroid.x + 0.001, 5), round(centroid.y + 0.001, 5))

    try:
        res = route_pedestrian(origin=origin, destination=dest)
        details.update({
            "test_route_distance_m": res.distance_metres,
            "test_route_duration_s": res.duration_seconds,
            "snapped": True,
        })
        return True, "Valhalla pedestrian routing verified successfully.", details
    except ValhallaHTTPError as exc:
        details["error"] = str(exc)
        if "No suitable edges near location" in str(exc) or exc.status_code == 400:
            return False, "Coordinates are outside the current Valhalla routing graph extent.", details
        return False, f"Valhalla HTTP error: {exc}", details
    except (ValhallaConnectionError, ValhallaMissingConfigError) as exc:
        details["error"] = str(exc)
        return False, f"Could not connect to routing server: {exc}", details
    except Exception as exc:
        details["error"] = str(exc)
        return False, f"Routing verification error: {exc}", details
