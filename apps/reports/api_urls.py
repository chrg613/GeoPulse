"""URL patterns for the reports API (Phase 2E)."""

from django.urls import path

from apps.reports import api_views

urlpatterns = [
    # Workspace
    path("workspace/summary/", api_views.workspace_summary, name="workspace_summary"),

    # Report CRUD
    path("reports/", api_views.reports_collection, name="reports_collection"),
    path("reports/<int:report_id>/", api_views.report_detail, name="report_detail"),
    path("reports/<int:report_id>/download/", api_views.report_download, name="report_download"),
    path("reports/<int:report_id>/retry/", api_views.report_retry, name="report_retry"),
    path("reports/<int:report_id>/delete/", api_views.report_delete, name="report_delete"),
]
