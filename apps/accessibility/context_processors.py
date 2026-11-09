"""Context processors for the GeoPulse platform."""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest

from apps.geography.models import StudyArea


def study_area_context(request: HttpRequest) -> dict[str, Any]:
    """Injects all study areas and the current active study area into template context."""
    all_study_areas = StudyArea.objects.all().order_by("name")

    # Determine active study area: query parameter -> session -> default/first
    active_slug = request.GET.get("study_area")
    if active_slug:
        request.session["active_study_area_slug"] = active_slug
    else:
        active_slug = request.session.get("active_study_area_slug", "noida-sector-62")

    current_study_area = StudyArea.objects.filter(slug=active_slug).first()
    if not current_study_area and all_study_areas.exists():
        current_study_area = all_study_areas.first()

    return {
        "all_study_areas": all_study_areas,
        "study_area": current_study_area,
    }
