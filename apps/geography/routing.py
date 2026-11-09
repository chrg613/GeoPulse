"""
Valhalla pedestrian routing client for GeoPulse.

Provides typed wrappers around the Valhalla HTTP API:
  - route_pedestrian()         — point-to-point pedestrian route
  - pedestrian_matrix()        — many-to-many travel time / distance matrix
  - pedestrian_isochrone()     — pedestrian reachability contours

Design decisions
----------------
* Uses stdlib ``urllib.request`` only — no new runtime dependencies.
* Reads ``settings.VALHALLA_BASE_URL`` (default: ``http://localhost:8002``).
* Finite connection + read timeouts on every request.
* Raises typed exceptions so callers can handle specific failure modes.
* Coordinate order throughout this module: ``(longitude, latitude)`` — the
  GEOS/GeoJSON convention.  Valhalla JSON requires ``lon``/``lat`` keys, which
  this module constructs explicitly.
* Never fabricates route times or geometries; raises on any HTTP/parse error.

Limitations
-----------
* No persistent connection pooling (urllib is one-shot per call).
* Valhalla's encoded polyline shape is returned as-is; callers that need a
  GeoJSON LineString must decode it separately (e.g. with ``polyline``).
* Multimodal or non-pedestrian costing is not exposed.
"""

from __future__ import annotations

import json
import math
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class ValhallaError(Exception):
    """Base class for all Valhalla client errors."""


class ValhallaConnectionError(ValhallaError):
    """Network connection to the Valhalla service failed."""


class ValhallaTimeoutError(ValhallaError):
    """Request to the Valhalla service timed out."""


class ValhallaHTTPError(ValhallaError):
    """The Valhalla service returned a non-2xx HTTP status."""

    def __init__(self, status_code: int, body: str = "") -> None:
        self.status_code = status_code
        self.body = body
        super().__init__(f"HTTP {status_code}: {body[:200]}")


class ValhallaResponseError(ValhallaError):
    """The Valhalla service returned a parseable but semantically invalid response."""


class ValhallaInvalidCoordinateError(ValhallaError):
    """A supplied coordinate is out of valid WGS-84 range or non-finite."""


class ValhallaMissingConfigError(ValhallaError):
    """The Valhalla base URL is configured as an empty string."""


def decode_polyline(encoded: str, precision: int = 6) -> list[tuple[float, float]]:
    """
    Decode an encoded polyline string into a list of (lon, lat) tuples.

    Valhalla uses 6 digits of decimal precision (precision=6) by default.
    Returns coordinates in GeoJSON (lon, lat) order.
    """
    if not encoded:
        return []

    factor = 10**precision
    coordinates: list[tuple[float, float]] = []
    lat = 0
    lng = 0
    index = 0
    length = len(encoded)

    while index < length:
        # Decode latitude
        shift = 0
        result = 0
        while True:
            if index >= length:
                break
            b = ord(encoded[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlat = ~(result >> 1) if (result & 1) else (result >> 1)
        lat += dlat

        # Decode longitude
        shift = 0
        result = 0
        while True:
            if index >= length:
                break
            b = ord(encoded[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlng = ~(result >> 1) if (result & 1) else (result >> 1)
        lng += dlng

        coordinates.append((round(lng / factor, 6), round(lat / factor, 6)))

    return coordinates


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------

@dataclass
class RouteResult:
    """Pedestrian route between two points."""

    duration_seconds: float
    distance_metres: float
    #: Valhalla encoded-polyline shape string (may be None for zero-distance routes).
    shape: str | None
    #: Raw leg summaries from the Valhalla response.
    legs: list[dict[str, Any]]
    #: Full deserialized Valhalla response (for debugging / downstream processing).
    raw: dict[str, Any]

    @property
    def coordinates(self) -> list[tuple[float, float]]:
        """Decoded list of (lon, lat) coordinates from the route polyline."""
        if not self.shape:
            return []
        return decode_polyline(self.shape, precision=6)

    @property
    def geojson_geometry(self) -> dict[str, Any] | None:
        """GeoJSON LineString geometry dictionary for the route."""
        coords = self.coordinates
        if not coords:
            return None
        return {
            "type": "LineString",
            "coordinates": coords,
        }


@dataclass
class MatrixResult:
    """Many-to-many travel time and distance matrix."""

    #: ``durations_seconds[i][j]`` is the travel time from origin *i* to
    #: destination *j*, or ``None`` if unreachable.
    durations_seconds: list[list[float | None]]
    #: Corresponding distances in metres; ``None`` if unreachable.
    distances_metres: list[list[float | None]]
    raw: dict[str, Any]


@dataclass
class IsochroneResult:
    """Pedestrian reachability contours (isochrones)."""

    #: Individual GeoJSON Feature objects, one per requested contour.
    contours: list[dict[str, Any]]
    #: Full GeoJSON FeatureCollection as returned by Valhalla.
    geojson: dict[str, Any]
    raw: dict[str, Any]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_DEFAULT_BASE_URL = "http://localhost:8002"
_USER_AGENT = "GeoPulse/1.0 (+https://github.com/geopulse)"


def _get_base_url(base_url: str | None) -> str:
    """Resolve the Valhalla base URL from argument or settings."""
    if base_url is not None:
        url = base_url.rstrip("/")
    else:
        url = getattr(settings, "VALHALLA_BASE_URL", _DEFAULT_BASE_URL)
        if isinstance(url, str):
            url = url.rstrip("/")
        else:
            url = _DEFAULT_BASE_URL

    if not url:
        raise ValhallaMissingConfigError(
            "VALHALLA_BASE_URL is set to an empty string in settings. "
            "Set it to the Valhalla service URL (e.g. http://localhost:8002) "
            "or start the routing container with: "
            "docker compose --profile routing up -d valhalla"
        )
    return url


def _validate_coordinate(lon: float, lat: float, label: str = "coordinate") -> None:
    """Raise ValhallaInvalidCoordinateError if either value is out of WGS-84 range."""
    for name, value, lo, hi in (
        ("longitude", lon, -180.0, 180.0),
        ("latitude", lat, -90.0, 90.0),
    ):
        if not isinstance(value, (int, float)):
            raise ValhallaInvalidCoordinateError(
                f"{label} {name} must be numeric, got {type(value).__name__}"
            )
        if not math.isfinite(value):
            raise ValhallaInvalidCoordinateError(
                f"{label} {name} is non-finite: {value}"
            )
        if not (lo <= value <= hi):
            raise ValhallaInvalidCoordinateError(
                f"{label} {name} {value} is outside valid range [{lo}, {hi}]"
            )


def _valhalla_location(lon: float, lat: float) -> dict[str, float]:
    """Return a Valhalla location dict from (lon, lat)."""
    return {"lon": lon, "lat": lat}


def _post_json(
    url: str,
    payload: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    """
    POST *payload* as JSON to *url* with the given *timeout*.

    Returns the parsed JSON response dict.
    Raises typed ValhallaError subclasses on all failure modes.
    """
    body_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body_text = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body_text = ""
        raise ValhallaHTTPError(exc.code, body_text) from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, socket.timeout) or isinstance(exc.reason, TimeoutError):
            raise ValhallaTimeoutError(
                f"Request to {url} timed out after {timeout}s"
            ) from exc
        raise ValhallaConnectionError(
            f"Could not connect to Valhalla at {url}: {reason}"
        ) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise ValhallaTimeoutError(
            f"Request to {url} timed out after {timeout}s"
        ) from exc

    # Parse JSON
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValhallaResponseError(
            f"Valhalla returned non-JSON response: {raw_bytes[:200]!r}"
        ) from exc

    if not isinstance(data, dict):
        raise ValhallaResponseError(
            f"Expected a JSON object from Valhalla, got {type(data).__name__}"
        )

    # Valhalla signals application-level errors with an ``error_code`` key.
    if "error_code" in data or "error" in data:
        error_msg = data.get("error", "Unknown Valhalla error")
        error_code = data.get("error_code", "N/A")
        status_code = data.get("status_code", "N/A")
        raise ValhallaResponseError(
            f"Valhalla error {error_code} (HTTP {status_code}): {error_msg}"
        )

    return data


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def route_pedestrian(
    origin: tuple[float, float],
    destination: tuple[float, float],
    *,
    base_url: str | None = None,
    timeout: float = 10.0,
) -> RouteResult:
    """
    Request a pedestrian route from *origin* to *destination* via Valhalla.

    Parameters
    ----------
    origin:
        ``(longitude, latitude)`` of the starting point (WGS-84).
    destination:
        ``(longitude, latitude)`` of the ending point (WGS-84).
    base_url:
        Override the Valhalla base URL.  Falls back to
        ``settings.VALHALLA_BASE_URL`` or ``http://localhost:8002``.
    timeout:
        HTTP request timeout in seconds (applies to both connection and read).

    Returns
    -------
    RouteResult

    Raises
    ------
    ValhallaInvalidCoordinateError
        If any coordinate is non-finite or out of WGS-84 range.
    ValhallaMissingConfigError
        If ``VALHALLA_BASE_URL`` is explicitly set to an empty string.
    ValhallaConnectionError
        If the network connection fails.
    ValhallaTimeoutError
        If the request times out.
    ValhallaHTTPError
        If Valhalla returns a non-2xx HTTP status.
    ValhallaResponseError
        If the response is not valid JSON or Valhalla returns an error body.
    """
    origin_lon, origin_lat = origin
    dest_lon, dest_lat = destination

    _validate_coordinate(origin_lon, origin_lat, "origin")
    _validate_coordinate(dest_lon, dest_lat, "destination")

    base = _get_base_url(base_url)
    url = f"{base}/route"

    payload: dict[str, Any] = {
        "costing": "pedestrian",
        "locations": [
            _valhalla_location(origin_lon, origin_lat),
            _valhalla_location(dest_lon, dest_lat),
        ],
        "directions_options": {"units": "km"},
    }

    data = _post_json(url, payload, timeout)

    # Extract trip summary
    try:
        trip = data["trip"]
        summary = trip["summary"]
        duration_seconds = float(summary["time"])
        # Valhalla returns distance in kilometres (we requested km units).
        distance_metres = float(summary["length"]) * 1000.0
        legs = trip.get("legs", [])
        # shape is on each leg; collect all if multiple legs present.
        shape_parts = [leg["shape"] for leg in legs if leg.get("shape")]
        shape = shape_parts[0] if len(shape_parts) == 1 else ("|".join(shape_parts) if shape_parts else None)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValhallaResponseError(
            f"Unexpected Valhalla /route response structure: {exc}"
        ) from exc

    return RouteResult(
        duration_seconds=duration_seconds,
        distance_metres=distance_metres,
        shape=shape,
        legs=legs,
        raw=data,
    )


def pedestrian_matrix(
    origins: list[tuple[float, float]],
    destinations: list[tuple[float, float]],
    *,
    base_url: str | None = None,
    timeout: float = 30.0,
) -> MatrixResult:
    """
    Request a pedestrian travel-time / distance matrix from Valhalla.

    Parameters
    ----------
    origins:
        List of ``(longitude, latitude)`` pairs.
    destinations:
        List of ``(longitude, latitude)`` pairs.
    base_url:
        Override the Valhalla base URL.
    timeout:
        HTTP request timeout in seconds.

    Returns
    -------
    MatrixResult
        ``durations_seconds[i][j]`` is the pedestrian travel time from
        *origins[i]* to *destinations[j]*, or ``None`` if unreachable.

    Raises
    ------
    ValhallaInvalidCoordinateError, ValhallaMissingConfigError,
    ValhallaConnectionError, ValhallaTimeoutError, ValhallaHTTPError,
    ValhallaResponseError
    """
    if not origins:
        raise ValhallaInvalidCoordinateError("origins list must not be empty")
    if not destinations:
        raise ValhallaInvalidCoordinateError("destinations list must not be empty")

    for i, (lon, lat) in enumerate(origins):
        _validate_coordinate(lon, lat, f"origins[{i}]")
    for j, (lon, lat) in enumerate(destinations):
        _validate_coordinate(lon, lat, f"destinations[{j}]")

    base = _get_base_url(base_url)
    url = f"{base}/sources_to_targets"

    payload: dict[str, Any] = {
        "costing": "pedestrian",
        "sources": [_valhalla_location(lon, lat) for lon, lat in origins],
        "targets": [_valhalla_location(lon, lat) for lon, lat in destinations],
    }

    data = _post_json(url, payload, timeout)

    # Valhalla matrix response: {"sources_to_targets": [[{time, distance, ...}, ...], ...]}
    try:
        raw_rows = data["sources_to_targets"]
        durations: list[list[float | None]] = []
        distances: list[list[float | None]] = []
        for row in raw_rows:
            dur_row: list[float | None] = []
            dist_row: list[float | None] = []
            for cell in row:
                if not isinstance(cell, dict):
                    dur_row.append(None)
                    dist_row.append(None)
                    continue
                t = cell.get("time")
                d = cell.get("distance")
                # Valhalla uses null, missing keys, or negative sentinel values (e.g. -1) for unreachable cells.
                # In accordance with AGENTS.md rule 9, never coerce missing routes to zero.
                if (
                    t is None
                    or d is None
                    or (isinstance(t, (int, float)) and t < 0)
                    or (isinstance(d, (int, float)) and d < 0)
                ):
                    dur_row.append(None)
                    dist_row.append(None)
                else:
                    dur_row.append(float(t))
                    dist_row.append(float(d) * 1000.0)
            durations.append(dur_row)
            distances.append(dist_row)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValhallaResponseError(
            f"Unexpected Valhalla /sources_to_targets response structure: {exc}"
        ) from exc

    return MatrixResult(
        durations_seconds=durations,
        distances_metres=distances,
        raw=data,
    )


def pedestrian_isochrone(
    origin: tuple[float, float],
    contours_minutes: list[int],
    *,
    base_url: str | None = None,
    timeout: float = 30.0,
) -> IsochroneResult:
    """
    Request pedestrian reachability contours (isochrones) from Valhalla.

    .. warning::
        The polygons returned are **network-based isochrones**, not simple
        radius buffers.  They represent areas reachable by walking within the
        specified time along the routable network.

    Parameters
    ----------
    origin:
        ``(longitude, latitude)`` of the origin point (WGS-84).
    contours_minutes:
        List of walking-time thresholds in minutes (e.g. ``[5, 10, 15]``).
        Must be non-empty; each value must be a positive integer.
    base_url:
        Override the Valhalla base URL.
    timeout:
        HTTP request timeout in seconds.

    Returns
    -------
    IsochroneResult

    Raises
    ------
    ValhallaInvalidCoordinateError, ValhallaMissingConfigError,
    ValhallaConnectionError, ValhallaTimeoutError, ValhallaHTTPError,
    ValhallaResponseError
    """
    origin_lon, origin_lat = origin
    _validate_coordinate(origin_lon, origin_lat, "origin")

    if not contours_minutes:
        raise ValhallaInvalidCoordinateError("contours_minutes must not be empty")
    for m in contours_minutes:
        if not isinstance(m, int) or m <= 0:
            raise ValhallaInvalidCoordinateError(
                f"Each contour value must be a positive integer, got: {m!r}"
            )

    base = _get_base_url(base_url)
    url = f"{base}/isochrone"

    payload: dict[str, Any] = {
        "costing": "pedestrian",
        "locations": [_valhalla_location(origin_lon, origin_lat)],
        "contours": [{"time": m} for m in contours_minutes],
        "polygons": True,
        "generalize": 50,  # metres — reduces vertex count without losing shape
    }

    data = _post_json(url, payload, timeout)

    # Valhalla isochrone response is a GeoJSON FeatureCollection.
    try:
        if data.get("type") != "FeatureCollection":
            raise ValhallaResponseError(
                "Valhalla /isochrone did not return a GeoJSON FeatureCollection"
            )
        features = data.get("features", [])
        if not isinstance(features, list):
            raise ValhallaResponseError(
                "GeoJSON FeatureCollection 'features' is not a list"
            )
    except ValhallaResponseError:
        raise
    except (KeyError, TypeError) as exc:
        raise ValhallaResponseError(
            f"Unexpected Valhalla /isochrone response structure: {exc}"
        ) from exc

    return IsochroneResult(
        contours=features,
        geojson=data,
        raw=data,
    )
