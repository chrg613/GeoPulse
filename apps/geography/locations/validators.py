"""Boundary geometry validation and topology verification for GeoPulse Phase 2F."""

from __future__ import annotations

import math
from typing import Any

from django.conf import settings
from django.contrib.gis.geos import GEOSGeometry, MultiPolygon, Polygon


class BoundaryValidationError(Exception):
    """Raised when an analytical boundary fails topological, size, or coordinate validation."""


def calculate_planar_area_km2(geom: GEOSGeometry) -> float:
    """Calculate approximately planar ground area in square kilometers for an EPSG:4326 geometry."""
    centroid = geom.centroid
    lat_rad = math.radians(centroid.y)
    cos_lat = math.cos(lat_rad)

    # Scale EPSG:3857 Mercator area by cos^2(lat) to account for latitude distortion
    try:
        geom_3857 = geom.transform(3857, clone=True)
        area_m2 = geom_3857.area * (cos_lat ** 2)
        return max(0.0, area_m2 / 1_000_000.0)
    except Exception:
        # Fallback to degree approximation (1 deg ~ 111 km at equator)
        deg_area = geom.area
        return max(0.0, deg_area * (111.32 ** 2) * cos_lat)


def validate_boundary_geometry(
    geom_input: Any,
    max_area_km2: float | None = None,
    min_area_km2: float = 0.001,
    max_vertices: int | None = None,
    allow_repair: bool = False,
) -> tuple[MultiPolygon, dict[str, Any]]:
    """Validate and sanitize a geometry into a valid MultiPolygon (SRID 4326).

    Parameters
    ----------
    geom_input:
        GEOSGeometry, WKT string, GeoJSON string, or dict.
    max_area_km2:
        Maximum allowable area in km² (defaults to settings.STUDY_AREA_MAX_AREA_KM2).
    min_area_km2:
        Minimum allowable area in km² (defaults to 0.001 km² = 1,000 m²).
    max_vertices:
        Maximum total vertex count (defaults to settings.STUDY_AREA_MAX_VERTICES).
    allow_repair:
        Whether to attempt automatic topological repair on invalid geometry (default False).

    Returns
    -------
    (MultiPolygon, metadata_dict)

    Raises
    ------
    BoundaryValidationError:
        If validation criteria are violated.
    """
    if max_area_km2 is None:
        max_area_km2 = getattr(settings, "STUDY_AREA_MAX_AREA_KM2", 2500.0)
    if max_vertices is None:
        max_vertices = getattr(settings, "STUDY_AREA_MAX_VERTICES", 50000)

    # Convert to GEOSGeometry if needed
    if not isinstance(geom_input, GEOSGeometry):
        try:
            if isinstance(geom_input, dict):
                import json
                geom_input = json.dumps(geom_input)
            geom = GEOSGeometry(geom_input)
        except Exception as exc:
            raise BoundaryValidationError(f"Invalid geometry format: {exc}")
    else:
        geom = geom_input

    # Ensure SRID 4326
    if geom.srid is None or geom.srid == 0:
        geom.srid = 4326
    elif geom.srid != 4326:
        try:
            geom = geom.transform(4326, clone=True)
        except Exception as exc:
            raise BoundaryValidationError(f"Could not transform geometry to EPSG:4326: {exc}")

    # Geometry type check: Must be Polygon or MultiPolygon
    if isinstance(geom, Polygon):
        mpoly = MultiPolygon(geom, srid=4326)
    elif isinstance(geom, MultiPolygon):
        mpoly = geom
    else:
        raise BoundaryValidationError(
            f"Expected Polygon or MultiPolygon, but received '{geom.geom_type}'. "
            "StudyArea boundaries must be enclosed two-dimensional polygonal areas."
        )

    # Validity check (no self-intersections, bow-ties)
    if not mpoly.valid:
        if not allow_repair:
            raise BoundaryValidationError(
                f"Invalid polygon geometry topology: {mpoly.valid_reason}. "
                "Self-intersecting rings, bowtie polygons, or unclosed rings cannot be accepted as analytical boundaries."
            )
        try:
            repaired = mpoly.buffer(0)
            if isinstance(repaired, Polygon):
                mpoly = MultiPolygon(repaired, srid=4326)
            elif isinstance(repaired, MultiPolygon):
                mpoly = repaired
            else:
                raise BoundaryValidationError(f"Geometry self-intersection cannot be repaired cleanly: {mpoly.valid_reason}")
        except Exception:
            raise BoundaryValidationError(f"Invalid polygon geometry topology: {mpoly.valid_reason}")

    if mpoly.empty:
        raise BoundaryValidationError("Boundary geometry is empty.")

    # Antimeridian check
    extent = mpoly.extent  # (min_lon, min_lat, max_lon, max_lat)
    if (extent[2] - extent[0]) > 180.0:
        raise BoundaryValidationError(
            "Boundary crosses the international antimeridian (+/-180 deg). "
            "Global-scale multi-hemisphere geometries are not supported as a single StudyArea."
        )

    # Vertex count enforcement
    num_coords = mpoly.num_coords
    if num_coords > max_vertices:
        raise BoundaryValidationError(
            f"Boundary contains {num_coords:,} vertices, exceeding the maximum limit of {max_vertices:,}. "
            "Please simplify the polygon before creating a StudyArea."
        )

    # Ground area calculation and bounds enforcement
    area_km2 = calculate_planar_area_km2(mpoly)
    if area_km2 < min_area_km2:
        raise BoundaryValidationError(
            f"Boundary area is too small ({area_km2 * 1_000_000:.0f} m²). "
            f"Minimum allowable analytical area is {min_area_km2 * 1_000_000:.0f} m² (0.001 km²)."
        )
    if area_km2 > max_area_km2:
        raise BoundaryValidationError(
            f"Boundary area ({area_km2:.1f} km²) exceeds the maximum analytical limit of {max_area_km2:.0f} km². "
            "To prevent excessive memory and storage usage, divide larger regions into distinct metropolitan/district StudyAreas."
        )

    metadata: dict[str, Any] = {
        "area_km2": round(area_km2, 3),
        "vertex_count": num_coords,
        "extent": list(extent),
        "polygon_count": len(mpoly),
        "has_holes": any(len(p) > 1 for p in mpoly),
    }

    return mpoly, metadata
