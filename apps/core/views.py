import logging

from django.db import DatabaseError, connection
from django.http import JsonResponse
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)


@require_GET
def liveness(request):
    """Process-level health check. It deliberately does not depend on the database."""
    return JsonResponse({"service": "geopulse", "status": "alive"})


@require_GET
def readiness(request):
    """Readiness check that verifies the configured database and PostGIS extension."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT PostGIS_Full_Version()")
            row = cursor.fetchone()
        if not row or not row[0]:
            raise DatabaseError("PostGIS version query returned no result")
    except DatabaseError:
        logger.exception("GeoPulse readiness check failed")
        return JsonResponse(
            {"service": "geopulse", "status": "not_ready", "database": "unavailable"},
            status=503,
        )

    return JsonResponse(
        {"service": "geopulse", "status": "ready", "postgis": row[0]}
    )
