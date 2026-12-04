from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("health/", include("apps.core.urls")),
    path("api/v1/", include("apps.accessibility.api_urls")),
    path("api/v1/", include("apps.reports.api_urls")),
    path("api/v1/", include("apps.geography.locations.urls")),
    path("", include("apps.reports.urls")),
    path("", include("apps.accessibility.urls")),
]
