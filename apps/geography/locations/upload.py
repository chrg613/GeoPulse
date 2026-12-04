"""Manual polygon drawing and GeoJSON boundary upload parsing for GeoPulse Phase 2F."""

from __future__ import annotations

import json
from typing import Any

from django.contrib.gis.geos import GEOSGeometry, MultiPolygon, Polygon

from apps.geography.locations.validators import BoundaryValidationError, validate_boundary_geometry

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB safety ceiling


def validate_uploaded_geojson(raw_data: str | bytes) -> tuple[MultiPolygon, dict[str, Any]]:
    """Parse raw GeoJSON input (upload or drawn polygon) and validate as a MultiPolygon.

    Supports:
      - GeoJSON FeatureCollection containing Polygon/MultiPolygon features
      - GeoJSON Feature
      - GeoJSON Polygon or MultiPolygon geometry dict

    Returns
    -------
    (MultiPolygon, metadata_dict)

    Raises
    ------
    BoundaryValidationError:
        If parsing or topology validation fails.
    """
    if isinstance(raw_data, bytes):
        if len(raw_data) > MAX_UPLOAD_BYTES:
            raise BoundaryValidationError(
                f"Uploaded file exceeds maximum size limit of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
            )
        try:
            text = raw_data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BoundaryValidationError(f"Invalid file encoding; expected UTF-8: {exc}")
    else:
        text = raw_data

    if len(text.encode("utf-8")) > MAX_UPLOAD_BYTES:
        raise BoundaryValidationError(
            f"GeoJSON payload exceeds maximum size limit of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BoundaryValidationError(f"Malformed GeoJSON JSON structure: {exc}")

    if not isinstance(data, dict):
        raise BoundaryValidationError("Invalid GeoJSON: root element must be a JSON object.")

    # Accept if caller wrapped GeoJSON inside {"geometry": ...}
    if "geometry" in data and isinstance(data["geometry"], dict) and data.get("type") not in ("Feature", "FeatureCollection", "Polygon", "MultiPolygon"):
        data = data["geometry"]

    obj_type = data.get("type")
    extracted_geom: GEOSGeometry | None = None

    if obj_type == "FeatureCollection":
        features = data.get("features", [])
        if not features:
            raise BoundaryValidationError("GeoJSON FeatureCollection contains no features.")
        polys: list[Polygon] = []
        for feat in features:
            f_geom_dict = feat.get("geometry")
            if not f_geom_dict:
                continue
            g = GEOSGeometry(json.dumps(f_geom_dict))
            if isinstance(g, Polygon):
                polys.append(g)
            elif isinstance(g, MultiPolygon):
                polys.extend(list(g))
        if not polys:
            raise BoundaryValidationError(
                "FeatureCollection contains no Polygon or MultiPolygon features."
            )
        if len(polys) == 1:
            extracted_geom = polys[0]
        else:
            extracted_geom = MultiPolygon(polys)

    elif obj_type == "Feature":
        f_geom_dict = data.get("geometry")
        if not f_geom_dict:
            raise BoundaryValidationError("GeoJSON Feature contains no geometry.")
        extracted_geom = GEOSGeometry(json.dumps(f_geom_dict))

    elif obj_type in ("Polygon", "MultiPolygon"):
        extracted_geom = GEOSGeometry(json.dumps(data))

    else:
        raise BoundaryValidationError(
            f"Unsupported GeoJSON object type '{obj_type}'. Expected FeatureCollection, Feature, Polygon, or MultiPolygon."
        )

    mpoly, meta = validate_boundary_geometry(extracted_geom)
    meta["source_type"] = "geojson_upload"
    return mpoly, meta
