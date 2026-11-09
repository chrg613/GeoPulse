"""Query builder for OpenStreetMap Overpass QL API."""

import hashlib
from typing import Sequence

from apps.geography.ingestion.constants import DEFAULT_TIMEOUT_SECONDS, TAG_QUERY_SPECS


def get_overpass_bbox_from_geos_extent(
    extent: Sequence[float],
) -> tuple[float, float, float, float]:
    """Convert GeoDjango GEOS extent (min_lon, min_lat, max_lon, max_lat) to Overpass bbox.

    Overpass QL requires bounding boxes in (south, west, north, east) format,
    which corresponds to (min_lat, min_lon, max_lat, max_lon).
    GEOS `.extent` in EPSG:4326 returns (xmin, ymin, xmax, ymax) = (min_lon, min_lat, max_lon, max_lat).

    Returns:
        tuple[float, float, float, float]: (south, west, north, east)
    """
    if len(extent) != 4:
        raise ValueError(
            f"Expected extent tuple of length 4, got {len(extent)} items: {extent}"
        )
    min_lon, min_lat, max_lon, max_lat = extent

    if not (-90.0 <= min_lat <= 90.0 and -90.0 <= max_lat <= 90.0):
        raise ValueError(f"Latitude out of bounds [-90, 90]: ({min_lat}, {max_lat})")
    if not (-180.0 <= min_lon <= 180.0 and -180.0 <= max_lon <= 180.0):
        raise ValueError(
            f"Longitude out of bounds [-180, 180]: ({min_lon}, {max_lon})"
        )
    if min_lat > max_lat:
        raise ValueError(
            f"Invalid latitude bounds: min_lat ({min_lat}) > max_lat ({max_lat})"
        )
    if min_lon > max_lon:
        raise ValueError(
            f"Invalid longitude bounds: min_lon ({min_lon}) > max_lon ({max_lon})"
        )

    return (min_lat, min_lon, max_lat, max_lon)


def build_overpass_query(
    bbox: tuple[float, float, float, float],
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """Build a deterministic Overpass QL query string for a bounding box.

    Args:
        bbox: (south, west, north, east) = (min_lat, min_lon, max_lat, max_lon)
        timeout_seconds: Server-side execution timeout in seconds.

    Returns:
        str: Deterministic Overpass QL query.
    """
    south, west, north, east = bbox
    bbox_str = f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}"

    lines = [
        f"[out:json][timeout:{int(timeout_seconds)}];",
        "(",
    ]

    for selector, key, pattern in TAG_QUERY_SPECS:
        if pattern == ".*":
            # Match any value for key
            lines.append(f'  {selector}["{key}"]({bbox_str});')
        elif any(c in pattern for c in "^$|[]()"):
            # Regex match
            lines.append(f'  {selector}["{key}"~"{pattern}"]({bbox_str});')
        else:
            # Exact match
            lines.append(f'  {selector}["{key}"="{pattern}"]({bbox_str});')

    lines.append(");")
    lines.append("out geom;")
    return "\n".join(lines)


def compute_query_hash(query_str: str) -> str:
    """Compute deterministic SHA-256 fingerprint of the Overpass query string."""
    return hashlib.sha256(query_str.strip().encode("utf-8")).hexdigest()
