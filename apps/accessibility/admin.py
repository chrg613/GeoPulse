"""Django Admin registration for apps.accessibility models."""

from __future__ import annotations

from typing import Any

from django.contrib import admin

from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    FacilityPlacementCandidate,
    FacilityPlacementScenario,
    FacilityPlacementSelection,
    GridCell,
    PopulationDataset,
)


@admin.register(PopulationDataset)
class PopulationDatasetAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "name",
        "product",
        "reference_epoch",
        "epoch_kind",
        "cells_count",
        "created_at",
    )
    list_filter = ("product", "epoch_kind", "reference_epoch")
    search_fields = ("name", "product", "raw_file_sha256")
    readonly_fields = ("created_at", "raw_file_sha256")

    def cells_count(self, obj: PopulationDataset) -> int:
        return obj.cells.count()
    cells_count.short_description = "Cells"


@admin.register(GridCell)
class GridCellAdmin(admin.ModelAdmin):
    list_display = ("id", "grid_key", "study_area", "population_source", "population_count")
    list_filter = ("study_area", "population_source")
    search_fields = ("grid_key",)
    readonly_fields = ("grid_key", "study_area", "population_source", "population_count")


@admin.register(AnalysisProfile)
class AnalysisProfileAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "name",
        "owner",
        "method_version",
        "is_default",
        "created_at",
    )
    list_filter = ("is_default", "method_version", "owner")
    search_fields = ("name", "description", "owner__username")
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("owner",)


@admin.register(AnalysisRun)
class AnalysisRunAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "study_area",
        "owner",
        "profile",
        "status",
        "duration_seconds",
        "started_at",
        "completed_at",
    )
    list_filter = ("status", "study_area", "owner")
    search_fields = ("id", "config_fingerprint", "owner__username")
    raw_id_fields = ("owner",)
    readonly_fields = (
        "id",
        "config_fingerprint",
        "requested_config",
        "source_manifest",
        "summary_metrics",
        "duration_seconds",
        "started_at",
        "completed_at",
        "error_message",
    )


@admin.register(CellAccessibilityResult)
class CellAccessibilityResultAdmin(admin.ModelAdmin):
    list_display = ("id", "run", "grid_cell", "score_15")
    list_filter = ("run",)
    search_fields = ("grid_cell__grid_key",)
    readonly_fields = (
        "id",
        "run",
        "grid_cell",
        "scores",
        "category_results",
    )

    def score_15(self, obj: CellAccessibilityResult) -> Any:
        return (obj.scores or {}).get("score_15")
    score_15.short_description = "Score (15m)"


# ---------------------------------------------------------------------------
# Phase 2D: Facility Placement admin
# ---------------------------------------------------------------------------


class FacilityPlacementCandidateInline(admin.TabularInline):
    model = FacilityPlacementCandidate
    extra = 0
    readonly_fields = (
        "candidate_index", "submitted_point", "snapped_point",
        "snap_distance_m", "status", "rejection_reason",
    )
    show_change_link = True


class FacilityPlacementSelectionInline(admin.TabularInline):
    model = FacilityPlacementSelection
    extra = 0
    readonly_fields = (
        "selection_order", "candidate", "marginal_population",
        "cumulative_population",
    )
    show_change_link = False


@admin.register(FacilityPlacementScenario)
class FacilityPlacementScenarioAdmin(admin.ModelAdmin):
    list_display = (
        "id", "baseline_run", "owner", "category", "threshold_minutes",
        "k_facilities", "status", "created_at", "completed_at",
    )
    list_filter = ("status", "category", "threshold_minutes", "owner")
    search_fields = ("id", "baseline_run__id", "input_fingerprint", "owner__username")
    raw_id_fields = ("owner", "baseline_run")
    readonly_fields = (
        "id", "input_fingerprint", "algorithm_version", "summary",
        "created_at", "completed_at", "error_message",
    )
    inlines = [FacilityPlacementCandidateInline, FacilityPlacementSelectionInline]

    fieldsets = [
        ("Scenario Inputs", {
            "fields": (
                "baseline_run", "owner", "category", "threshold_minutes",
                "k_facilities", "algorithm_version", "input_fingerprint",
            ),
        }),
        ("Status", {
            "fields": ("status", "error_message", "created_at", "completed_at"),
        }),
        ("Results", {
            "fields": ("summary",),
            "classes": ("collapse",),
        }),
    ]


@admin.register(FacilityPlacementCandidate)
class FacilityPlacementCandidateAdmin(admin.ModelAdmin):
    list_display = (
        "id", "scenario", "candidate_index", "status", "rejection_reason",
    )
    list_filter = ("status", "scenario__category")
    search_fields = ("scenario__id",)
    readonly_fields = (
        "id", "scenario", "candidate_index", "submitted_point",
        "snapped_point", "snap_distance_m", "routing_diagnostics",
    )


@admin.register(FacilityPlacementSelection)
class FacilityPlacementSelectionAdmin(admin.ModelAdmin):
    list_display = (
        "id", "scenario", "selection_order", "candidate",
        "marginal_population", "cumulative_population",
    )
    list_filter = ("scenario__category",)
    readonly_fields = (
        "id", "scenario", "candidate", "selection_order",
        "marginal_population", "cumulative_population",
        "newly_covered_cell_ids",
    )
