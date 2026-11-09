"""
Pedestrian Accessibility Analysis Engine for GeoPulse (V1).

Connects the OSM facility database with the Valhalla routing engine to calculate
pedestrian travel times from an origin coordinate to all eligible OSM features.

Design decisions
----------------
* All input / output coordinates are WGS 84 (EPSG:4326) in ``(longitude, latitude)``
  order — the GeoJSON convention used throughout this codebase.
* Distance and routing are based on actual network travel time from Valhalla, not
  straight-line buffers.  Per AGENTS.md rule 8, results are never described as
  walkable buffers or catchments.
* Cumulative threshold semantics:
  Threshold bands (e.g. ≤5min, ≤10min, ≤15min) are cumulative.  A facility reachable
  in 4 minutes appears in the ≤5min, ≤10min, and ≤15min bands.
* Discrete reachability states:
  Every candidate facility is classified into one of:
    - ``reachable_within_threshold``: Valid route ≤ max threshold.
    - ``beyond_max_threshold``: Valid route exists, but exceeds the largest threshold.
    - ``unroutable``: Valhalla returned null/unreachable (no network path found).
    - ``unsnappable``: Candidate could not be matched to the pedestrian road graph.
    - ``invalid_candidate``: Geometry or candidate preparation failed (e.g. empty or
      unsupported geometry).
* Matrix batching: Valhalla's ``/sources_to_targets`` is called in batches of
  ``MATRIX_BATCH_SIZE`` destinations to avoid overly large payloads.
* Unroutable routes are preserved as ``None`` (never coerced to 0).  Per
  AGENTS.md rule 9.
* Transit features are raw OSM mapped elements (ways, nodes, relations).  They
  are NOT clustered or deduplicated by station.  Separate station entrances,
  lifts, and stop positions do NOT represent independent stations.  A warning is
  always included in ``AccessibilityResult.warnings`` when transit features exist.
* Access filtering is performed in Python after the DB fetch because
  ``OSMFeature.access_level`` is a @property calling ``interpret_access(tags)``
  and is not a database column.
* This module is strictly read-only; it never modifies the database.

Limitations & Valhalla Diagnostics
----------------------------------
* Valhalla's ``/sources_to_targets`` endpoint returns ``null`` travel time for
  both unsnappable coordinates (too far from any routable edge) and unroutable
  routes (disconnected graph components).  To independently distinguish
  ``unsnappable`` from ``unroutable`` features without ambiguity, a separate
  pre-routing call to Valhalla's ``/locate`` endpoint is required.
* Snap distance is estimated from the ``to_lat`` / ``to_lon`` coordinates
  in the matrix response when available.  If Valhalla omits them, snap distance
  is ``None``.
* This service does not apply population weighting, scoring formulas, or ranking.
"""

from __future__ import annotations

import datetime
import math
from dataclasses import dataclass, field
from typing import Any

from django.contrib.gis.geos import (
    GeometryCollection,
    LineString,
    MultiLineString,
    MultiPolygon,
    Point,
    Polygon,
)

from apps.geography.ingestion.classifier import interpret_access
from apps.geography.models import OSMFeature, OSMRelationMember
from apps.geography.routing import (
    ValhallaError,
    ValhallaInvalidCoordinateError,
    _validate_coordinate,
    pedestrian_matrix,
)

# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

#: Maximum number of destinations per Valhalla matrix request.
#: Keeping this ≤ 50 avoids overly large payloads and matches documented
#: Valhalla server defaults for matrix_locations.
MATRIX_BATCH_SIZE: int = 50

#: Snap distance (metres) above which a warning is attached to the result.
#: If Valhalla snaps a routing candidate more than this distance, the mapped
#: coordinate may not accurately represent the facility's road-network location.
MAX_ACCEPTABLE_SNAP_METRES: float = 300.0

#: Access policy labels.
ACCESS_POLICY_ALL = "all"
ACCESS_POLICY_PUBLIC = "public"
ACCESS_POLICY_EXCLUDE_PRIVATE = "exclude_private"

VALID_ACCESS_POLICIES = {ACCESS_POLICY_ALL, ACCESS_POLICY_PUBLIC, ACCESS_POLICY_EXCLUDE_PRIVATE}

#: Access levels treated as "public" for the ``public`` policy.
_PUBLIC_ACCESS_LEVELS = {"public", "permissive", "unspecified"}

#: Access levels excluded under ``exclude_private``.
_PRIVATE_ACCESS_LEVELS = {"private", "customers", "restricted"}


class ReachabilityStatus:
    """Discrete reachability states for audited candidate features."""

    REACHABLE_WITHIN_THRESHOLD = "reachable_within_threshold"
    BEYOND_MAX_THRESHOLD = "beyond_max_threshold"
    UNROUTABLE = "unroutable"
    UNSNAPPABLE = "unsnappable"
    INVALID_CANDIDATE = "invalid_candidate"

    ALL = {
        REACHABLE_WITHIN_THRESHOLD,
        BEYOND_MAX_THRESHOLD,
        UNROUTABLE,
        UNSNAPPABLE,
        INVALID_CANDIDATE,
    }


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass
class AccessCandidate:
    """An eligible pedestrian access point (e.g. subway entrance) for a transit station."""

    member_id: int | None
    osm_type: str
    osm_id: int
    role: str
    name: str
    tags: dict[str, Any]
    coordinate: tuple[float, float]
    candidate_type: str
    feature_ref_id: int | None = None
    duration_seconds: float | None = None
    distance_metres: float | None = None
    snap_distance_metres: float | None = None
    snap_warning: bool = False

    @property
    def duration_minutes(self) -> float | None:
        """Travel time in minutes, or None if not routed."""
        if self.duration_seconds is None:
            return None
        return self.duration_seconds / 60.0

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-compatible dictionary."""
        return {
            "member_id": self.member_id,
            "osm_type": self.osm_type,
            "osm_id": self.osm_id,
            "role": self.role,
            "name": self.name,
            "tags": self.tags,
            "candidate_type": self.candidate_type,
            "coordinate": list(self.coordinate),
            "feature_ref_id": self.feature_ref_id,
            "duration_seconds": self.duration_seconds,
            "duration_minutes": (
                round(self.duration_minutes, 2)
                if self.duration_minutes is not None
                else None
            ),
            "distance_metres": (
                round(self.distance_metres, 1)
                if self.distance_metres is not None
                else None
            ),
            "snap_warning": self.snap_warning,
            "snap_distance_metres": (
                round(self.snap_distance_metres, 1)
                if self.snap_distance_metres is not None
                else None
            ),
        }


@dataclass
class ExcludedMember:
    """A relation member excluded from pedestrian access routing."""

    member_id: int | None
    osm_type: str
    osm_id: int
    role: str
    reason: str
    tags: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-compatible dictionary."""
        return {
            "member_id": self.member_id,
            "osm_type": self.osm_type,
            "osm_id": self.osm_id,
            "role": self.role,
            "reason": self.reason,
            "tags": self.tags,
        }


@dataclass
class LogicalTransitDestination:
    """A logical transit station aggregated from an OSM stop_area relation."""

    relation_osm_id: int
    relation_feature_id: int | None
    name: str
    category: str
    feature_class: str
    tags: dict[str, Any]
    access_candidates: list[AccessCandidate] = field(default_factory=list)
    excluded_members: list[ExcludedMember] = field(default_factory=list)
    best_candidate: AccessCandidate | None = None
    min_duration_seconds: float | None = None
    min_distance_metres: float | None = None
    status: str = ReachabilityStatus.INVALID_CANDIDATE
    diagnostic_status: str = "ok"

    @property
    def min_duration_minutes(self) -> float | None:
        """Minimum travel time in minutes, or None if not reached."""
        if self.min_duration_seconds is None:
            return None
        return self.min_duration_seconds / 60.0

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-compatible dictionary."""
        return {
            "relation_osm_id": self.relation_osm_id,
            "relation_feature_id": self.relation_feature_id,
            "name": self.name,
            "category": self.category,
            "feature_class": self.feature_class,
            "tags": self.tags,
            "diagnostic_status": self.diagnostic_status,
            "status": self.status,
            "min_duration_seconds": self.min_duration_seconds,
            "min_duration_minutes": (
                round(self.min_duration_minutes, 2)
                if self.min_duration_minutes is not None
                else None
            ),
            "min_distance_metres": (
                round(self.min_distance_metres, 1)
                if self.min_distance_metres is not None
                else None
            ),
            "best_candidate": self.best_candidate.to_dict() if self.best_candidate else None,
            "access_candidates_count": len(self.access_candidates),
            "access_candidates": [c.to_dict() for c in self.access_candidates],
            "excluded_members_count": len(self.excluded_members),
            "excluded_members": [m.to_dict() for m in self.excluded_members],
        }


@dataclass
class FeatureAccessResult:
    """Travel-time result for a single OSM feature from the origin."""

    osm_feature_id: int
    osm_type: str
    osm_id: int
    name: str
    category: str
    feature_class: str
    access_level: str
    routing_candidate: tuple[float, float] | None  # (lon, lat) used for Valhalla, or None if invalid
    geometry_type: str
    duration_seconds: float | None  # None for unroutable/unsnappable/invalid
    distance_metres: float | None   # None for unroutable/unsnappable/invalid
    status: str                     # ReachabilityStatus value
    snap_warning: bool              # True when snap_distance_metres > threshold
    snap_distance_metres: float | None  # estimated; None if Valhalla did not expose it

    @property
    def duration_minutes(self) -> float | None:
        """Travel time in minutes, or None if not routed."""
        if self.duration_seconds is None:
            return None
        return self.duration_seconds / 60.0

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-compatible dictionary."""
        return {
            "osm_feature_id": self.osm_feature_id,
            "osm_type": self.osm_type,
            "osm_id": self.osm_id,
            "name": self.name,
            "category": self.category,
            "feature_class": self.feature_class,
            "access_level": self.access_level,
            "routing_candidate": (
                list(self.routing_candidate)
                if self.routing_candidate is not None
                else None
            ),
            "geometry_type": self.geometry_type,
            "status": self.status,
            "duration_seconds": self.duration_seconds,
            "duration_minutes": (
                round(self.duration_minutes, 2)
                if self.duration_minutes is not None
                else None
            ),
            "distance_metres": (
                round(self.distance_metres, 1)
                if self.distance_metres is not None
                else None
            ),
            "snap_warning": self.snap_warning,
            "snap_distance_metres": (
                round(self.snap_distance_metres, 1)
                if self.snap_distance_metres is not None
                else None
            ),
        }


@dataclass
class ThresholdBand:
    """Cumulative reachability threshold (≤ threshold_minutes)."""

    threshold_minutes: int
    features: list[FeatureAccessResult] = field(default_factory=list)
    counts_by_category: dict[str, int] = field(default_factory=dict)


@dataclass
class AccessibilityResult:
    """Complete pedestrian accessibility analysis result from a single origin."""

    origin: tuple[float, float]           # (lon, lat) WGS 84
    analysis_timestamp: str               # ISO 8601 UTC
    routing_engine: str                   # "valhalla"
    travel_profile: str                   # "pedestrian"
    thresholds_minutes: list[int]
    source_batch_id: int | None
    bands: list[ThresholdBand]            # cumulative bands: <= 5, <= 10, <= 15
    features: list[FeatureAccessResult]   # all evaluated candidate features
    total_candidates: int
    successfully_routed_count: int        # valid route exists (within or beyond threshold)
    reachable_within_threshold_count: int # duration <= max threshold
    beyond_max_threshold: list[FeatureAccessResult]
    unroutable: list[FeatureAccessResult]
    unsnappable: list[FeatureAccessResult]
    invalid_candidates: list[FeatureAccessResult]
    warnings: list[str]
    limitations: list[str]
    logical_transit_destinations: list[LogicalTransitDestination] = field(default_factory=list)

    @property
    def unreachable(self) -> list[FeatureAccessResult]:
        """Backwards-compatibility property: unroutable + unsnappable."""
        return self.unroutable + self.unsnappable

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-compatible dictionary suitable for CLI output."""
        # Cumulative summary table: threshold → {total, by_category}
        summary_bands: dict[str, Any] = {}
        for band in self.bands:
            key = str(band.threshold_minutes)
            summary_bands[key] = {
                "total": len(band.features),
                "by_category": dict(band.counts_by_category),
            }

        diagnostics = {
            "total_candidates": self.total_candidates,
            "successfully_routed": self.successfully_routed_count,
            "reachable_within_max_threshold": self.reachable_within_threshold_count,
            "beyond_max_threshold": len(self.beyond_max_threshold),
            "unroutable": len(self.unroutable),
            "unsnappable": len(self.unsnappable),
            "invalid_candidates": len(self.invalid_candidates),
            "snap_warnings_count": sum(1 for f in self.features if f.snap_warning),
            "logical_transit_destinations_count": len(self.logical_transit_destinations),
        }

        # Build full summary including both legacy top-level keys and explicit diagnostics
        summary = dict(summary_bands)
        summary["beyond_max_threshold"] = len(self.beyond_max_threshold)
        summary["unroutable"] = len(self.unroutable)
        summary["unsnappable"] = len(self.unsnappable)
        summary["invalid_candidates"] = len(self.invalid_candidates)
        summary["unreachable"] = len(self.unroutable) + len(self.unsnappable)

        return {
            "provenance": {
                "origin": {"lon": self.origin[0], "lat": self.origin[1]},
                "analysis_timestamp": self.analysis_timestamp,
                "routing_engine": self.routing_engine,
                "travel_profile": self.travel_profile,
                "thresholds_minutes": self.thresholds_minutes,
                "source_batch_id": self.source_batch_id,
                "limitations": self.limitations,
            },
            "diagnostics": diagnostics,
            "summary": summary,
            "logical_transit_destinations": [s.to_dict() for s in self.logical_transit_destinations],
            "features": [f.to_dict() for f in self.features],
            "warnings": self.warnings,
        }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _geom_routing_point(geom: Any) -> tuple[float, float] | None:
    """
    Derive a single (lon, lat) routing coordinate from a GEOS geometry.

    Strategy by geometry type:
    - Point           → use the point coordinates directly.
    - Polygon /
      MultiPolygon    → ``point_on_surface`` interior representative point.
                        PostGIS ``ST_PointOnSurface`` guarantees the point lies
                        inside the polygon boundary (unlike centroid, which may
                        fall outside a concave polygon). This point is NOT
                        claimed to be an entrance.
    - LineString      → midpoint at 50% arc length via interpolate_normalized(0.5).
    - MultiLineString → midpoint of the longest component LineString.
    - Other / NULL    → returns None.
    """
    if geom is None or geom.empty:
        return None

    geom_type = geom.geom_type

    if geom_type == "Point":
        return (geom.x, geom.y)

    if geom_type in ("Polygon", "MultiPolygon"):
        pt = geom.point_on_surface
        return (pt.x, pt.y)

    if geom_type == "LineString":
        pt = geom.interpolate_normalized(0.5)
        return (pt.x, pt.y)

    if geom_type == "MultiLineString":
        longest: LineString | None = None
        longest_len = -1.0
        for i in range(geom.num_geom):
            part = geom[i]
            if part.length > longest_len:
                longest_len = part.length
                longest = part
        if longest is None:
            return None
        pt = longest.interpolate_normalized(0.5)
        return (pt.x, pt.y)

    return None


def _routing_candidate(feature: OSMFeature) -> tuple[float, float] | None:
    """
    Derive a single (lon, lat) routing coordinate from a feature's geometry.
    """
    return _geom_routing_point(feature.geometry)


def classify_station_member(
    member: OSMRelationMember,
) -> tuple[AccessCandidate | None, ExcludedMember | None]:
    """
    Classify an OSMRelationMember into an AccessCandidate or ExcludedMember.

    Access candidates are legitimate pedestrian entry points into a station.
    Stop positions and station centroids are explicitly excluded.
    Roles are stored verbatim on the candidate/excluded record.
    """
    tags = dict(member.member_tags or {})
    if member.member_feature and member.member_feature.tags:
        tags = {**member.member_feature.tags, **tags}

    geom = member.geometry
    if geom is None and member.member_feature and member.member_feature.geometry:
        geom = member.member_feature.geometry

    role_verbatim = member.role  # Stored verbatim
    role_lower = role_verbatim.strip().lower()

    # Determine display name
    name = ""
    if member.member_feature and member.member_feature.name:
        name = member.member_feature.name
    elif tags.get("name"):
        name = tags["name"]
    elif tags.get("ref"):
        name = f"Entrance {tags['ref']}"
    elif role_verbatim:
        name = f"{role_verbatim} {member.member_ref}"
    else:
        name = f"{member.member_type}/{member.member_ref}"

    feature_ref_id = member.member_feature_id

    # 1. Missing or empty geometry
    if geom is None or geom.empty:
        return (
            None,
            ExcludedMember(
                member_id=member.pk,
                osm_type=member.member_type,
                osm_id=member.member_ref,
                role=role_verbatim,
                reason="missing_geometry",
                tags=tags,
            ),
        )

    # 2. Excluded stop positions (track positions where trains/buses stop)
    if (
        role_lower in ("stop", "stop_position", "stop_entry_only", "stop_exit_only")
        or tags.get("public_transport") == "stop_position"
        or tags.get("railway") == "stop"
    ):
        return (
            None,
            ExcludedMember(
                member_id=member.pk,
                osm_type=member.member_type,
                osm_id=member.member_ref,
                role=role_verbatim,
                reason="stop_position",
                tags=tags,
            ),
        )

    # 3. Check for explicit pedestrian entrance
    is_subway_entrance = tags.get("railway") == "subway_entrance"
    has_entrance_tag = "entrance" in tags and str(tags.get("entrance")).lower() not in ("no", "none")
    has_entrance_role = role_lower in ("entrance", "entry", "exit", "subway_entrance")

    if is_subway_entrance or has_entrance_tag or has_entrance_role:
        cand_type = "subway_entrance" if is_subway_entrance else "entrance"
        coord = _geom_routing_point(geom)
        if coord is not None:
            return (
                AccessCandidate(
                    member_id=member.pk,
                    osm_type=member.member_type,
                    osm_id=member.member_ref,
                    role=role_verbatim,
                    name=name,
                    tags=tags,
                    coordinate=coord,
                    candidate_type=cand_type,
                    feature_ref_id=feature_ref_id,
                ),
                None,
            )
        return (
            None,
            ExcludedMember(
                member_id=member.pk,
                osm_type=member.member_type,
                osm_id=member.member_ref,
                role=role_verbatim,
                reason="unsupported_entrance_geometry",
                tags=tags,
            ),
        )

    # 4. Station centroids (mapped railway=station or public_transport=station node/area)
    if tags.get("public_transport") == "station" or tags.get("railway") == "station":
        return (
            None,
            ExcludedMember(
                member_id=member.pk,
                osm_type=member.member_type,
                osm_id=member.member_ref,
                role=role_verbatim,
                reason="station_centroid",
                tags=tags,
            ),
        )

    # 5. Platforms / Boarding points
    is_platform = (
        tags.get("public_transport") == "platform"
        or tags.get("railway") == "platform"
        or tags.get("highway") == "bus_stop"
        or role_lower in ("platform", "platform_edge")
    )
    if is_platform:
        if geom.geom_type == "Point":
            return (
                AccessCandidate(
                    member_id=member.pk,
                    osm_type=member.member_type,
                    osm_id=member.member_ref,
                    role=role_verbatim,
                    name=name,
                    tags=tags,
                    coordinate=(geom.x, geom.y),
                    candidate_type="platform",
                    feature_ref_id=feature_ref_id,
                ),
                None,
            )
        # Rule 7: Do not blindly route to an arbitrary platform midpoint of ways/polygons
        return (
            None,
            ExcludedMember(
                member_id=member.pk,
                osm_type=member.member_type,
                osm_id=member.member_ref,
                role=role_verbatim,
                reason="arbitrary_platform_midpoint",
                tags=tags,
            ),
        )

    # 6. Any other unhandled members
    reason = f"unsupported_member_role_{role_verbatim}" if role_verbatim else "unsupported_member"
    return (
        None,
        ExcludedMember(
            member_id=member.pk,
            osm_type=member.member_type,
            osm_id=member.member_ref,
            role=role_verbatim,
            reason=reason,
            tags=tags,
        ),
    )


def extract_station_access_candidates(
    members: list[OSMRelationMember],
) -> tuple[list[AccessCandidate], list[ExcludedMember]]:
    """
    Extract eligible access candidates and excluded members for a station relation.
    Prioritizes explicit pedestrian entrances (subway_entrance, entrance=*) over platforms.
    """
    raw_candidates: list[AccessCandidate] = []
    excluded: list[ExcludedMember] = []

    for m in members:
        cand, exc = classify_station_member(m)
        if cand is not None:
            raw_candidates.append(cand)
        if exc is not None:
            excluded.append(exc)

    has_explicit_entrances = any(
        c.candidate_type in ("subway_entrance", "entrance") for c in raw_candidates
    )

    eligible_candidates: list[AccessCandidate] = []
    for c in raw_candidates:
        if has_explicit_entrances and c.candidate_type == "platform":
            excluded.append(
                ExcludedMember(
                    member_id=c.member_id,
                    osm_type=c.osm_type,
                    osm_id=c.osm_id,
                    role=c.role,
                    reason="subsumed_by_explicit_entrances",
                    tags=c.tags,
                )
            )
        else:
            eligible_candidates.append(c)

    return eligible_candidates, excluded


@dataclass
class _RoutingTarget:
    kind: str  # "standalone" or "station_candidate"
    coord: tuple[float, float]
    feature: OSMFeature | None = None
    station: LogicalTransitDestination | None = None
    candidate: AccessCandidate | None = None


def _geodetic_distance_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """
    Approximate geodetic distance between two WGS 84 coordinates using the
    Haversine formula. Used only for snap-distance estimation.
    """
    r = 6_371_000.0  # Earth mean radius in metres
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _apply_access_policy(
    features: list[OSMFeature],
    access_policy: str,
) -> list[OSMFeature]:
    """
    Filter features by access policy using the Python-level access_level property.
    """
    if access_policy == ACCESS_POLICY_ALL:
        return features

    if access_policy == ACCESS_POLICY_PUBLIC:
        return [f for f in features if f.access_level in _PUBLIC_ACCESS_LEVELS]

    if access_policy == ACCESS_POLICY_EXCLUDE_PRIVATE:
        return [f for f in features if f.access_level not in _PRIVATE_ACCESS_LEVELS]

    raise ValueError(
        f"Unknown access_policy {access_policy!r}. "
        f"Valid values: {sorted(VALID_ACCESS_POLICIES)}"
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def analyze_accessibility(
    origin: tuple[float, float],
    thresholds_minutes: list[int] | None = None,
    categories: list[str] | None = None,
    access_policy: str = ACCESS_POLICY_ALL,
    max_features: int = 500,
    max_snap_metres: float = MAX_ACCEPTABLE_SNAP_METRES,
    base_url: str | None = None,
    timeout: float = 30.0,
    aggregate_transit: bool = True,
) -> AccessibilityResult:
    """
    Calculate pedestrian travel times from *origin* to all eligible OSM features.

    Parameters
    ----------
    origin:
        ``(longitude, latitude)`` of the analysis origin in WGS 84 (EPSG:4326).
    thresholds_minutes:
        Walking-time bands in minutes.  Cumulative reachability is computed for
        each threshold (e.g. [5, 10, 15] means <= 5 min, <= 10 min, <= 15 min).
        Default: ``[5, 10, 15]``.  Must be non-empty and sorted ascending.
    categories:
        Optional list of ``OSMFeature.Category`` values to restrict analysis.
        ``None`` includes all categories.
    access_policy:
        How to handle features with restricted access:
        - ``"all"``             → include all features regardless of access tags.
        - ``"public"``          → include only public/permissive/unspecified.
        - ``"exclude_private"`` → exclude private/customers/restricted features.
    max_features:
        Maximum number of OSM features to include.
    max_snap_metres:
        Snap distance threshold in metres.
    base_url:
        Override the Valhalla base URL.
    timeout:
        HTTP timeout in seconds for each Valhalla matrix request.
    aggregate_transit:
        When True (default), aggregates ``public_transport=stop_area`` relations
        into single logical transit destinations, routing to their best eligible
        pedestrian access candidates and preventing member station inflation.

    Returns
    -------
    AccessibilityResult
    """
    # --- Validate inputs ---
    if thresholds_minutes is None:
        thresholds_minutes = [5, 10, 15]
    if not thresholds_minutes:
        raise ValueError("thresholds_minutes must not be empty")
    thresholds_minutes = sorted(thresholds_minutes)

    if access_policy not in VALID_ACCESS_POLICIES:
        raise ValueError(
            f"Invalid access_policy {access_policy!r}. "
            f"Valid values: {sorted(VALID_ACCESS_POLICIES)}"
        )

    origin_lon, origin_lat = origin
    _validate_coordinate(origin_lon, origin_lat, "origin")

    analysis_timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    warnings: list[str] = []
    limitations: list[str] = []

    # --- Query OSM features ---
    qs = OSMFeature.objects.all()
    if categories:
        valid_cats = {c.value for c in OSMFeature.Category}
        invalid = set(categories) - valid_cats
        if invalid:
            raise ValueError(
                f"Unknown categories: {invalid}. Valid: {sorted(valid_cats)}"
            )
        qs = qs.filter(category__in=categories)

    features_qs = list(qs[: max_features + 1])

    if len(features_qs) > max_features:
        warnings.append(
            f"Feature set was truncated to {max_features} features. "
            f"Results may not represent all facilities in the study area. "
            f"Increase --limit or narrow --category to see all results."
        )
        features_qs = features_qs[:max_features]

    # Apply access policy (Python-level filtering)
    features_qs = _apply_access_policy(features_qs, access_policy)

    # --- Determine source batch ---
    source_batch_id: int | None = None
    if features_qs:
        try:
            latest = (
                OSMFeature.objects
                .filter(pk__in=[f.pk for f in features_qs])
                .order_by("-source_batch__retrieved_at")
                .select_related("source_batch")
                .first()
            )
            if latest and latest.source_batch_id:
                source_batch_id = latest.source_batch_id
        except Exception:
            pass

    max_threshold_s = max(thresholds_minutes) * 60.0

    if not aggregate_transit:
        # -------------------------------------------------------------------
        # Legacy / Unaggregated Mode: evaluate raw OSM elements independently
        # -------------------------------------------------------------------
        routable: list[tuple[OSMFeature, tuple[float, float]]] = []
        invalid_candidates: list[FeatureAccessResult] = []

        for feat in features_qs:
            cand = _routing_candidate(feat)
            if cand is None:
                geom_type = feat.geometry.geom_type if feat.geometry else "None"
                invalid_candidates.append(
                    FeatureAccessResult(
                        osm_feature_id=feat.pk,
                        osm_type=feat.osm_type,
                        osm_id=feat.osm_id,
                        name=feat.name or "",
                        category=feat.category,
                        feature_class=feat.feature_class,
                        access_level=feat.access_level,
                        routing_candidate=None,
                        geometry_type=geom_type,
                        duration_seconds=None,
                        distance_metres=None,
                        status=ReachabilityStatus.INVALID_CANDIDATE,
                        snap_warning=False,
                        snap_distance_metres=None,
                    )
                )
            else:
                routable.append((feat, cand))

        if invalid_candidates:
            limitations.append(
                f"{len(invalid_candidates)} candidate facility(ies) had invalid, "
                f"empty, or unsupported geometries and were classified as invalid_candidate."
            )

        all_evaluated: list[FeatureAccessResult] = list(invalid_candidates)

        for batch_start in range(0, len(routable), MATRIX_BATCH_SIZE):
            batch = routable[batch_start : batch_start + MATRIX_BATCH_SIZE]
            destinations = [cand for _, cand in batch]

            try:
                matrix = pedestrian_matrix(
                    origins=[origin],
                    destinations=destinations,
                    base_url=base_url,
                    timeout=timeout,
                )
                durations_row = matrix.durations_seconds[0]
                distances_row = matrix.distances_metres[0]

                raw_targets = matrix.raw.get("targets", [])
                raw_cells = (
                    matrix.raw
                    .get("sources_to_targets", [[]])[0]
                    if isinstance(matrix.raw.get("sources_to_targets"), list)
                    else []
                )

                for j, (feat, cand) in enumerate(batch):
                    dur = durations_row[j] if j < len(durations_row) else None
                    dist = distances_row[j] if j < len(distances_row) else None

                    snapped_lon: float | None = None
                    snapped_lat: float | None = None

                    if j < len(raw_targets) and isinstance(raw_targets[j], dict):
                        t = raw_targets[j]
                        if "lon" in t and "lat" in t:
                            snapped_lon = float(t["lon"])
                            snapped_lat = float(t["lat"])
                    elif j < len(raw_cells) and isinstance(raw_cells[j], dict):
                        cell = raw_cells[j]
                        if "to_lon" in cell and "to_lat" in cell:
                            snapped_lon = float(cell["to_lon"])
                            snapped_lat = float(cell["to_lat"])

                    snap_dist: float | None = None
                    if snapped_lon is not None and snapped_lat is not None:
                        snap_dist = _geodetic_distance_m(
                            cand[0], cand[1], snapped_lon, snapped_lat
                        )

                    snap_warning = snap_dist is not None and snap_dist > max_snap_metres

                    if dur is not None:
                        if dur <= max_threshold_s:
                            status = ReachabilityStatus.REACHABLE_WITHIN_THRESHOLD
                        else:
                            status = ReachabilityStatus.BEYOND_MAX_THRESHOLD
                    else:
                        if snapped_lon is None and snapped_lat is None:
                            status = ReachabilityStatus.UNSNAPPABLE
                        elif snap_warning:
                            status = ReachabilityStatus.UNSNAPPABLE
                        else:
                            status = ReachabilityStatus.UNROUTABLE

                    all_evaluated.append(
                        FeatureAccessResult(
                            osm_feature_id=feat.pk,
                            osm_type=feat.osm_type,
                            osm_id=feat.osm_id,
                            name=feat.name or "",
                            category=feat.category,
                            feature_class=feat.feature_class,
                            access_level=feat.access_level,
                            routing_candidate=cand,
                            geometry_type=feat.geometry.geom_type if feat.geometry else "UNKNOWN",
                            duration_seconds=dur,
                            distance_metres=dist,
                            status=status,
                            snap_warning=snap_warning,
                            snap_distance_metres=snap_dist,
                        )
                    )

            except ValhallaError as exc:
                warnings.append(
                    f"Valhalla matrix request failed for batch starting at index "
                    f"{batch_start}: {exc}. Affected features ({len(batch)}) are marked unroutable."
                )
                for feat, cand in batch:
                    all_evaluated.append(
                        FeatureAccessResult(
                            osm_feature_id=feat.pk,
                            osm_type=feat.osm_type,
                            osm_id=feat.osm_id,
                            name=feat.name or "",
                            category=feat.category,
                            feature_class=feat.feature_class,
                            access_level=feat.access_level,
                            routing_candidate=cand,
                            geometry_type=feat.geometry.geom_type if feat.geometry else "UNKNOWN",
                            duration_seconds=None,
                            distance_metres=None,
                            status=ReachabilityStatus.UNROUTABLE,
                            snap_warning=False,
                            snap_distance_metres=None,
                        )
                    )

        total_candidates = len(features_qs)
        logical_stations: list[LogicalTransitDestination] = []

        has_transit = any(
            f.category == OSMFeature.Category.TRANSIT for f in all_evaluated
        )
        if has_transit:
            warnings.append(
                "TRANSIT NOTE: Transit results are raw OSM mapped elements "
                "(nodes, ways, or relations). They are NOT clustered or "
                "deduplicated by physical station or stop. Separate station "
                "entrances, lifts, and platforms do not represent independent stations."
            )

    else:
        # -------------------------------------------------------------------
        # Logical Transit Destination Aggregation Mode
        # -------------------------------------------------------------------
        # 1. Identify stop_area relations in the feature set
        stop_area_relations = [
            f
            for f in features_qs
            if f.osm_type == OSMFeature.OSMType.RELATION
            and f.tags.get("public_transport") in ("stop_area", "stop_area_group")
        ]

        # 2. Fetch all relation members
        members_qs = (
            OSMRelationMember.objects.filter(relation__in=stop_area_relations)
            .select_related("member_feature")
            .order_by("relation_id", "sequence")
        )
        members_by_rel: dict[int, list[OSMRelationMember]] = {}
        for m in members_qs:
            members_by_rel.setdefault(m.relation_id, []).append(m)

        # 3. Identify all member feature IDs and element keys to exclude from standalone
        aggregated_member_feature_ids: set[int] = set()
        aggregated_member_elements: set[tuple[str, int]] = set()
        for m in members_qs:
            if m.member_feature_id:
                aggregated_member_feature_ids.add(m.member_feature_id)
            aggregated_member_elements.add((m.member_type, m.member_ref))

        relation_pks = {r.pk for r in stop_area_relations}

        # 4. Filter standalone features (exclude relation parents and all relation members)
        standalone_features = [
            f
            for f in features_qs
            if f.pk not in relation_pks
            and f.pk not in aggregated_member_feature_ids
            and (f.osm_type, f.osm_id) not in aggregated_member_elements
        ]

        # 5. Build logical transit destinations
        logical_stations = []
        for rel in stop_area_relations:
            rel_members = members_by_rel.get(rel.pk, [])
            candidates, excluded = extract_station_access_candidates(rel_members)

            # Resolve station name: relation name -> centroid name -> fallback
            st_name = rel.name or rel.tags.get("name", "")
            if not st_name:
                for m in rel_members:
                    if m.member_feature and m.member_feature.name:
                        st_name = m.member_feature.name
                        break
                    elif m.member_tags.get("name"):
                        st_name = m.member_tags["name"]
                        break
            if not st_name:
                st_name = f"Station relation/{rel.osm_id}"

            station = LogicalTransitDestination(
                relation_osm_id=rel.osm_id,
                relation_feature_id=rel.pk,
                name=st_name,
                category=rel.category,
                feature_class=rel.feature_class,
                tags=rel.tags,
                access_candidates=candidates,
                excluded_members=excluded,
                best_candidate=None,
                min_duration_seconds=None,
                min_distance_metres=None,
                status=(
                    ReachabilityStatus.INVALID_CANDIDATE
                    if not candidates
                    else ReachabilityStatus.UNROUTABLE
                ),
                diagnostic_status=(
                    "no_eligible_access_candidates"
                    if not candidates
                    else "ok"
                ),
            )
            logical_stations.append(station)

        # 6. Prepare candidates and invalid entries
        standalone_routable: list[tuple[OSMFeature, tuple[float, float]]] = []
        invalid_candidates = []

        for feat in standalone_features:
            cand = _routing_candidate(feat)
            if cand is None:
                geom_type = feat.geometry.geom_type if feat.geometry else "None"
                invalid_candidates.append(
                    FeatureAccessResult(
                        osm_feature_id=feat.pk,
                        osm_type=feat.osm_type,
                        osm_id=feat.osm_id,
                        name=feat.name or "",
                        category=feat.category,
                        feature_class=feat.feature_class,
                        access_level=feat.access_level,
                        routing_candidate=None,
                        geometry_type=geom_type,
                        duration_seconds=None,
                        distance_metres=None,
                        status=ReachabilityStatus.INVALID_CANDIDATE,
                        snap_warning=False,
                        snap_distance_metres=None,
                    )
                )
            else:
                standalone_routable.append((feat, cand))

        for station in logical_stations:
            if not station.access_candidates:
                invalid_candidates.append(
                    FeatureAccessResult(
                        osm_feature_id=station.relation_feature_id or 0,
                        osm_type="relation",
                        osm_id=station.relation_osm_id,
                        name=station.name,
                        category=station.category,
                        feature_class=station.feature_class,
                        access_level=interpret_access(station.tags),
                        routing_candidate=None,
                        geometry_type="Relation",
                        duration_seconds=None,
                        distance_metres=None,
                        status=ReachabilityStatus.INVALID_CANDIDATE,
                        snap_warning=False,
                        snap_distance_metres=None,
                    )
                )

        if invalid_candidates:
            limitations.append(
                f"{len(invalid_candidates)} candidate facility(ies) had invalid, "
                f"empty, or unsupported geometries (or no eligible pedestrian access points) "
                f"and were classified as invalid_candidate."
            )

        # 7. Collect all routing targets (standalone + station access points)
        targets: list[_RoutingTarget] = []
        for feat, cand in standalone_routable:
            targets.append(_RoutingTarget(kind="standalone", coord=cand, feature=feat))
        for st in logical_stations:
            for ac in st.access_candidates:
                targets.append(
                    _RoutingTarget(
                        kind="station_candidate",
                        coord=ac.coordinate,
                        station=st,
                        candidate=ac,
                    )
                )

        # 8. Batch matrix requests across all routing targets
        routed_standalone: list[FeatureAccessResult] = []

        for batch_start in range(0, len(targets), MATRIX_BATCH_SIZE):
            batch = targets[batch_start : batch_start + MATRIX_BATCH_SIZE]
            destinations = [t.coord for t in batch]

            try:
                matrix = pedestrian_matrix(
                    origins=[origin],
                    destinations=destinations,
                    base_url=base_url,
                    timeout=timeout,
                )
                durations_row = matrix.durations_seconds[0]
                distances_row = matrix.distances_metres[0]

                raw_targets = matrix.raw.get("targets", [])
                raw_cells = (
                    matrix.raw
                    .get("sources_to_targets", [[]])[0]
                    if isinstance(matrix.raw.get("sources_to_targets"), list)
                    else []
                )

                for j, target in enumerate(batch):
                    dur = durations_row[j] if j < len(durations_row) else None
                    dist = distances_row[j] if j < len(distances_row) else None

                    snapped_lon: float | None = None
                    snapped_lat: float | None = None

                    if j < len(raw_targets) and isinstance(raw_targets[j], dict):
                        t = raw_targets[j]
                        if "lon" in t and "lat" in t:
                            snapped_lon = float(t["lon"])
                            snapped_lat = float(t["lat"])
                    elif j < len(raw_cells) and isinstance(raw_cells[j], dict):
                        cell = raw_cells[j]
                        if "to_lon" in cell and "to_lat" in cell:
                            snapped_lon = float(cell["to_lon"])
                            snapped_lat = float(cell["to_lat"])

                    snap_dist: float | None = None
                    if snapped_lon is not None and snapped_lat is not None:
                        snap_dist = _geodetic_distance_m(
                            target.coord[0], target.coord[1], snapped_lon, snapped_lat
                        )

                    snap_warning = snap_dist is not None and snap_dist > max_snap_metres

                    if dur is not None:
                        if dur <= max_threshold_s:
                            status = ReachabilityStatus.REACHABLE_WITHIN_THRESHOLD
                        else:
                            status = ReachabilityStatus.BEYOND_MAX_THRESHOLD
                    else:
                        if snapped_lon is None and snapped_lat is None:
                            status = ReachabilityStatus.UNSNAPPABLE
                        elif snap_warning:
                            status = ReachabilityStatus.UNSNAPPABLE
                        else:
                            status = ReachabilityStatus.UNROUTABLE

                    if target.kind == "standalone":
                        assert target.feature is not None
                        feat = target.feature
                        routed_standalone.append(
                            FeatureAccessResult(
                                osm_feature_id=feat.pk,
                                osm_type=feat.osm_type,
                                osm_id=feat.osm_id,
                                name=feat.name or "",
                                category=feat.category,
                                feature_class=feat.feature_class,
                                access_level=feat.access_level,
                                routing_candidate=target.coord,
                                geometry_type=(
                                    feat.geometry.geom_type
                                    if feat.geometry
                                    else "UNKNOWN"
                                ),
                                duration_seconds=dur,
                                distance_metres=dist,
                                status=status,
                                snap_warning=snap_warning,
                                snap_distance_metres=snap_dist,
                            )
                        )
                    elif target.kind == "station_candidate":
                        assert target.candidate is not None
                        cand_item = target.candidate
                        cand_item.duration_seconds = dur
                        cand_item.distance_metres = dist
                        cand_item.snap_distance_metres = snap_dist
                        cand_item.snap_warning = snap_warning

            except ValhallaError as exc:
                warnings.append(
                    f"Valhalla matrix request failed for batch starting at index "
                    f"{batch_start}: {exc}. Affected destinations ({len(batch)}) are marked unroutable."
                )
                for target in batch:
                    if target.kind == "standalone":
                        assert target.feature is not None
                        feat = target.feature
                        routed_standalone.append(
                            FeatureAccessResult(
                                osm_feature_id=feat.pk,
                                osm_type=feat.osm_type,
                                osm_id=feat.osm_id,
                                name=feat.name or "",
                                category=feat.category,
                                feature_class=feat.feature_class,
                                access_level=feat.access_level,
                                routing_candidate=target.coord,
                                geometry_type=(
                                    feat.geometry.geom_type
                                    if feat.geometry
                                    else "UNKNOWN"
                                ),
                                duration_seconds=None,
                                distance_metres=None,
                                status=ReachabilityStatus.UNROUTABLE,
                                snap_warning=False,
                                snap_distance_metres=None,
                            )
                        )
                    elif target.kind == "station_candidate":
                        assert target.candidate is not None
                        cand_item = target.candidate
                        cand_item.duration_seconds = None
                        cand_item.distance_metres = None

        # 9. Aggregate results for logical stations (select closest entrance)
        station_results: list[FeatureAccessResult] = []

        for station in logical_stations:
            if not station.access_candidates:
                continue

            routed_cands = [
                c for c in station.access_candidates if c.duration_seconds is not None
            ]
            if routed_cands:
                # Minimum walking time across all legitimate pedestrian entrances
                best = min(
                    routed_cands,
                    key=lambda c: (
                        c.duration_seconds if c.duration_seconds is not None else float("inf"),
                        c.distance_metres if c.distance_metres is not None else 0.0,
                        c.name,
                    ),
                )
                station.best_candidate = best
                station.min_duration_seconds = best.duration_seconds
                station.min_distance_metres = best.distance_metres
                station.diagnostic_status = "ok"
                if best.duration_seconds is not None and best.duration_seconds <= max_threshold_s:
                    station.status = ReachabilityStatus.REACHABLE_WITHIN_THRESHOLD
                else:
                    station.status = ReachabilityStatus.BEYOND_MAX_THRESHOLD

                station_results.append(
                    FeatureAccessResult(
                        osm_feature_id=station.relation_feature_id or 0,
                        osm_type="relation",
                        osm_id=station.relation_osm_id,
                        name=station.name,
                        category=station.category,
                        feature_class=station.feature_class,
                        access_level=interpret_access(station.tags),
                        routing_candidate=best.coordinate,
                        geometry_type="Point",
                        duration_seconds=station.min_duration_seconds,
                        distance_metres=station.min_distance_metres,
                        status=station.status,
                        snap_warning=best.snap_warning,
                        snap_distance_metres=best.snap_distance_metres,
                    )
                )
            else:
                all_unsnappable = all(
                    (c.snap_distance_metres is None or c.snap_warning)
                    for c in station.access_candidates
                )
                status = (
                    ReachabilityStatus.UNSNAPPABLE
                    if all_unsnappable
                    else ReachabilityStatus.UNROUTABLE
                )
                station.status = status
                station.diagnostic_status = (
                    "unsnappable" if all_unsnappable else "unroutable"
                )
                station_results.append(
                    FeatureAccessResult(
                        osm_feature_id=station.relation_feature_id or 0,
                        osm_type="relation",
                        osm_id=station.relation_osm_id,
                        name=station.name,
                        category=station.category,
                        feature_class=station.feature_class,
                        access_level=interpret_access(station.tags),
                        routing_candidate=(
                            station.access_candidates[0].coordinate
                            if station.access_candidates
                            else None
                        ),
                        geometry_type="Point",
                        duration_seconds=None,
                        distance_metres=None,
                        status=status,
                        snap_warning=False,
                        snap_distance_metres=None,
                    )
                )

        all_evaluated = (
            list(invalid_candidates)
            + list(routed_standalone)
            + list(station_results)
        )
        total_candidates = len(standalone_features) + len(logical_stations)

        if logical_stations:
            warnings.append(
                f"TRANSIT AGGREGATION: {len(logical_stations)} stop-area relation(s) "
                f"aggregated into logical stations. Minimum walking time calculated across "
                f"verified pedestrian entrances. Member stops and station centroids are not "
                f"double-counted as independent facilities."
            )

        standalone_transit_count = sum(
            1
            for f in all_evaluated
            if f.category == OSMFeature.Category.TRANSIT and f.osm_type != "relation"
        )
        if standalone_transit_count > 0:
            warnings.append(
                f"TRANSIT NOTE: {standalone_transit_count} standalone transit feature(s) "
                f"not belonging to any stop_area relation were evaluated independently."
            )

    # --- Build Cumulative Threshold Bands ---
    bands = [
        ThresholdBand(
            threshold_minutes=t,
            features=[],
            counts_by_category={c.value: 0 for c in OSMFeature.Category},
        )
        for t in thresholds_minutes
    ]

    beyond_max_threshold: list[FeatureAccessResult] = []
    unroutable: list[FeatureAccessResult] = []
    unsnappable: list[FeatureAccessResult] = []

    for f_res in all_evaluated:
        if f_res.status == ReachabilityStatus.INVALID_CANDIDATE:
            continue

        dur = f_res.duration_seconds
        if dur is not None:
            # Check cumulative inclusion for each threshold band
            matched_any = False
            for i, band in enumerate(bands):
                if dur <= band.threshold_minutes * 60.0:
                    band.features.append(f_res)
                    cat = f_res.category
                    band.counts_by_category[cat] = (
                        band.counts_by_category.get(cat, 0) + 1
                    )
                    matched_any = True
            if not matched_any:
                beyond_max_threshold.append(f_res)
        elif f_res.status == ReachabilityStatus.UNSNAPPABLE:
            unsnappable.append(f_res)
        else:
            unroutable.append(f_res)

    # Sort band features by duration ascending
    for band in bands:
        band.features.sort(key=lambda r: (r.duration_seconds or 0, r.name))

    beyond_max_threshold.sort(key=lambda r: (r.duration_seconds or 0, r.name))
    unroutable.sort(key=lambda r: r.name)
    unsnappable.sort(key=lambda r: r.name)
    invalid_candidates.sort(key=lambda r: r.name)

    # Diagnostic counts
    successfully_routed = sum(
        1 for f in all_evaluated if f.duration_seconds is not None
    )
    reachable_within_thresh = sum(
        1 for f in all_evaluated if f.status == ReachabilityStatus.REACHABLE_WITHIN_THRESHOLD
    )

    # Limitations
    limitations.append(
        "Cumulative threshold semantics: <=5min, <=10min, and <=15min represent "
        "cumulative accessibility counts. A facility reachable in 4 minutes is included "
        "in all three thresholds."
    )
    limitations.append(
        "Valhalla /sources_to_targets returns null for both unsnappable points and "
        "disconnected components. To independently test graph edge snapping without routing, "
        "a separate Valhalla /locate query is required."
    )
    limitations.append(
        "Routing candidates for polygon features use ST_PointOnSurface, an interior "
        "representative point, not an official mapped entrance."
    )
    limitations.append(
        "Routing candidates for LineString features use the arc-length midpoint at 50%."
    )
    limitations.append(
        "The current Noida study area uses a temporary rectangular pilot boundary, "
        "not an official administrative municipality boundary."
    )

    # Sort all_evaluated deterministically: status order, then duration (None last), then name
    status_order = {
        ReachabilityStatus.REACHABLE_WITHIN_THRESHOLD: 1,
        ReachabilityStatus.BEYOND_MAX_THRESHOLD: 2,
        ReachabilityStatus.UNROUTABLE: 3,
        ReachabilityStatus.UNSNAPPABLE: 4,
        ReachabilityStatus.INVALID_CANDIDATE: 5,
    }
    all_evaluated.sort(
        key=lambda r: (
            status_order.get(r.status, 9),
            r.duration_seconds if r.duration_seconds is not None else float("inf"),
            r.name,
            r.osm_id,
        )
    )

    return AccessibilityResult(
        origin=origin,
        analysis_timestamp=analysis_timestamp,
        routing_engine="valhalla",
        travel_profile="pedestrian",
        thresholds_minutes=thresholds_minutes,
        source_batch_id=source_batch_id,
        bands=bands,
        features=all_evaluated,
        total_candidates=total_candidates,
        successfully_routed_count=successfully_routed,
        reachable_within_threshold_count=reachable_within_thresh,
        beyond_max_threshold=beyond_max_threshold,
        unroutable=unroutable,
        unsnappable=unsnappable,
        invalid_candidates=invalid_candidates,
        warnings=warnings,
        limitations=limitations,
        logical_transit_destinations=logical_stations,
    )
