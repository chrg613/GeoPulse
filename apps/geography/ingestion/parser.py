"""Parser and geometry reconstructor for Overpass API responses."""

import logging
import math
from dataclasses import dataclass, field
from typing import Any

from django.contrib.gis.geos import (
    GEOSGeometry,
    LinearRing,
    LineString,
    MultiPolygon,
    Point,
    Polygon,
)

from apps.geography.ingestion.classifier import classify_tags, extract_feature_name
from apps.geography.ingestion.constants import (
    AREA_IMPLYING_KEYS,
    LINEAR_KEYS_BY_DEFAULT,
)
from apps.geography.ingestion.exceptions import OverpassResponseInvalidError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkippedElement:
    """Record of an unparseable or rejected OSM element with structured reason."""

    osm_type: str
    osm_id: int
    reason: str
    tags: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "osm_type": self.osm_type,
            "osm_id": self.osm_id,
            "reason": self.reason,
            "tags": self.tags,
        }


@dataclass
class ParsedRelationMember:
    """A validated member element of an OSM relation."""

    member_type: str
    member_ref: int
    role: str
    sequence: int
    geometry: GEOSGeometry | None
    member_tags: dict[str, Any]


@dataclass
class ParsedFeature:
    """A fully validated and classified OSM feature ready for persistence."""

    osm_type: str
    osm_id: int
    category: str
    feature_class: str
    name: str
    tags: dict[str, Any]
    geometry: GEOSGeometry | None = None
    members: list[ParsedRelationMember] = field(default_factory=list)


def validate_overpass_payload(data: Any) -> list[dict[str, Any]]:
    """Validate that the parsed JSON payload adheres to the Overpass format.

    Requirements:
    - Root must be a dict.
    - 'elements' key must be present and must be a list.
    - An empty list of elements is valid and accepted.

    Returns:
        list[dict[str, Any]]: The elements list.

    Raises:
        OverpassResponseInvalidError: If root is not a dict, 'elements' is missing,
                                      or 'elements' is not a list.
    """
    if not isinstance(data, dict):
        raise OverpassResponseInvalidError(
            f"Expected JSON root object/dict, got {type(data).__name__}"
        )
    if "elements" not in data:
        raise OverpassResponseInvalidError(
            "Malformed Overpass payload: missing required 'elements' key."
        )
    elements = data["elements"]
    if not isinstance(elements, list):
        raise OverpassResponseInvalidError(
            f"Malformed Overpass payload: 'elements' must be a list, got {type(elements).__name__}."
        )
    return elements


def validate_coordinate(lon: Any, lat: Any) -> tuple[float, float, str | None]:
    """Validate that (lon, lat) is numeric, finite, and within valid WGS84 ranges.

    Returns:
        tuple[float, float, str | None]: (lon_f, lat_f, error_or_None)
    """
    if lon is None or lat is None:
        return 0.0, 0.0, "missing_coordinates"

    try:
        lon_f = float(lon)
        lat_f = float(lat)
    except (ValueError, TypeError):
        return 0.0, 0.0, "non_numeric_coordinates"

    if not (math.isfinite(lon_f) and math.isfinite(lat_f)):
        return 0.0, 0.0, "non_finite_coordinates"

    if not (-180.0 <= lon_f <= 180.0 and -90.0 <= lat_f <= 90.0):
        return 0.0, 0.0, f"coordinates_out_of_bounds: lon={lon_f}, lat={lat_f}"

    return lon_f, lat_f, None


def is_area_way(tags: dict[str, Any], is_closed: bool) -> bool:
    """Determine whether a way represents an area (polygon) or a linestring.

    Based on OpenStreetMap tagging conventions:
    1. If not closed (first != last point), it cannot be an area.
    2. Explicit 'area=yes' forces polygon; 'area=no' forces linestring.
    3. If any area-implying key is present (amenity, leisure, building, etc.)
       and no linear-by-default key overrides it, it is an area.
    """
    if not is_closed:
        return False

    area_val = str(tags.get("area", "")).strip().lower()
    if area_val == "yes":
        return True
    if area_val == "no":
        return False

    # Check for area-implying tags
    has_area_tag = any(
        k in AREA_IMPLYING_KEYS and tags.get(k) and tags.get(k) != "no"
        for k in tags
    )
    # Check for tags that default to linear even when closed (roundabouts, fences, etc.)
    has_linear_override = any(
        k in LINEAR_KEYS_BY_DEFAULT and tags.get(k) and tags.get(k) != "no"
        for k in tags
    )

    if has_area_tag and not has_linear_override:
        return True
    if has_area_tag and has_linear_override:
        # If both are present, e.g. highway=pedestrian + leisure=park,
        # leisure=park implies the area footprint.
        return True

    return False


def _coords_match(
    p1: tuple[float, float], p2: tuple[float, float], tol: float = 1e-7
) -> bool:
    """Check if two (lon, lat) coordinate tuples are within tolerance."""
    return math.isclose(p1[0], p2[0], abs_tol=tol) and math.isclose(
        p1[1], p2[1], abs_tol=tol
    )


def assemble_rings(
    segments: list[list[tuple[float, float]]],
) -> tuple[list[list[tuple[float, float]]], str | None]:
    """Assemble a list of linestring coordinate sequences into closed rings.

    Handles single closed ways as well as segmented ways that chain together.
    Returns:
        tuple[list[rings], error_message_or_None]
    """
    if not segments:
        return [], "no_segments_provided"

    closed_rings: list[list[tuple[float, float]]] = []
    open_chains: list[list[tuple[float, float]]] = []

    for seg in segments:
        if len(seg) < 2:
            continue
        if _coords_match(seg[0], seg[-1]) and len(seg) >= 4:
            closed_rings.append(seg)
        else:
            open_chains.append(list(seg))

    # Stitch open chains together
    while open_chains:
        current = open_chains.pop(0)
        extended = True
        while extended and not _coords_match(current[0], current[-1]):
            extended = False
            for i, other in enumerate(open_chains):
                # Try matching current end with other start
                if _coords_match(current[-1], other[0]):
                    current.extend(other[1:])
                    open_chains.pop(i)
                    extended = True
                    break
                # Try matching current end with other end (reverse other)
                elif _coords_match(current[-1], other[-1]):
                    current.extend(reversed(other[:-1]))
                    open_chains.pop(i)
                    extended = True
                    break
                # Try matching current start with other end
                elif _coords_match(current[0], other[-1]):
                    current = other[:-1] + current
                    open_chains.pop(i)
                    extended = True
                    break
                # Try matching current start with other start (reverse other)
                elif _coords_match(current[0], other[0]):
                    current = list(reversed(other[1:])) + current
                    open_chains.pop(i)
                    extended = True
                    break

        if _coords_match(current[0], current[-1]) and len(current) >= 4:
            # Ensure exact endpoint equality
            current[-1] = current[0]
            closed_rings.append(current)
        else:
            return [], "unclosed_ring_in_segments"

    return closed_rings, None


def parse_node(
    element: dict[str, Any],
) -> tuple[GEOSGeometry | None, str | None]:
    """Reconstruct a Point geometry from an OSM node element."""
    lon_f, lat_f, err = validate_coordinate(
        element.get("lon"), element.get("lat")
    )
    if err:
        return None, f"node_{err}"

    geom = Point(lon_f, lat_f, srid=4326)
    if not geom.valid:
        return None, f"invalid_point_geometry: {geom.valid_reason}"

    return geom, None


def parse_way(
    element: dict[str, Any], tags: dict[str, Any]
) -> tuple[GEOSGeometry | None, str | None]:
    """Reconstruct a Polygon or LineString geometry from an OSM way with 'geometry' coordinates."""
    geom_list = element.get("geometry")
    if not isinstance(geom_list, list) or not geom_list:
        return None, "way_missing_geometry_coordinates"

    pts: list[tuple[float, float]] = []
    for pt in geom_list:
        if not isinstance(pt, dict) or "lat" not in pt or "lon" not in pt:
            return None, "way_contains_malformed_coordinate_dict"
        lon_f, lat_f, err = validate_coordinate(pt.get("lon"), pt.get("lat"))
        if err:
            return None, f"way_coordinate_error: {err}"
        pts.append((lon_f, lat_f))

    if len(pts) < 2:
        return None, f"way_has_fewer_than_2_points: {len(pts)}"

    is_closed = _coords_match(pts[0], pts[-1])
    is_area = is_area_way(tags, is_closed)

    if is_area:
        if len(pts) < 4:
            return None, f"area_way_fewer_than_4_points: {len(pts)}"
        # Force exact match on first and last coordinates
        pts[-1] = pts[0]
        # Verify at least 3 distinct points
        distinct_points = len(set(pts[:-1]))
        if distinct_points < 3:
            return (
                None,
                f"degenerate_area_way_fewer_than_3_distinct_points: {distinct_points}",
            )

        try:
            ring = LinearRing(pts, srid=4326)
            if not ring.valid:
                return None, f"invalid_way_ring_topology: {ring.valid_reason}"
            poly = Polygon(ring, srid=4326)
        except Exception as exc:
            return None, f"polygon_construction_error: {exc}"

        if not poly.valid:
            repaired = poly.buffer(0)
            if not repaired.valid or repaired.empty:
                return None, f"invalid_polygon_geometry: {poly.valid_reason}"
            if repaired.geom_type not in ("Polygon", "MultiPolygon"):
                return (
                    None,
                    f"geometry_repair_unsupported_type_{repaired.geom_type}",
                )
            return repaired, None
        return poly, None
    else:
        try:
            ls = LineString(pts, srid=4326)
        except Exception as exc:
            return None, f"linestring_construction_error: {exc}"

        if not ls.valid:
            return None, f"invalid_linestring_geometry: {ls.valid_reason}"
        return ls, None


def parse_member_geometry(
    member: dict[str, Any], mtype: str, member_tags: dict[str, Any]
) -> tuple[GEOSGeometry | None, str | None]:
    """Reconstruct geometry for a relation member if supplied by Overpass.

    Nodes: reconstructed if 'lat' and 'lon' are present.
    Ways: reconstructed if 'geometry' list of points is present.
    Relations: always None (shallow nested relations).
    """
    if mtype == "node":
        lat = member.get("lat")
        lon = member.get("lon")
        if lat is not None and lon is not None:
            lon_f, lat_f, err = validate_coordinate(lon, lat)
            if not err:
                try:
                    pt = Point(lon_f, lat_f, srid=4326)
                    if pt.valid:
                        return pt, None
                except Exception:
                    pass
        return None, None

    if mtype == "way":
        geom_list = member.get("geometry")
        if isinstance(geom_list, list) and len(geom_list) >= 2:
            pts: list[tuple[float, float]] = []
            valid = True
            for pt_data in geom_list:
                if isinstance(pt_data, dict) and "lat" in pt_data and "lon" in pt_data:
                    lon_f, lat_f, err = validate_coordinate(
                        pt_data.get("lon"), pt_data.get("lat")
                    )
                    if not err:
                        pts.append((lon_f, lat_f))
                    else:
                        valid = False
                        break
                else:
                    valid = False
                    break

            if valid and len(pts) >= 2:
                is_closed = _coords_match(pts[0], pts[-1])
                is_area = is_area_way(member_tags, is_closed)
                if is_area and len(pts) >= 4 and len(set(pts[:-1])) >= 3:
                    pts[-1] = pts[0]
                    try:
                        ring = LinearRing(pts, srid=4326)
                        if ring.valid:
                            poly = Polygon(ring, srid=4326)
                            if poly.valid:
                                return poly, None
                            repaired = poly.buffer(0)
                            if repaired.valid and not repaired.empty:
                                return repaired, None
                    except Exception:
                        pass
                try:
                    ls = LineString(pts, srid=4326)
                    if ls.valid:
                        return ls, None
                except Exception:
                    pass
        return None, None

    return None, None


def parse_public_transport_relation(
    element: dict[str, Any], tags: dict[str, Any]
) -> tuple[list[ParsedRelationMember], str | None]:
    """Parse relation members for type=public_transport or stop_area/stop_area_group relations.

    Returns:
        tuple[list[ParsedRelationMember], error_string_or_None]
    """
    if "members" not in element:
        return [], "relation_missing_members"
    members = element.get("members")
    if not isinstance(members, list):
        return [], "relation_members_must_be_list"

    parsed_members: list[ParsedRelationMember] = []
    for seq, member in enumerate(members):
        if not isinstance(member, dict):
            return [], f"relation_member_at_index_{seq}_not_a_dict"

        mtype_raw = member.get("type")
        mref = member.get("ref")
        if not mtype_raw or mref is None:
            return [], f"relation_member_at_index_{seq}_missing_type_or_ref"

        mtype = str(mtype_raw).strip().lower()
        if mtype not in {"node", "way", "relation"}:
            return [], f"relation_member_at_index_{seq}_unsupported_type_{mtype}"

        try:
            mref_int = int(mref)
        except (ValueError, TypeError):
            return [], f"relation_member_at_index_{seq}_non_integer_ref_{mref}"

        # CRITICAL: Preserve the original role string exactly, including blank roles.
        # Do not use .strip().lower() on the stored role. Preserve "", capitalization
        # and whitespace exactly as received.
        role = (
            str(member.get("role", ""))
            if "role" in member and member.get("role") is not None
            else ""
        )

        member_tags = member.get("tags")
        if not isinstance(member_tags, dict):
            member_tags = {}

        geom, _ = parse_member_geometry(member, mtype, member_tags)

        parsed_members.append(
            ParsedRelationMember(
                member_type=mtype,
                member_ref=mref_int,
                role=role,
                sequence=seq,
                geometry=geom,
                member_tags=member_tags,
            )
        )

    return parsed_members, None


def parse_relation(
    element: dict[str, Any], tags: dict[str, Any]
) -> tuple[GEOSGeometry | None, str | None]:
    """Reconstruct a Polygon or MultiPolygon from an OSM multipolygon relation."""
    rel_type = str(tags.get("type", "")).strip().lower()
    public_transport = str(tags.get("public_transport", "")).strip().lower()

    if rel_type == "public_transport" or public_transport in {
        "stop_area",
        "stop_area_group",
    }:
        _, err = parse_public_transport_relation(element, tags)
        return None, err

    if rel_type not in {"multipolygon", "boundary"}:
        return None, f"unsupported_relation_type: {rel_type or 'missing'}"

    members = element.get("members")
    if not isinstance(members, list) or not members:
        return None, "relation_missing_members"

    outer_segments: list[list[tuple[float, float]]] = []
    inner_segments: list[list[tuple[float, float]]] = []

    for member in members:
        if not isinstance(member, dict):
            continue
        mtype = str(member.get("type", "")).strip().lower()
        if mtype != "way":
            # Non-way members (e.g. admin centres, labels) do not form polygon rings
            continue

        role = str(member.get("role", "")).strip().lower()
        if role not in {"outer", "inner", ""}:
            return (
                None,
                f"unsupported_member_role: '{role}' on way {member.get('ref')}",
            )

        geom_list = member.get("geometry")
        if not isinstance(geom_list, list) or not geom_list:
            return (
                None,
                f"relation_member_way_{member.get('ref')}_missing_geometry",
            )

        pts: list[tuple[float, float]] = []
        for pt in geom_list:
            if not isinstance(pt, dict) or "lat" not in pt or "lon" not in pt:
                return (
                    None,
                    f"relation_member_way_{member.get('ref')}_contains_invalid_point",
                )
            lon_f, lat_f, err = validate_coordinate(
                pt.get("lon"), pt.get("lat")
            )
            if err:
                return (
                    None,
                    f"relation_member_way_{member.get('ref')}_coordinate_error: {err}",
                )
            pts.append((lon_f, lat_f))

        if len(pts) < 2:
            return (
                None,
                f"relation_member_way_{member.get('ref')}_has_fewer_than_2_points",
            )

        if role == "inner":
            inner_segments.append(pts)
        else:
            outer_segments.append(pts)

    if not outer_segments:
        return None, "multipolygon_missing_outer_members"

    outer_rings, err_outer = assemble_rings(outer_segments)
    if err_outer or not outer_rings:
        return None, f"multipolygon_outer_ring_assembly_failed: {err_outer}"

    inner_rings: list[list[tuple[float, float]]] = []
    if inner_segments:
        assembled_inners, err_inner = assemble_rings(inner_segments)
        if err_inner:
            return None, f"multipolygon_inner_ring_assembly_failed: {err_inner}"
        inner_rings = assembled_inners

    # Topology validation for outer rings
    outer_poly_candidates: list[dict[str, Any]] = []
    for idx, outer_pts in enumerate(outer_rings):
        if len(outer_pts) < 4:
            return None, f"multipolygon_outer_ring_{idx}_fewer_than_4_points"
        if len(set(outer_pts[:-1])) < 3:
            return (
                None,
                f"multipolygon_outer_ring_{idx}_degenerate_fewer_than_3_distinct_points",
            )
        try:
            ext_ring = LinearRing(outer_pts, srid=4326)
            if not ext_ring.valid:
                return (
                    None,
                    f"multipolygon_outer_ring_{idx}_invalid_topology: {ext_ring.valid_reason}",
                )
            poly = Polygon(ext_ring, srid=4326)
            if not poly.valid:
                return (
                    None,
                    f"multipolygon_outer_polygon_{idx}_invalid: {poly.valid_reason}",
                )
            outer_poly_candidates.append(
                {"poly": poly, "ext_ring": ext_ring, "inners": []}
            )
        except Exception as exc:
            return None, f"multipolygon_outer_ring_{idx}_construction_error: {exc}"

    # Topology validation for inner rings
    inner_ring_objs: list[LinearRing] = []
    for idx, inner_pts in enumerate(inner_rings):
        if len(inner_pts) < 4:
            return None, f"multipolygon_inner_ring_{idx}_fewer_than_4_points"
        if len(set(inner_pts[:-1])) < 3:
            return (
                None,
                f"multipolygon_inner_ring_{idx}_degenerate_fewer_than_3_distinct_points",
            )
        try:
            in_ring = LinearRing(inner_pts, srid=4326)
            if not in_ring.valid:
                return (
                    None,
                    f"multipolygon_inner_ring_{idx}_invalid_topology: {in_ring.valid_reason}",
                )
            inner_ring_objs.append(in_ring)
        except Exception as exc:
            return None, f"multipolygon_inner_ring_{idx}_construction_error: {exc}"

    # Inner ring containment assignment — NEVER silently discard an unmatched inner ring!
    for in_idx, in_ring in enumerate(inner_ring_objs):
        sample_pt = Point(in_ring[0][0], in_ring[0][1], srid=4326)
        matched = False
        for o_candidate in outer_poly_candidates:
            if o_candidate["poly"].contains(sample_pt) or o_candidate[
                "poly"
            ].covers(sample_pt):
                o_candidate["inners"].append(in_ring)
                matched = True
                break
        if not matched:
            return (
                None,
                f"multipolygon_unmatched_inner_ring_{in_idx}: inner ring is not contained within any outer ring",
            )

    # Build final polygons
    sub_polygons: list[Polygon] = []
    try:
        for o_candidate in outer_poly_candidates:
            sub_poly = Polygon(
                o_candidate["ext_ring"], *o_candidate["inners"], srid=4326
            )
            if not sub_poly.valid:
                repaired = sub_poly.buffer(0)
                if not repaired.valid or repaired.empty:
                    return (
                        None,
                        f"invalid_polygon_geometry: {sub_poly.valid_reason}",
                    )
                if repaired.geom_type == "Polygon":
                    sub_polygons.append(repaired)
                elif repaired.geom_type == "MultiPolygon":
                    sub_polygons.extend(repaired)
                else:
                    return (
                        None,
                        f"geometry_repair_unsupported_type_{repaired.geom_type}",
                    )
            else:
                sub_polygons.append(sub_poly)

        if len(sub_polygons) == 1:
            return sub_polygons[0], None
        else:
            mp = MultiPolygon(sub_polygons, srid=4326)
            if not mp.valid:
                repaired = mp.buffer(0)
                if (
                    not repaired.valid
                    or repaired.empty
                    or repaired.geom_type not in ("Polygon", "MultiPolygon")
                ):
                    return None, f"invalid_multipolygon: {mp.valid_reason}"
                return repaired, None
            return mp, None

    except Exception as exc:
        return None, f"relation_geometry_assembly_exception: {exc}"


def parse_overpass_elements(
    elements: list[dict[str, Any]],
) -> tuple[list[ParsedFeature], list[SkippedElement]]:
    """Parse raw elements from an Overpass JSON response.

    Returns:
        tuple[list[ParsedFeature], list[SkippedElement]]
    """
    parsed: list[ParsedFeature] = []
    skipped: list[SkippedElement] = []
    seen_identities: set[tuple[str, int]] = set()

    for elem in elements:
        try:
            if not isinstance(elem, dict):
                skipped.append(
                    SkippedElement(
                        osm_type="unknown",
                        osm_id=0,
                        reason="element_not_a_dict",
                        tags={},
                    )
                )
                continue

            osm_type = str(elem.get("type", "")).strip().lower()
            osm_id = elem.get("id")

            if not osm_type or osm_id is None:
                skipped.append(
                    SkippedElement(
                        osm_type=osm_type or "unknown",
                        osm_id=0,
                        reason="missing_type_or_id",
                        tags={},
                    )
                )
                continue

            try:
                osm_id_int = int(osm_id)
            except (ValueError, TypeError):
                skipped.append(
                    SkippedElement(
                        osm_type=osm_type,
                        osm_id=0,
                        reason=f"non_integer_osm_id: {osm_id}",
                        tags={},
                    )
                )
                continue

            raw_tags = elem.get("tags")
            if not isinstance(raw_tags, dict):
                raw_tags = {}

            # Handle duplicate OSM identities within the same payload safely
            identity = (osm_type, osm_id_int)
            if identity in seen_identities:
                skipped.append(
                    SkippedElement(
                        osm_type=osm_type,
                        osm_id=osm_id_int,
                        reason="duplicate_osm_identity_in_payload",
                        tags=raw_tags,
                    )
                )
                continue
            seen_identities.add(identity)

            geom: GEOSGeometry | None = None
            error: str | None = None
            members: list[ParsedRelationMember] = []
            rel_type: str = ""
            public_transport: str = ""

            if osm_type == "node":
                geom, error = parse_node(elem)
            elif osm_type == "way":
                geom, error = parse_way(elem, raw_tags)
            elif osm_type == "relation":
                rel_type = str(raw_tags.get("type", "")).strip().lower()
                public_transport = (
                    str(raw_tags.get("public_transport", "")).strip().lower()
                )
                if rel_type == "public_transport" or public_transport in {
                    "stop_area",
                    "stop_area_group",
                }:
                    members, error = parse_public_transport_relation(
                        elem, raw_tags
                    )
                    geom = None
                else:
                    geom, error = parse_relation(elem, raw_tags)
            else:
                error = f"unknown_osm_type: {osm_type}"

            is_pt_relation = osm_type == "relation" and (
                rel_type == "public_transport"
                or public_transport in {"stop_area", "stop_area_group"}
            )

            if error or (geom is None and not is_pt_relation):
                skipped.append(
                    SkippedElement(
                        osm_type=osm_type,
                        osm_id=osm_id_int,
                        reason=error or "geometry_is_none",
                        tags=raw_tags,
                    )
                )
                continue

            category, feature_class = classify_tags(raw_tags)
            name = extract_feature_name(raw_tags)

            parsed.append(
                ParsedFeature(
                    osm_type=osm_type,
                    osm_id=osm_id_int,
                    category=category,
                    feature_class=feature_class,
                    name=name,
                    tags=raw_tags,
                    geometry=geom,
                    members=members,
                )
            )

        except Exception as exc:
            logger.exception(
                "Unexpected error while parsing OSM element: %s", exc
            )
            skipped.append(
                SkippedElement(
                    osm_type=str(elem.get("type", "unknown"))
                    if isinstance(elem, dict)
                    else "unknown",
                    osm_id=int(elem.get("id"))
                    if isinstance(elem, dict)
                    and str(elem.get("id", "")).isdigit()
                    else 0,
                    reason=f"unexpected_parser_error: {exc}",
                    tags=elem.get("tags")
                    if isinstance(elem, dict)
                    and isinstance(elem.get("tags"), dict)
                    else {},
                )
            )

    return parsed, skipped
