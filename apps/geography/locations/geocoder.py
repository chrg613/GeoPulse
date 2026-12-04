"""Location discovery and geocoding adapter for GeoPulse Phase 2F.

Provides a decoupled provider interface with a concrete Photon implementation.
Respects upstream fair-use policies with:
  - Server-side caching of normalized queries (1 hour TTL).
  - Rate limiting per client/IP.
  - Debounce-compatible request timeouts and payload limits.
  - Suggestion classification (distinguishing area boundaries from point POIs).
"""

from __future__ import annotations

import hashlib
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class GeocoderError(Exception):
    """Base class for geocoder provider errors."""


class GeocoderConnectionError(GeocoderError):
    """Network connection to the geocoder provider failed."""


class GeocoderTimeoutError(GeocoderError):
    """Request to the geocoder provider timed out."""


class GeocoderResponseError(GeocoderError):
    """Provider returned a non-2xx status or malformed response."""


class GeocoderRateLimitError(GeocoderError):
    """Rate limit exceeded for location discovery queries."""


# ---------------------------------------------------------------------------
# Data Transfer Object
# ---------------------------------------------------------------------------

@dataclass
class LocationSuggestion:
    """Normalized geocoder suggestion across providers."""

    provider: str
    provider_id: str
    osm_type: str  # "node", "way", "relation", or "unknown"
    osm_id: int | None
    name: str
    display_name: str
    place_type: str  # "administrative", "city", "town", "neighbourhood", "suburb", "poi", etc.
    country: str
    country_code: str
    state: str
    city: str
    district: str
    postcode: str
    coordinate: list[float]  # [lon, lat]
    extent: list[float] | None  # [min_lon, min_lat, max_lon, max_lat] or None
    boundary_candidate: bool
    candidate_reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Provider Protocol
# ---------------------------------------------------------------------------

class GeocoderProvider(Protocol):
    """Interface for geocoding providers."""

    def search(
        self,
        query: str,
        limit: int = 6,
        lang: str = "en",
        bias_lon: float | None = None,
        bias_lat: float | None = None,
        client_ip: str | None = None,
    ) -> list[LocationSuggestion]:
        """Search for locations matching query and return normalized suggestions."""
        ...


# ---------------------------------------------------------------------------
# Photon Provider Implementation
# ---------------------------------------------------------------------------

class PhotonGeocoderProvider:
    """Photon search-as-you-type geocoder provider adapter.

    See: https://github.com/komoot/photon and https://photon.komoot.io/
    """

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float | None = None,
        cache_ttl: int = 3600,
        rate_limit_per_minute: int = 40,
    ) -> None:
        self.base_url = (base_url or getattr(settings, "PHOTON_BASE_URL", "https://photon.komoot.io")).rstrip("/")
        self.timeout = timeout if timeout is not None else getattr(settings, "PHOTON_TIMEOUT_SECONDS", 5.0)
        self.cache_ttl = cache_ttl
        self.rate_limit_per_minute = rate_limit_per_minute

    def _check_rate_limit(self, client_ip: str | None) -> None:
        """Enforce basic per-IP/client sliding window rate limiting."""
        if not client_ip:
            return
        key = f"geocoder_rl:{client_ip}"
        try:
            current_count = cache.get(key, 0)
            if current_count >= self.rate_limit_per_minute:
                logger.warning("Geocoder rate limit exceeded for IP %s (%d req/min)", client_ip, current_count)
                raise GeocoderRateLimitError("Search request limit exceeded. Please wait a moment before typing again.")
            cache.set(key, current_count + 1, timeout=60)
        except GeocoderRateLimitError:
            raise
        except Exception as exc:
            # Cache failure shouldn't completely block search
            logger.debug("Cache error during rate limit check: %s", exc)

    def search(
        self,
        query: str,
        limit: int = 6,
        lang: str = "en",
        bias_lon: float | None = None,
        bias_lat: float | None = None,
        client_ip: str | None = None,
    ) -> list[LocationSuggestion]:
        """Execute autocomplete search via Photon and return normalized suggestions."""
        q = (query or "").strip()
        if len(q) < 2:
            return []

        limit = max(1, min(limit, 15))

        # Check rate limit
        self._check_rate_limit(client_ip)

        # Build cache key
        norm_key = f"photon:{q.lower()}:{limit}:{lang}:{bias_lon}:{bias_lat}"
        cache_hash = hashlib.sha256(norm_key.encode("utf-8")).hexdigest()
        cached = cache.get(f"geocoder_q:{cache_hash}")
        if cached is not None:
            return [LocationSuggestion(**item) for item in cached]

        # Construct request URL
        params: dict[str, Any] = {
            "q": q,
            "limit": limit,
            "lang": lang or "en",
        }
        if bias_lon is not None and bias_lat is not None:
            if -180.0 <= bias_lon <= 180.0 and -90.0 <= bias_lat <= 90.0:
                params["lon"] = round(bias_lon, 4)
                params["lat"] = round(bias_lat, 4)

        url = f"{self.base_url}/api?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "GeoPulse-Spatial-Platform/2.0 (Academic Research; https://github.com/geopulse)",
                "Accept": "application/json",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = resp.status
                if status != 200:
                    raise GeocoderResponseError(f"Photon returned HTTP status {status}")
                raw_bytes = resp.read()
                data = json.loads(raw_bytes.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise GeocoderRateLimitError("Upstream geocoder rate limit encountered. Please wait.")
            raise GeocoderResponseError(f"Photon HTTP {exc.code}: {exc.reason}")
        except (urllib.error.URLError, TimeoutError) as exc:
            is_timeout = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
            if not is_timeout and isinstance(exc, urllib.error.URLError):
                is_timeout = isinstance(getattr(exc, "reason", None), TimeoutError)
            if is_timeout:
                raise GeocoderTimeoutError(f"Photon geocoder timed out after {self.timeout}s.")
            raise GeocoderConnectionError(f"Failed to connect to Photon geocoder: {exc}")
        except json.JSONDecodeError as exc:
            raise GeocoderResponseError(f"Malformed JSON from Photon geocoder: {exc}")

        suggestions = self._parse_features(data.get("features", []))

        # Cache results
        try:
            cache.set(f"geocoder_q:{cache_hash}", [s.to_dict() for s in suggestions], timeout=self.cache_ttl)
        except Exception as exc:
            logger.debug("Failed to cache geocoder results: %s", exc)

        return suggestions

    def _parse_features(self, features: list[dict[str, Any]]) -> list[LocationSuggestion]:
        """Convert Photon GeoJSON features into normalized LocationSuggestion instances."""
        results: list[LocationSuggestion] = []

        for feat in features:
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or [0.0, 0.0]

            osm_id = props.get("osm_id")
            raw_osm_type = str(props.get("osm_type", "")).upper()
            osm_type_map = {"N": "node", "W": "way", "R": "relation"}
            osm_type = osm_type_map.get(raw_osm_type, raw_osm_type.lower() or "unknown")

            name = props.get("name") or props.get("street") or props.get("city") or "Unnamed Place"
            country = props.get("country") or ""
            country_code = str(props.get("countrycode") or "").upper()
            state = props.get("state") or ""
            city = props.get("city") or ""
            district = props.get("district") or props.get("county") or ""
            postcode = props.get("postcode") or ""

            # Build display hierarchy
            parts = [name]
            for part in (props.get("locality"), district, city, state, country):
                if part and part != name and part not in parts:
                    parts.append(part)
            display_name = ", ".join(parts)

            # Classify place type
            osm_key = props.get("osm_key", "")
            osm_value = props.get("osm_value", "")
            raw_type = props.get("type", "")

            place_type = self._classify_place_type(osm_key, osm_value, raw_type)
            is_candidate, reason = self._evaluate_boundary_candidate(osm_type, osm_key, osm_value, place_type)

            extent = props.get("extent")
            if extent and isinstance(extent, list) and len(extent) == 4:
                # Photon extent format: [min_lon, max_lat, max_lon, min_lat] or [min_lon, min_lat, max_lon, max_lat]
                # Standardize to [min_lon, min_lat, max_lon, max_lat]
                min_x = min(extent[0], extent[2])
                max_x = max(extent[0], extent[2])
                min_y = min(extent[1], extent[3])
                max_y = max(extent[1], extent[3])
                extent_clean = [min_x, min_y, max_x, max_y]
            else:
                extent_clean = None

            results.append(
                LocationSuggestion(
                    provider="photon",
                    provider_id=f"{raw_osm_type}{osm_id}" if osm_id else "",
                    osm_type=osm_type,
                    osm_id=int(osm_id) if osm_id is not None else None,
                    name=name,
                    display_name=display_name,
                    place_type=place_type,
                    country=country,
                    country_code=country_code,
                    state=state,
                    city=city,
                    district=district,
                    postcode=postcode,
                    coordinate=[float(coords[0]), float(coords[1])],
                    extent=extent_clean,
                    boundary_candidate=is_candidate,
                    candidate_reason=reason,
                )
            )

        return results

    @staticmethod
    def _classify_place_type(osm_key: str, osm_value: str, raw_type: str) -> str:
        """Derive semantic place type from OSM key/value and Photon type."""
        if osm_key == "boundary" or osm_value == "administrative":
            return "administrative"
        if osm_value in ("city", "town"):
            return osm_value
        if osm_value in ("suburb", "neighbourhood", "locality", "quarter", "village"):
            return "neighbourhood"
        if osm_key == "highway":
            return "street"
        if osm_key in ("amenity", "shop", "tourism", "office", "leisure"):
            return "poi"
        if raw_type:
            return raw_type
        return "place"

    @staticmethod
    def _evaluate_boundary_candidate(
        osm_type: str, osm_key: str, osm_value: str, place_type: str
    ) -> tuple[bool, str]:
        """Determine whether the object has a plausible polygon boundary."""
        if osm_type == "node":
            return (
                False,
                "Point-only node (no area boundary). Select an enclosing locality or draw a custom boundary.",
            )

        if osm_key == "highway" and osm_value not in ("pedestrian", "service"):
            return (
                False,
                "Linear road or street segment. Street centerlines do not define an area boundary.",
            )

        if place_type in ("administrative", "city", "town", "neighbourhood") or osm_key == "boundary":
            return (
                True,
                "Administrative or locality polygon mapped in OpenStreetMap.",
            )

        if osm_type == "relation":
            return (
                True,
                "OSM relation with potential boundary polygon members.",
            )

        if osm_type == "way" and osm_key in ("leisure", "landuse", "natural"):
            return (
                True,
                "Enclosed area or landuse polygon.",
            )

        return (
            False,
            "Feature is not categorized as an area boundary. Custom polygon drawing or upload recommended.",
        )


# ---------------------------------------------------------------------------
# Factory Helper
# ---------------------------------------------------------------------------

def get_geocoder_provider() -> GeocoderProvider:
    """Return the configured GeocoderProvider instance."""
    provider_name = getattr(settings, "GEOPULSE_GEOCODER_PROVIDER", "photon").lower()
    if provider_name == "photon":
        return PhotonGeocoderProvider()
    # Default fallback
    return PhotonGeocoderProvider()
