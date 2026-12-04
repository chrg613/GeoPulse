"""Exact OSM object boundary retrieval and polygon reconstruction for GeoPulse Phase 2F."""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from django.conf import settings
from django.contrib.gis.geos import GEOSGeometry, MultiPolygon, Polygon
from django.core.cache import cache
from shapely.geometry import LineString, MultiPolygon as ShapelyMultiPolygon, Polygon as ShapelyPolygon
from shapely.ops import linemerge, polygonize

from apps.geography.locations.validators import BoundaryValidationError, validate_boundary_geometry

logger = logging.getLogger(__name__)


class OSMBoundaryError(Exception):
    """Base error for OSM boundary retrieval and construction."""


class OSMBoundaryNotFoundError(OSMBoundaryError):
    """The requested OSM object was not found or lacks boundary geometry."""


class OSMBoundaryService:
    """Service to acquire exact OSM object geometries and assemble valid polygon boundaries."""

    def __init__(
        self,
        overpass_url: str | None = None,
        timeout: float | None = None,
        cache_ttl: int = 86400,  # 24 hours
    ) -> None:
        self.overpass_url = overpass_url or getattr(
            settings, "OVERPASS_BOUNDARY_URL", "https://overpass-api.de/api/interpreter"
        )
        self.timeout = timeout if timeout is not None else getattr(settings, "OVERPASS_TIMEOUT_SECONDS", 15.0)
        self.cache_ttl = cache_ttl

    def get_boundary_by_osm_id(
        self, osm_type: str, osm_id: int
    ) -> tuple[MultiPolygon, dict[str, Any]]:
        """Retrieve and assemble an exact Polygon/MultiPolygon boundary for an OSM element.

        Parameters
        ----------
        osm_type:
            "relation", "way", "R", or "W".
        osm_id:
            Positive integer OSM ID.

        Returns
        -------
        (MultiPolygon, metadata_dict)
        """
        norm_type = osm_type.lower()
        if norm_type in ("r", "relation"):
            query_type = "relation"
        elif norm_type in ("w", "way"):
            query_type = "way"
        else:
            raise OSMBoundaryError(
                f"Unsupported OSM element type '{osm_type}'. "
                "Area boundaries can only be acquired from OSM relations or closed ways."
            )

        if not isinstance(osm_id, int) or osm_id <= 0:
            raise OSMBoundaryError(f"Invalid OSM ID '{osm_id}'. Must be a positive integer.")

        cache_key = f"osm_boundary_geom:{query_type}:{osm_id}"
        cached = cache.get(cache_key)
        if cached:
            try:
                mpoly = GEOSGeometry(cached["wkt"], srid=4326)
                if isinstance(mpoly, Polygon):
                    mpoly = MultiPolygon(mpoly, srid=4326)
                return mpoly, cached["metadata"]
            except Exception as exc:
                logger.debug("Failed to deserialize cached boundary: %s", exc)

        # Build Overpass query
        query = f"[out:json][timeout:{int(self.timeout)}]; {query_type}({osm_id}); out geom;"
        raw_data = self._execute_overpass_query(query)

        elements = raw_data.get("elements", [])
        if not elements:
            raise OSMBoundaryNotFoundError(
                f"OSM {query_type}/{osm_id} was not found on the OpenStreetMap server. "
                "The object may have been deleted, renumbered, or is private."
            )

        element = elements[0]
        tags = element.get("tags") or {}
        name = tags.get("name") or f"OSM {query_type}/{osm_id}"

        if query_type == "way":
            shapely_geom = self._assemble_way_boundary(element)
        else:
            shapely_geom = self._assemble_relation_boundary(element)

        # Convert Shapely geometry to GEOS
        try:
            geos_geom = GEOSGeometry(shapely_geom.wkt, srid=4326)
        except Exception as exc:
            raise OSMBoundaryError(f"Failed to convert assembled boundary to GEOS: {exc}")

        # Validate topology, area, and vertex count
        mpoly, meta = validate_boundary_geometry(geos_geom)

        metadata = {
            "name": name,
            "osm_type": query_type,
            "osm_id": osm_id,
            "tags": tags,
            "area_km2": meta["area_km2"],
            "vertex_count": meta["vertex_count"],
            "extent": meta["extent"],
            "polygon_count": meta["polygon_count"],
            "has_holes": meta["has_holes"],
            "attribution": "© OpenStreetMap contributors (ODbL)",
            "source_provider": self.overpass_url,
            "retrieved_at": time.time(),
        }

        # Cache valid boundary
        try:
            cache.set(cache_key, {"wkt": mpoly.wkt, "metadata": metadata}, timeout=self.cache_ttl)
        except Exception as exc:
            logger.debug("Failed to cache boundary: %s", exc)

        return mpoly, metadata

    def _execute_overpass_query(self, query: str) -> dict[str, Any]:
        """Execute query against Overpass API with exponential backoff on retryable HTTP errors."""
        post_data = urllib.parse.urlencode({"data": query}).encode("utf-8")
        req = urllib.request.Request(
            self.overpass_url,
            data=post_data,
            headers={
                "User-Agent": "GeoPulse-Spatial-Platform/2.0 (Boundary Ingestion; https://github.com/geopulse)",
                "Accept": "application/json",
            },
        )

        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if resp.status != 200:
                        raise OSMBoundaryError(f"Overpass returned HTTP {resp.status}")
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 503, 504) and attempt < max_attempts:
                    sleep_sec = 2.0 * attempt
                    logger.warning("Overpass HTTP %d; retrying in %.1fs...", exc.code, sleep_sec)
                    time.sleep(sleep_sec)
                    continue
                raise OSMBoundaryError(f"Overpass API error HTTP {exc.code}: {exc.reason}")
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < max_attempts:
                    time.sleep(1.0)
                    continue
                raise OSMBoundaryError(f"Overpass connection error: {exc}")
            except json.JSONDecodeError as exc:
                raise OSMBoundaryError(f"Malformed JSON from Overpass API: {exc}")

        raise OSMBoundaryError("Overpass request failed after retries.")

    @staticmethod
    def _assemble_way_boundary(element: dict[str, Any]) -> ShapelyPolygon:
        """Assemble a closed Polygon from an OSM way's coordinates."""
        geom_points = element.get("geometry") or []
        if len(geom_points) < 3:
            raise OSMBoundaryError("Way has fewer than 3 coordinates; cannot form a polygon.")

        coords = [(pt["lon"], pt["lat"]) for pt in geom_points]
        # Ensure closed ring
        if coords[0] != coords[-1]:
            coords.append(coords[0])

        poly = ShapelyPolygon(coords)
        if not poly.is_valid:
            poly = poly.buffer(0)
        return poly

    @staticmethod
    def _assemble_relation_boundary(element: dict[str, Any]) -> ShapelyPolygon | ShapelyMultiPolygon:
        """Assemble outer/inner rings from OSM relation members into a Polygon or MultiPolygon."""
        members = element.get("members") or []
        if not members:
            raise OSMBoundaryError("Relation has no member ways; cannot reconstruct boundary.")

        outer_lines: list[LineString] = []
        inner_lines: list[LineString] = []

        for m in members:
            role = m.get("role", "")
            pts = m.get("geometry") or []
            if len(pts) < 2:
                continue
            coords = [(pt["lon"], pt["lat"]) for pt in pts]
            line = LineString(coords)
            if role in ("outer", ""):
                outer_lines.append(line)
            elif role == "inner":
                inner_lines.append(line)

        if not outer_lines:
            raise OSMBoundaryError("Relation contains no outer boundary ways.")

        # Stitch connected outer line segments into rings
        outer_merged = linemerge(outer_lines)
        outer_polys = list(polygonize(outer_merged))

        if not outer_polys:
            raise OSMBoundaryError(
                "Could not form closed polygon rings from outer relation members. "
                "The OSM relation may have missing boundary segments or topological gaps."
            )

        if not inner_lines:
            if len(outer_polys) == 1:
                return outer_polys[0]
            return ShapelyMultiPolygon(outer_polys)

        # Merge and polygonize inner holes
        inner_merged = linemerge(inner_lines)
        inner_polys = list(polygonize(inner_merged))

        final_polys: list[ShapelyPolygon] = []
        for op in outer_polys:
            diff_geom = op
            for ip in inner_polys:
                if op.contains(ip) or op.intersects(ip):
                    diff_geom = diff_geom.difference(ip)
            if isinstance(diff_geom, ShapelyPolygon) and not diff_geom.is_empty:
                final_polys.append(diff_geom)
            elif isinstance(diff_geom, ShapelyMultiPolygon):
                final_polys.extend([p for p in diff_geom.geoms if not p.is_empty])

        if not final_polys:
            raise OSMBoundaryError("Failed to assemble polygon after applying inner hole subtractions.")

        if len(final_polys) == 1:
            return final_polys[0]
        return ShapelyMultiPolygon(final_polys)
