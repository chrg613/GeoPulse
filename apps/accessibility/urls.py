"""URL routing for GeoPulse Analyst Platform."""

from django.urls import path

from apps.accessibility import views

urlpatterns = [
    path("", views.overview_view, name="overview"),
    path("study-areas/add/", views.add_study_area_view, name="add_study_area"),
    path("explore/", views.explore_view, name="explore"),
    path("analysis/new/", views.analyze_new_view, name="analyze_new"),
    path("analysis/<int:run_id>/", views.analysis_results_view, name="analysis_results"),
    path("analysis/<int:run_id>/gaps/", views.gap_analysis_view, name="gap_analysis"),
    path("analysis/<int:run_id>/plan-facilities/", views.facility_planning_view, name="facility_planning"),
    path("scenarios/<int:scenario_id>/", views.facility_scenario_detail_view, name="facility_scenario_detail"),
    path("compare/", views.compare_view, name="compare"),
    path("data/", views.data_quality_view, name="data_quality"),
    path("profiles/", views.profiles_view, name="profiles"),
    path("profiles/<int:profile_id>/edit/", views.profile_edit_view, name="profile_edit"),
    path("profiles/<int:profile_id>/delete/", views.profile_delete_view, name="profile_delete"),
]
