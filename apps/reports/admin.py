from django.contrib import admin

from apps.reports.models import Report


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = [
        "id", "owner", "report_type", "status", "size_bytes",
        "created_at", "completed_at", "retry_count",
    ]
    list_filter = ["status", "report_type"]
    search_fields = ["owner__username", "celery_task_id"]
    readonly_fields = [
        "parameter_fingerprint", "file_path", "file_checksum", "size_bytes",
        "celery_task_id", "created_at", "started_at", "completed_at",
    ]
    raw_id_fields = ["owner", "related_run", "related_scenario"]
