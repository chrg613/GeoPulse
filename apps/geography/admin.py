"""Django Admin registration for apps.geography models."""

from __future__ import annotations

from django.contrib import admin

from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea


@admin.register(StudyArea)
class StudyAreaAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "city", "created_at")
    search_fields = ("name", "slug")
    readonly_fields = ("created_at", "updated_at")


@admin.register(ImportBatch)
class ImportBatchAdmin(admin.ModelAdmin):
    list_display = ("id", "source_kind", "status", "feature_count", "retrieved_at", "osm_timestamp")
    list_filter = ("source_kind", "status")
    search_fields = ("id", "query_hash", "raw_payload_sha256")
    readonly_fields = (
        "id",
        "retrieved_at",
        "raw_payload_sha256",
        "raw_payload_path",
        "query_hash",
        "metadata",
    )


@admin.register(OSMFeature)
class OSMFeatureAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "category", "feature_class", "osm_type", "osm_id", "source_batch")
    list_filter = ("category", "osm_type")
    search_fields = ("name", "osm_id", "feature_class")
    readonly_fields = ("first_seen_at", "last_seen_at", "source_batch")


@admin.register(OSMRelationMember)
class OSMRelationMemberAdmin(admin.ModelAdmin):
    list_display = ("id", "relation", "member_type", "member_ref", "role", "sequence")
    list_filter = ("member_type", "role")
    search_fields = ("member_ref", "role")
