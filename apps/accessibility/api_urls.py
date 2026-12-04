"""API v1 URL configuration."""

from django.urls import path

from apps.accessibility import api_views
from apps.geography.locations import study_area_views

app_name = "api_v1"

urlpatterns = [
    # Study areas
    path("study-areas/", study_area_views.study_areas_collection, name="study_areas_list"),
    path("study-areas/<slug:slug>/", study_area_views.study_area_detail, name="study_area_detail"),
    path("study-areas/<slug:slug>/prepare/", study_area_views.study_area_prepare, name="study_area_prepare"),
    path("study-areas/<slug:slug>/preparation/", study_area_views.study_area_preparation_status, name="study_area_preparation_status"),
    path("study-areas/<slug:slug>/preparation/retry/", study_area_views.study_area_preparation_retry, name="study_area_preparation_retry"),
    path("study-areas/<slug:slug>/preparation/cancel/", study_area_views.study_area_preparation_cancel, name="study_area_preparation_cancel"),
    path("study-areas/<slug:slug>/summary/", api_views.study_area_summary, name="study_area_summary"),
    path("study-areas/<slug:slug>/features/", api_views.study_area_features_geojson, name="study_area_features"),
    path("study-areas/<slug:slug>/features/<int:feature_id>/", api_views.feature_detail_view, name="feature_detail"),
    path("study-areas/<slug:slug>/transit-entrances/", api_views.transit_entrances_geojson, name="transit_entrances"),
    path("study-areas/<slug:slug>/grid/", api_views.study_area_grid_geojson, name="study_area_grid"),
    path("study-areas/<slug:slug>/grid/<int:cell_id>/", api_views.grid_cell_detail_view, name="grid_cell_detail"),
    path("study-areas/<slug:slug>/isochrone/", api_views.pedestrian_isochrone_view, name="study_area_isochrone"),

    # Analysis runs
    path("analysis-runs/", api_views.analysis_runs_collection, name="analysis_runs_collection"),
    path("analysis-runs/<int:run_id>/", api_views.analysis_run_detail, name="analysis_run_detail"),
    path("analysis-runs/<int:run_id>/cells/", api_views.analysis_run_cells_geojson, name="analysis_run_cells"),
    path("analysis-runs/<int:run_id>/export.csv", api_views.analysis_run_export_csv, name="analysis_run_export_csv"),
    path("analysis-runs/<int:run_id>/export.geojson", api_views.analysis_run_export_geojson, name="analysis_run_export_geojson"),

    # Gap Analysis (Phase 2C)
    path("analysis-runs/<int:run_id>/gaps/", api_views.analysis_run_gaps, name="analysis_run_gaps"),
    path("analysis-runs/<int:run_id>/gaps/cells/", api_views.analysis_run_gaps_cells, name="analysis_run_gaps_cells"),
    path("analysis-runs/<int:run_id>/gaps/export/", api_views.analysis_run_gaps_export, name="analysis_run_gaps_export"),

    # Facility Placement Scenarios (Phase 2D)
    path("analysis-runs/<int:run_id>/placement-scenarios/", api_views.placement_scenarios_create, name="placement_scenarios_create"),
    path("placement-scenarios/<int:scenario_id>/", api_views.placement_scenario_detail, name="placement_scenario_detail"),
    path("placement-scenarios/<int:scenario_id>/cells/", api_views.placement_scenario_cells, name="placement_scenario_cells"),
    path("placement-scenarios/<int:scenario_id>/export/", api_views.placement_scenario_export, name="placement_scenario_export"),

    # Comparison
    path("compare/", api_views.compare_runs, name="compare_runs"),

    # Profiles
    path("profiles/", api_views.profiles_collection, name="profiles_collection"),
]
