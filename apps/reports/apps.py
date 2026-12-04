from django.apps import AppConfig


class ReportsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.reports"
    verbose_name = "Reports"

    def ready(self) -> None:  # noqa: D102
        # Ensure Celery tasks are registered when Django starts.
        import apps.reports.tasks  # noqa: F401
