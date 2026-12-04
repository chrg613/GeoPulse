"""URL routes for Phase 2F location discovery and boundary endpoints."""

from django.urls import path

from apps.geography.locations import views

urlpatterns = [
    path("locations/autocomplete/", views.location_autocomplete_view, name="location_autocomplete"),
    path("locations/boundary/", views.location_boundary_view, name="location_boundary"),
    path("locations/validate-geometry/", views.location_validate_geometry_view, name="location_validate_geometry"),
]
