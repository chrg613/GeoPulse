"""URL patterns for authentication, workspace and report centre pages (Phase 2E)."""

from django.urls import path

from apps.reports import views

urlpatterns = [
    # Authentication
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("register/", views.register_view, name="register"),

    # Workspace
    path("workspace/", views.workspace_dashboard, name="workspace_dashboard"),

    # Report centre
    path("reports/", views.report_centre, name="report_centre"),
]
