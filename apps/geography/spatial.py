"""PostGIS Spatial Query Engine for GeoPulse (V1).

Provides reusable spatial analysis functions over OSMFeature data using
PostGIS geography-based distance operations. All distances are computed
in metres using geodetic (great-circle/ellipsoidal) calculations, not
planar degree arithmetic.

Design notes
────────────
• Input coordinates are WGS 84 (EPSG:4326) longitude / latitude.
• Distances are calculated in metres using PostGIS geodetic distance on
  the WGS 84 spheroid via Django's ``Distance('geometry', origin, spheroid=True)``.
• Radius filtering uses a two-tier spatial index strategy:
    1. A bounding box envelope in degrees filters candidate geometries via
       the PostGIS GiST index (``geometry__bboverlaps``).
    2. Exact geodetic distance in metres filters candidates via
       ``geometry__distance_lte=(origin, D(m=radius_m))``, which PostGIS
       evaluates as ``ST_Distance(geography(geometry), geography(origin)) <= radius_m``.
• Results are deterministically ordered: distance ASC, then osm_type ASC,
  then osm_id ASC to break ties.
• NULL geometries are explicitly excluded from all queries.
• Access filtering is optional and preserves unspecified access by default
  so facilities without explicit tags are not silently omitted.
• This module is strictly read-only; it never modifies the database.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable

from django.contrib.gis.db.models.functions import Distance
from django.contrib.gis.geos import Point, Polygon
from django.contrib.gis.measure import D
from django.db.models import Count, Q, QuerySet

from apps.geography.models import OSMFeature


# ---------------------------------------------------------------------------
# Validation helpers & Exceptions
# ---------------------------------------------------------------------------

class SpatialQueryError(Exception):
    """Raised when spatial query inputs are invalid."""


VALID_ACCESS_LEVELS = {
    "public",
    "permissive",
    "private",
    "customers",
    "restricted",
    "unspecified",
}


def _validated_origin(lon: float, lat: float) -> Point:
    """Build a WGS 84 Point from validated longitude / latitude.

    Raises ``SpatialQueryError`` for non-finite, out-of-range, or
    non-numeric values.
    """
    try:
        lon = float(lon)
        lat = float(lat)
    except (TypeError, ValueError) as exc:
        raise SpatialQueryError(
            f"Coordinates must be numeric (got lon={lon!r}, lat={lat!r})."
        ) from exc

    if math.isnan(lon) or math.isinf(lon):
        raise SpatialQueryError(f"Longitude is not finite (got {lon}).")
    if math.isnan(lat) or math.isinf(lat):
        raise SpatialQueryError(f"Latitude is not finite (got {lat}).")

    if not (-180.0 <= lon <= 180.0):
        raise SpatialQueryError(
            f"Longitude must be in [-180, 180] (got {lon})."
        )
    if not (-90.0 <= lat <= 90.0):
        raise SpatialQueryError(
            f"Latitude must be in [-90, 90] (got {lat})."
        )

    return Point(lon, lat, srid=4326)


def _validated_radius(radius_m: float) -> float:
    """Return a validated positive radius in metres."""
    try:
        radius_m = float(radius_m)
    except (TypeError, ValueError) as exc:
        raise SpatialQueryError(
            f"Radius must be a positive number (got {radius_m!r})."
        ) from exc
    if math.isnan(radius_m) or math.isinf(radius_m):
        raise SpatialQueryError(f"Radius is not finite (got {radius_m}).")
    if radius_m <= 0:
        raise SpatialQueryError(
            f"Radius must be positive (got {radius_m})."
        )
    return radius_m


def _validated_limit(limit: int) -> int:
    """Return a validated positive integer limit."""
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise SpatialQueryError(
            f"Limit must be a positive integer (got {limit!r})."
        ) from exc
    if limit <= 0:
        raise SpatialQueryError(
            f"Limit must be positive (got {limit})."
        )
    return limit


def _validated_category(category: str | None) -> str | None:
    """Return validated category or ``None``."""
    if category is None:
        return None
    valid = {c.value for c in OSMFeature.Category}
    if category not in valid:
        raise SpatialQueryError(
            f"Unknown category '{category}'. "
            f"Valid categories: {', '.join(sorted(valid))}."
        )
    return category


def _validated_access(
    access: str | Iterable[str] | None,
) -> set[str] | None:
    """Return validated set of access levels or ``None``."""
    if access is None:
        return None
    if isinstance(access, str):
        levels = {access.strip().lower()}
    else:
        levels = {str(a).strip().lower() for a in access}

    unknown = levels - VALID_ACCESS_LEVELS
    if unknown:
        raise SpatialQueryError(
            f"Unknown access level(s): {', '.join(sorted(unknown))}. "
            f"Valid levels: {', '.join(sorted(VALID_ACCESS_LEVELS))}."
        )
    return levels


# ---------------------------------------------------------------------------
# Envelope generator for spatial index pre-filtering
# ---------------------------------------------------------------------------

def _bounding_envelope(origin: Point, radius_m: float) -> Polygon:
    """Compute a WGS 84 bounding box polygon that safely covers the radius.

    Adds a 5% margin to prevent edge-clipping. Used with
    ``geometry__bboverlaps`` to engage PostGIS GiST spatial indexing.
    """
    lat = origin.y
    lon = origin.x

    # 1 degree of latitude is approximately 111,132 metres
    lat_deg_delta = (radius_m / 111000.0) * 1.05

    # Longitude delta depends on latitude; use maximum latitude in range
    max_abs_lat = min(89.0, abs(lat) + lat_deg_delta)
    cos_lat = max(math.cos(math.radians(max_abs_lat)), 0.01)
    lon_deg_delta = (radius_m / (111000.0 * cos_lat)) * 1.05

    min_lat = max(-90.0, lat - lat_deg_delta)
    max_lat = min(90.0, lat + lat_deg_delta)
    min_lon = max(-180.0, lon - lon_deg_delta)
    max_lon = min(180.0, lon + lon_deg_delta)

    return Polygon.from_bbox((min_lon, min_lat, max_lon, max_lat))


# ---------------------------------------------------------------------------
# Access filtering
# ---------------------------------------------------------------------------

def _apply_access_filter(
    qs: QuerySet[OSMFeature],
    access_levels: set[str] | None,
    include_unspecified: bool = True,
) -> QuerySet[OSMFeature]:
    """Filter queryset by interpreted access level."""
    if access_levels is None:
        return qs

    access_q = Q()
    if "public" in access_levels:
        access_q |= Q(tags__access__iexact="yes") | Q(tags__access__iexact="public")
    if "permissive" in access_levels:
        access_q |= Q(tags__access__iexact="permissive")
    if "private" in access_levels:
        access_q |= Q(tags__access__iexact="private") | Q(tags__access__iexact="no")
    if "customers" in access_levels:
        access_q |= Q(tags__access__iexact="customers")
    if "restricted" in access_levels:
        access_q |= Q(
            tags__access__in=[
                "destination",
                "delivery",
                "permit",
                "emergency",
                "forestry",
                "agricultural",
            ]
        )

    if include_unspecified or ("unspecified" in access_levels):
        unspecified_q = (
            ~Q(tags__has_key="access")
            | Q(tags__access__isnull=True)
            | Q(tags__access="")
        )
        access_q |= unspecified_q

    return qs.filter(access_q)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NearbyFeatureResult:
    """A single feature with its computed geodetic distance from origin."""

    osm_type: str
    osm_id: int
    name: str
    category: str
    feature_class: str
    geometry_type: str
    distance_m: float
    access: str
    tags: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-ready dictionary."""
        return {
            "osm_type": self.osm_type,
            "osm_id": self.osm_id,
            "name": self.name,
            "category": self.category,
            "feature_class": self.feature_class,
            "geometry_type": self.geometry_type,
            "distance_m": round(self.distance_m, 2),
            "access": self.access,
            "tags": self.tags,
        }


# ---------------------------------------------------------------------------
# Internal Query Builder
# ---------------------------------------------------------------------------

def _base_queryset(
    origin: Point,
    *,
    category: str | None = None,
    radius_m: float | None = None,
    access_levels: set[str] | None = None,
    include_unspecified_access: bool = True,
) -> QuerySet[OSMFeature]:
    """Build the annotated, filtered, and deterministically ordered queryset.

    • Excludes NULL geometries.
    • Annotates with geodetic distance in metres on WGS 84 spheroid.
    • Pre-filters with bounding box envelope for spatial indexing.
    • Filters by exact distance with ``geometry__distance_lte``.
    • Filters by category and access where applicable.
    • Orders deterministically: distance ASC, osm_type ASC, osm_id ASC.
    """
    qs = OSMFeature.objects.filter(geometry__isnull=False)

    if category is not None:
        qs = qs.filter(category=category)

    if radius_m is not None:
        envelope = _bounding_envelope(origin, radius_m)
        qs = qs.filter(
            geometry__bboverlaps=envelope,
            geometry__distance_lte=(origin, D(m=radius_m)),
        )

    qs = _apply_access_filter(
        qs, access_levels, include_unspecified=include_unspecified_access
    )

    qs = qs.annotate(
        distance=Distance("geometry", origin, spheroid=True),
    ).order_by("distance", "osm_type", "osm_id")

    return qs


def _to_results(qs: QuerySet[OSMFeature]) -> list[NearbyFeatureResult]:
    """Convert an annotated queryset to a list of NearbyFeatureResult."""
    results: list[NearbyFeatureResult] = []
    for feat in qs:
        geom_type = feat.geometry.geom_type if feat.geometry else "UNKNOWN"
        dist_m = feat.distance.m if hasattr(feat, "distance") and feat.distance else 0.0
        results.append(
            NearbyFeatureResult(
                osm_type=feat.osm_type,
                osm_id=feat.osm_id,
                name=feat.name or "",
                category=feat.category,
                feature_class=feat.feature_class,
                geometry_type=geom_type,
                distance_m=dist_m,
                access=feat.access_level,
                tags=feat.tags or {},
            )
        )
    return results


# ---------------------------------------------------------------------------
# Public Spatial Query API
# ---------------------------------------------------------------------------

def find_nearest_features(
    *,
    lon: float,
    lat: float,
    category: str | None = None,
    limit: int = 10,
    access: str | Iterable[str] | None = None,
    include_unspecified_access: bool = True,
) -> list[NearbyFeatureResult]:
    """Find the nearest OSM facilities to a given coordinate.

    Args:
        lon: Longitude in WGS 84 (EPSG:4326).
        lat: Latitude in WGS 84 (EPSG:4326).
        category: Optional category filter (e.g. 'parks', 'healthcare').
        limit: Maximum number of features to return (default 10).
        access: Optional access level(s) to filter by.
        include_unspecified_access: Whether to include features without an
            explicit access tag (default True).

    Returns:
        List of ``NearbyFeatureResult`` ordered by geodetic distance in metres.
        Ties are broken deterministically by (osm_type, osm_id).

    Raises:
        SpatialQueryError: If inputs are invalid or out of range.
    """
    origin = _validated_origin(lon, lat)
    category = _validated_category(category)
    limit = _validated_limit(limit)
    access_levels = _validated_access(access)

    qs = _base_queryset(
        origin,
        category=category,
        access_levels=access_levels,
        include_unspecified_access=include_unspecified_access,
    )[:limit]
    return _to_results(qs)


def find_features_within_radius(
    *,
    lon: float,
    lat: float,
    radius_m: float,
    category: str | None = None,
    limit: int = 100,
    access: str | Iterable[str] | None = None,
    include_unspecified_access: bool = True,
) -> list[NearbyFeatureResult]:
    """Find facilities within a specified radius (in metres) of a coordinate.

    Uses a two-tier spatial index strategy (bounding box envelope + PostGIS
    geodetic distance) to provide fast, index-friendly metre filtering.

    Args:
        lon: Longitude in WGS 84 (EPSG:4326).
        lat: Latitude in WGS 84 (EPSG:4326).
        radius_m: Search radius in metres (must be positive).
        category: Optional category filter.
        limit: Maximum number of features (default 100).
        access: Optional access level(s) to filter by.
        include_unspecified_access: Whether to include unspecified access.

    Returns:
        List of ``NearbyFeatureResult`` within radius, ordered by distance.

    Raises:
        SpatialQueryError: If inputs are invalid or out of range.
    """
    origin = _validated_origin(lon, lat)
    radius_m = _validated_radius(radius_m)
    category = _validated_category(category)
    limit = _validated_limit(limit)
    access_levels = _validated_access(access)

    qs = _base_queryset(
        origin,
        category=category,
        radius_m=radius_m,
        access_levels=access_levels,
        include_unspecified_access=include_unspecified_access,
    )[:limit]
    return _to_results(qs)


def count_features_within_radius(
    *,
    lon: float,
    lat: float,
    radius_m: float,
    category: str | None = None,
    access: str | Iterable[str] | None = None,
    include_unspecified_access: bool = True,
) -> dict[str, int]:
    """Count facilities within a radius (in metres), grouped by category.

    Args:
        lon: Longitude in WGS 84 (EPSG:4326).
        lat: Latitude in WGS 84 (EPSG:4326).
        radius_m: Search radius in metres (must be positive).
        category: Optional category filter.
        access: Optional access level(s) filter.
        include_unspecified_access: Whether to include unspecified access.

    Returns:
        Dictionary mapping all Category values to feature counts.
        Categories with 0 matching features are always present.

    Raises:
        SpatialQueryError: If inputs are invalid or out of range.
    """
    origin = _validated_origin(lon, lat)
    radius_m = _validated_radius(radius_m)
    category = _validated_category(category)
    access_levels = _validated_access(access)

    envelope = _bounding_envelope(origin, radius_m)
    qs = OSMFeature.objects.filter(
        geometry__isnull=False,
        geometry__bboverlaps=envelope,
        geometry__distance_lte=(origin, D(m=radius_m)),
    )

    if category is not None:
        qs = qs.filter(category=category)

    qs = _apply_access_filter(
        qs, access_levels, include_unspecified=include_unspecified_access
    )

    rows = qs.values("category").annotate(count=Count("id"))
    counts = {c.value: 0 for c in OSMFeature.Category}
    for row in rows:
        counts[row["category"]] = row["count"]

    if category is not None:
        return {category: counts.get(category, 0)}
    return counts


def find_nearest_by_category(
    *,
    lon: float,
    lat: float,
    radius_m: float | None = None,
    limit_per_category: int = 1,
    access: str | Iterable[str] | None = None,
    include_unspecified_access: bool = True,
) -> dict[str, list[NearbyFeatureResult]]:
    """Find the nearest facility or facilities in each category.

    Answers: "Which categories have the nearest facilities?" and "What is the
    nearest facility in every category?"

    Args:
        lon: Longitude in WGS 84 (EPSG:4326).
        lat: Latitude in WGS 84 (EPSG:4326).
        radius_m: Optional maximum radius in metres.
        limit_per_category: Number of features per category (default 1).
        access: Optional access level(s) filter.
        include_unspecified_access: Whether to include unspecified access.

    Returns:
        Dictionary mapping each Category value to a list of nearest results.
        Categories without facilities map to an empty list.

    Raises:
        SpatialQueryError: If inputs are invalid or out of range.
    """
    origin = _validated_origin(lon, lat)
    if radius_m is not None:
        radius_m = _validated_radius(radius_m)
    limit_per_category = _validated_limit(limit_per_category)
    access_levels = _validated_access(access)

    result: dict[str, list[NearbyFeatureResult]] = {}
    for cat in OSMFeature.Category:
        qs = _base_queryset(
            origin,
            category=cat.value,
            radius_m=radius_m,
            access_levels=access_levels,
            include_unspecified_access=include_unspecified_access,
        )[:limit_per_category]
        result[cat.value] = _to_results(qs)

    return result
