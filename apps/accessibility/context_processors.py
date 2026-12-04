"""Context processors for the GeoPulse platform."""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest

from apps.geography.models import StudyArea


def study_area_context(request: HttpRequest) -> dict[str, Any]:
    """Injects accessible study areas and the current active study area into template context."""
    from django.conf import settings
    from django.db.models import Q

    if request.user.is_authenticated and not (request.user.is_staff or request.user.is_superuser):
        all_study_areas = StudyArea.objects.filter(
            Q(owner__isnull=True) | Q(owner=request.user)
        ).order_by("name")
    elif not request.user.is_authenticated:
        all_study_areas = StudyArea.objects.filter(owner__isnull=True).order_by("name")
    else:
        all_study_areas = StudyArea.objects.all().order_by("name")

    # Determine active study area: query parameter -> session -> default
    active_slug = request.GET.get("study_area")
    if active_slug:
        current_study_area = all_study_areas.filter(slug=active_slug).first()
        if current_study_area:
            request.session["active_study_area_slug"] = active_slug
        else:
            # Explicitly requested slug not found or inaccessible:
            # Do NOT silently fall back to Noida.
            current_study_area = None
    else:
        session_slug = request.session.get("active_study_area_slug")
        if session_slug:
            current_study_area = all_study_areas.filter(slug=session_slug).first()
        else:
            current_study_area = all_study_areas.filter(slug="noida-sector-62").first()
            if not current_study_area and all_study_areas.exists():
                current_study_area = all_study_areas.first()
            if current_study_area:
                request.session["active_study_area_slug"] = current_study_area.slug

    carto_api_key = getattr(settings, "CARTO_API_KEY", "")
    key_param = f"?key={carto_api_key}" if carto_api_key else ""
    carto_voyager_url = f"https://{{s}}.basemaps.cartocdn.com/rastertiles/voyager/{{z}}/{{x}}/{{y}}{{r}}.png{key_param}"
    carto_dark_url = f"https://{{s}}.basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}{{r}}.png{key_param}"
    carto_positron_url = f"https://{{s}}.basemaps.cartocdn.com/light_all/{{z}}/{{x}}/{{y}}{{r}}.png{key_param}"

    return {
        "all_study_areas": all_study_areas,
        "study_area": current_study_area,
        "carto_api_key": carto_api_key,
        "carto_voyager_url": carto_voyager_url,
        "carto_dark_url": carto_dark_url,
        "carto_positron_url": carto_positron_url,
    }
