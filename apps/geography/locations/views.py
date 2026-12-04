"""Versioned REST API views for location discovery and boundary acquisition (Phase 2F)."""

from __future__ import annotations

import json
import logging
from typing import Any

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.geography.locations.boundary import OSMBoundaryError, OSMBoundaryNotFoundError, OSMBoundaryService
from apps.geography.locations.geocoder import (
    GeocoderError,
    GeocoderRateLimitError,
    GeocoderTimeoutError,
    get_geocoder_provider,
)
from apps.geography.locations.upload import validate_uploaded_geojson
from apps.geography.locations.validators import BoundaryValidationError, validate_boundary_geometry

logger = logging.getLogger(__name__)


def _get_client_ip(request: HttpRequest) -> str:
    """Extract client IP safely from request headers."""
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "127.0.0.1")


@require_GET
def location_autocomplete_view(request: HttpRequest) -> JsonResponse:
    """GET /api/v1/locations/autocomplete/?q=<query>&limit=6&lang=en&bias_lon=...&bias_lat=..."""
    query = request.GET.get("q", "").strip()
    if not query:
        return JsonResponse({"error": "Query parameter 'q' is required.", "code": "missing_query"}, status=400)

    if len(query) < 2:
        return JsonResponse({"results": [], "count": 0, "query": query})

    try:
        limit = int(request.GET.get("limit", 6))
        limit = max(1, min(limit, 15))
    except (ValueError, TypeError):
        limit = 6

    lang = request.GET.get("lang", "en")[:10]

    bias_lon: float | None = None
    bias_lat: float | None = None
    raw_lon = request.GET.get("bias_lon")
    raw_lat = request.GET.get("bias_lat")
    if raw_lon and raw_lat:
        try:
            bias_lon = float(raw_lon)
            bias_lat = float(raw_lat)
        except (ValueError, TypeError):
            bias_lon = None
            bias_lat = None

    client_ip = _get_client_ip(request)
    provider = get_geocoder_provider()

    try:
        suggestions = provider.search(
            query=query,
            limit=limit,
            lang=lang,
            bias_lon=bias_lon,
            bias_lat=bias_lat,
            client_ip=client_ip,
        )
        data_list = [s.to_dict() for s in suggestions]
        return JsonResponse(
            {
                "results": data_list,
                "suggestions": data_list,
                "count": len(suggestions),
                "query": query,
                "provider": "photon",
                "attribution": "© OpenStreetMap contributors, Geocoding by Photon",
            }
        )
    except GeocoderRateLimitError as exc:
        return JsonResponse({"error": str(exc), "code": "rate_limited"}, status=429)
    except GeocoderTimeoutError as exc:
        return JsonResponse({"error": str(exc), "code": "upstream_timeout"}, status=504)
    except GeocoderError as exc:
        logger.warning("Geocoder error during autocomplete: %s", exc)
        return JsonResponse({"error": str(exc), "code": "geocoder_error"}, status=502)
    except Exception as exc:
        logger.error("Unexpected error in autocomplete: %s", exc)
        return JsonResponse({"error": "Internal search error.", "code": "internal_error"}, status=500)


@require_GET
def location_boundary_view(request: HttpRequest) -> JsonResponse:
    """GET /api/v1/locations/boundary/?osm_type=<type>&osm_id=<id>"""
    osm_type = request.GET.get("osm_type", "").strip().lower()
    raw_id = request.GET.get("osm_id", "").strip()

    if not osm_type or not raw_id:
        return JsonResponse(
            {"error": "Both 'osm_type' and 'osm_id' are required parameters.", "code": "missing_params"},
            status=400,
        )

    try:
        osm_id = int(raw_id)
        if osm_id <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        return JsonResponse(
            {"error": "Parameter 'osm_id' must be a positive integer.", "code": "invalid_osm_id"},
            status=400,
        )

    service = OSMBoundaryService()
    try:
        mpoly, metadata = service.get_boundary_by_osm_id(osm_type, osm_id)
        geojson_dict = json.loads(mpoly.geojson)
        return JsonResponse(
            {
                "type": "Feature",
                "geometry": geojson_dict,
                "properties": metadata,
            }
        )
    except OSMBoundaryNotFoundError as exc:
        return JsonResponse({"error": str(exc), "code": "not_found"}, status=404)
    except BoundaryValidationError as exc:
        return JsonResponse({"error": str(exc), "code": "invalid_geometry"}, status=422)
    except OSMBoundaryError as exc:
        return JsonResponse({"error": str(exc), "code": "boundary_error"}, status=502)
    except Exception as exc:
        logger.error("Unexpected boundary acquisition error: %s", exc)
        return JsonResponse({"error": "Failed to acquire boundary.", "code": "internal_error"}, status=500)


@csrf_exempt
@require_POST
def location_validate_geometry_view(request: HttpRequest) -> JsonResponse:
    """POST /api/v1/locations/validate-geometry/

    Accepts raw GeoJSON string, Feature, or FeatureCollection in request body or file upload.
    Returns validated MultiPolygon GeoJSON and topology metadata.
    """
    if request.FILES.get("file"):
        upload_file = request.FILES["file"]
        raw_bytes = upload_file.read()
    else:
        raw_bytes = request.body

    if not raw_bytes:
        return JsonResponse({"error": "No GeoJSON payload provided.", "code": "empty_payload"}, status=400)

    try:
        mpoly, metadata = validate_uploaded_geojson(raw_bytes)
        return JsonResponse(
            {
                "type": "Feature",
                "geometry": json.loads(mpoly.geojson),
                "properties": metadata,
                "metadata": metadata,
            }
        )
    except BoundaryValidationError as exc:
        return JsonResponse({"error": str(exc), "code": "validation_failed"}, status=400)
    except Exception as exc:
        logger.error("Failed to parse/validate geometry: %s", exc)
        return JsonResponse({"error": "Invalid geometry format.", "code": "invalid_geometry"}, status=400)
