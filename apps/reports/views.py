"""Page views for authentication, workspace and report centre (Phase 2E).

Access policy
-------------
* Public (unauthenticated) pages: overview, explore, existing demo pages
  — these are NOT locked so the demo/course evaluator path still works.
* Private pages (login required): workspace dashboard, report centre, any
  page that creates or lists owned resources.
* Demo AnalysisRuns (owner=null) are readable by all authenticated users.
  Private runs (owner=<user>) are only readable by their owner.
* The Django admin remains accessible to staff users regardless of auth state.
"""

from __future__ import annotations

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render, get_object_or_404
from django.views.decorators.http import require_POST, require_http_methods


# ---------------------------------------------------------------------------
# Authentication views
# ---------------------------------------------------------------------------

@require_http_methods(["GET", "POST"])
def login_view(request: HttpRequest) -> HttpResponse:
    """Login page at /login/."""
    if request.user.is_authenticated:
        return redirect("workspace_dashboard")

    if request.method == "POST":
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            next_url = request.GET.get("next", "workspace_dashboard")
            return redirect(next_url)
    else:
        form = AuthenticationForm(request)

    return render(request, "auth/login.html", {
        "form": form,
        "nav_active": None,
    })


@require_POST
def logout_view(request: HttpRequest) -> HttpResponse:
    """Logout (POST-only, CSRF-protected) at /logout/."""
    logout(request)
    return redirect("overview")


@require_http_methods(["GET", "POST"])
def register_view(request: HttpRequest) -> HttpResponse:
    """Registration page at /register/.

    Public registration is enabled for the pilot/demo context so that
    course evaluators can create their own accounts without admin access.
    """
    if request.user.is_authenticated:
        return redirect("workspace_dashboard")

    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            messages.success(request, f"Welcome, {user.username}! Your account has been created.")
            return redirect("workspace_dashboard")
    else:
        form = UserCreationForm()

    return render(request, "auth/register.html", {
        "form": form,
        "nav_active": None,
    })


# ---------------------------------------------------------------------------
# Workspace dashboard
# ---------------------------------------------------------------------------

@login_required
def workspace_dashboard(request: HttpRequest) -> HttpResponse:
    """Personal workspace at /workspace/."""
    from apps.accessibility.models import AnalysisRun, AnalysisProfile, FacilityPlacementScenario
    from apps.reports.models import Report

    # Owned resources
    owned_runs = AnalysisRun.objects.filter(owner=request.user).select_related("study_area")[:10]
    demo_runs = AnalysisRun.objects.filter(owner__isnull=True).select_related("study_area")[:10]
    owned_profiles = AnalysisProfile.objects.filter(owner=request.user)[:10]
    owned_scenarios = FacilityPlacementScenario.objects.filter(owner=request.user).select_related("baseline_run__study_area")[:10]
    recent_reports = Report.objects.filter(owner=request.user).order_by("-created_at")[:10]

    return render(request, "workspace/dashboard.html", {
        "owned_runs": owned_runs,
        "demo_runs": demo_runs,
        "owned_profiles": owned_profiles,
        "owned_scenarios": owned_scenarios,
        "recent_reports": recent_reports,
        "nav_active": "workspace",
    })


# ---------------------------------------------------------------------------
# Report centre
# ---------------------------------------------------------------------------

@login_required
def report_centre(request: HttpRequest) -> HttpResponse:
    """Report management centre at /reports/."""
    from apps.reports.models import Report

    reports = Report.objects.filter(owner=request.user).order_by("-created_at")

    # Filter by status
    status_filter = request.GET.get("status", "")
    if status_filter in Report.Status.values:
        reports = reports.filter(status=status_filter)

    return render(request, "workspace/report_centre.html", {
        "reports": reports[:50],
        "status_filter": status_filter,
        "status_choices": Report.Status.choices,
        "nav_active": "workspace",
    })
