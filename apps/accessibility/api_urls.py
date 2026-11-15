"""API v1 URL configuration."""

from django.urls import path

from apps.accessibility import api_views

app_name = "api_v1"

urlpatterns = [
    # Study areas
    path("study-areas/", api_views.study_areas_list, name="study_areas_list"),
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

    # Comparison
    path("compare/", api_views.compare_runs, name="compare_runs"),

    # Profiles
    path("profiles/", api_views.profiles_collection, name="profiles_collection"),
]
