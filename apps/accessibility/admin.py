"""Django Admin registration for apps.accessibility models."""

from __future__ import annotations

from typing import Any

from django.contrib import admin

from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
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
        "method_version",
        "is_default",
        "created_at",
    )
    list_filter = ("is_default", "method_version")
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AnalysisRun)
class AnalysisRunAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "study_area",
        "profile",
        "status",
        "duration_seconds",
        "started_at",
        "completed_at",
    )
    list_filter = ("status", "study_area")
    search_fields = ("id", "config_fingerprint")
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
