"""Tests for OSM element parsing and geometry reconstruction."""

import json
from pathlib import Path

from django.test import TestCase

from apps.geography.ingestion.exceptions import OverpassResponseInvalidError
from apps.geography.ingestion.parser import (
    is_area_way,
    parse_node,
    parse_overpass_elements,
    parse_relation,
    parse_way,
    validate_coordinate,
    validate_overpass_payload,
)
from apps.geography.models import OSMFeature

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class OSMParserTests(TestCase):
    def test_validate_coordinate(self):
        # Valid coordinate
        lon, lat, err = validate_coordinate(77.32, 28.57)
        self.assertIsNone(err)
        self.assertEqual(lon, 77.32)
        self.assertEqual(lat, 28.57)

        # Missing values
        _, _, err = validate_coordinate(None, 28.57)
        self.assertEqual(err, "missing_coordinates")
        _, _, err = validate_coordinate(77.32, None)
        self.assertEqual(err, "missing_coordinates")

        # Non-numeric
        _, _, err = validate_coordinate("not_a_number", 28.57)
        self.assertEqual(err, "non_numeric_coordinates")

        # Non-finite (NaN, inf)
        _, _, err = validate_coordinate(float("nan"), 28.57)
        self.assertEqual(err, "non_finite_coordinates")
        _, _, err = validate_coordinate(77.32, float("inf"))
        self.assertEqual(err, "non_finite_coordinates")
        _, _, err = validate_coordinate(-float("inf"), 28.57)
        self.assertEqual(err, "non_finite_coordinates")

        # Out of bounds
        _, _, err = validate_coordinate(185.0, 28.57)
        self.assertIn("coordinates_out_of_bounds", err)
        _, _, err = validate_coordinate(77.32, -95.0)
        self.assertIn("coordinates_out_of_bounds", err)

    def test_validate_overpass_payload(self):
        # Valid dictionary with elements list
        elements = validate_overpass_payload({"elements": [{"id": 1}]})
        self.assertEqual(len(elements), 1)

        # Valid empty elements list
        elements = validate_overpass_payload({"elements": []})
        self.assertEqual(len(elements), 0)

        # Root not a dict
        with self.assertRaises(OverpassResponseInvalidError):
            validate_overpass_payload(["not", "a", "dict"])

        # Missing elements key
        with self.assertRaises(OverpassResponseInvalidError) as ctx:
            validate_overpass_payload({"version": 0.6})
        self.assertIn("missing required 'elements'", str(ctx.exception))

        # elements not a list
        with self.assertRaises(OverpassResponseInvalidError) as ctx:
            validate_overpass_payload({"elements": "not_a_list"})
        self.assertIn("'elements' must be a list", str(ctx.exception))

    def test_parse_node_valid(self):
        element = {"type": "node", "id": 101, "lat": 28.57, "lon": 77.32}
        geom, err = parse_node(element)
        self.assertIsNone(err)
        self.assertIsNotNone(geom)
        self.assertEqual(geom.geom_type, "Point")
        self.assertEqual(geom.srid, 4326)
        # Verify GEOS (x, y) = (lon, lat)
        self.assertAlmostEqual(geom.x, 77.32)
        self.assertAlmostEqual(geom.y, 28.57)

    def test_parse_node_out_of_bounds_and_missing(self):
        # Missing coordinates
        geom, err = parse_node({"type": "node", "id": 102})
        self.assertIsNone(geom)
        self.assertEqual(err, "node_missing_coordinates")

        # Latitude out of bounds
        geom, err = parse_node(
            {"type": "node", "id": 103, "lat": 95.0, "lon": 77.32}
        )
        self.assertIsNone(geom)
        self.assertIn("out_of_bounds", err)

        # Non-numeric coordinate
        geom, err = parse_node(
            {"type": "node", "id": 104, "lat": "invalid", "lon": 77.32}
        )
        self.assertIsNone(geom)
        self.assertEqual(err, "node_non_numeric_coordinates")

        # Non-finite coordinate
        geom, err = parse_node(
            {"type": "node", "id": 105, "lat": float("nan"), "lon": 77.32}
        )
        self.assertIsNone(geom)
        self.assertEqual(err, "node_non_finite_coordinates")

    def test_area_way_distinction(self):
        # Closed way with leisure=park -> Area
        self.assertTrue(is_area_way({"leisure": "park"}, is_closed=True))
        # Closed way with amenity=school -> Area
        self.assertTrue(is_area_way({"amenity": "school"}, is_closed=True))
        # Closed way with building=yes -> Area
        self.assertTrue(is_area_way({"building": "yes"}, is_closed=True))
        # Closed way with highway=primary (roundabout) -> Linear by default
        self.assertFalse(is_area_way({"highway": "primary"}, is_closed=True))
        # Closed way with highway=pedestrian and explicit area=yes -> Area
        self.assertTrue(
            is_area_way(
                {"highway": "pedestrian", "area": "yes"}, is_closed=True
            )
        )
        # Closed way with leisure=park but explicit area=no -> Linear
        self.assertFalse(
            is_area_way({"leisure": "park", "area": "no"}, is_closed=True)
        )
        # Open way (first != last) -> Cannot be an area
        self.assertFalse(is_area_way({"leisure": "park"}, is_closed=False))

    def test_parse_closed_way_as_polygon(self):
        element = {
            "type": "way",
            "id": 201,
            "geometry": [
                {"lat": 28.50, "lon": 77.30},
                {"lat": 28.51, "lon": 77.30},
                {"lat": 28.51, "lon": 77.31},
                {"lat": 28.50, "lon": 77.31},
                {"lat": 28.50, "lon": 77.30},
            ],
        }
        tags = {"leisure": "park", "name": "Sector Park"}
        geom, err = parse_way(element, tags)
        self.assertIsNone(err)
        self.assertIsNotNone(geom)
        self.assertEqual(geom.geom_type, "Polygon")
        self.assertEqual(geom.srid, 4326)
        self.assertTrue(geom.valid)

    def test_parse_open_way_as_linestring(self):
        element = {
            "type": "way",
            "id": 202,
            "geometry": [
                {"lat": 28.50, "lon": 77.30},
                {"lat": 28.51, "lon": 77.31},
            ],
        }
        tags = {"highway": "footway"}
        geom, err = parse_way(element, tags)
        self.assertIsNone(err)
        self.assertIsNotNone(geom)
        self.assertEqual(geom.geom_type, "LineString")
        self.assertEqual(geom.srid, 4326)

    def test_parse_closed_roundabout_way_as_linestring(self):
        element = {
            "type": "way",
            "id": 203,
            "geometry": [
                {"lat": 28.50, "lon": 77.30},
                {"lat": 28.51, "lon": 77.30},
                {"lat": 28.51, "lon": 77.31},
                {"lat": 28.50, "lon": 77.30},
            ],
        }
        tags = {"highway": "primary", "junction": "roundabout"}
        geom, err = parse_way(element, tags)
        self.assertIsNone(err)
        self.assertIsNotNone(geom)
        self.assertEqual(geom.geom_type, "LineString")

    def test_parse_way_malformed(self):
        # Fewer than 2 points
        elem1 = {
            "type": "way",
            "id": 204,
            "geometry": [{"lat": 28.5, "lon": 77.3}],
        }
        geom, err = parse_way(elem1, {"highway": "footway"})
        self.assertIsNone(geom)
        self.assertIn("fewer_than_2_points", err)

        # Missing geometry array
        elem2 = {"type": "way", "id": 205}
        geom, err = parse_way(elem2, {"highway": "footway"})
        self.assertIsNone(geom)
        self.assertEqual(err, "way_missing_geometry_coordinates")

        # Way with non-finite coordinate
        elem3 = {
            "type": "way",
            "id": 206,
            "geometry": [
                {"lat": 28.5, "lon": 77.3},
                {"lat": float("inf"), "lon": 77.31},
            ],
        }
        geom, err = parse_way(elem3, {"highway": "footway"})
        self.assertIsNone(geom)
        self.assertIn("non_finite_coordinates", err)

    def test_parse_nodes_fixture(self):
        data = json.loads((FIXTURES_DIR / "overpass_nodes.json").read_text())
        parsed, skipped = parse_overpass_elements(data["elements"])

        # 6 valid nodes, 1 invalid node (id=1007 missing coordinates)
        self.assertEqual(len(parsed), 6)
        self.assertEqual(len(skipped), 1)

        self.assertEqual(skipped[0].osm_id, 1007)
        self.assertEqual(skipped[0].reason, "node_missing_coordinates")

        # Check hospital node
        hospital = next(f for f in parsed if f.osm_id == 1001)
        self.assertEqual(hospital.category, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(hospital.name, "Noida Community Hospital")
        self.assertEqual(hospital.geometry.geom_type, "Point")

    def test_parse_ways_fixture(self):
        data = json.loads((FIXTURES_DIR / "overpass_ways.json").read_text())
        parsed, skipped = parse_overpass_elements(data["elements"])

        # 4 valid ways (2 parks/schools as Polygon, 1 roundabout as LineString, 1 footway as LineString)
        # 2 malformed ways (fewer than 2 points / degenerate)
        self.assertEqual(len(parsed), 4)
        self.assertEqual(len(skipped), 2)

        poly_features = [
            f for f in parsed if f.geometry.geom_type == "Polygon"
        ]
        line_features = [
            f for f in parsed if f.geometry.geom_type == "LineString"
        ]
        self.assertEqual(len(poly_features), 2)
        self.assertEqual(len(line_features), 2)

    def test_parse_relations_fixture(self):
        data = json.loads(
            (FIXTURES_DIR / "overpass_relations.json").read_text()
        )
        parsed, skipped = parse_overpass_elements(data["elements"])

        # 3001: Multipolygon with hole -> Polygon with 1 interior ring
        # 3002: Multipolygon stitched from 2 outer ways -> Polygon
        # 3003: Member missing geometry -> skipped
        # 3004: Unclosed ring gap -> skipped
        # 3005: Unsupported type=route -> skipped
        self.assertEqual(len(parsed), 2)
        self.assertEqual(len(skipped), 3)

        rel3001 = next(f for f in parsed if f.osm_id == 3001)
        self.assertEqual(rel3001.category, OSMFeature.Category.PARKS)
        self.assertEqual(rel3001.geometry.geom_type, "Polygon")
        self.assertEqual(
            len(rel3001.geometry), 2
        )  # 1 exterior + 1 interior ring
        self.assertEqual(
            rel3001.geometry.num_interior_rings, 1
        )  # 1 interior hole

        rel3002 = next(f for f in parsed if f.osm_id == 3002)
        self.assertEqual(rel3002.category, OSMFeature.Category.EDUCATION)
        self.assertEqual(rel3002.geometry.geom_type, "Polygon")

        # Verify structured skip reasons
        skip_reasons = {s.osm_id: s.reason for s in skipped}
        self.assertIn("missing_geometry", skip_reasons[3003])
        self.assertIn("assembly_failed", skip_reasons[3004])
        self.assertIn("unsupported_relation_type", skip_reasons[3005])

    def test_relation_with_unmatched_inner_ring_is_rejected_not_discarded(self):
        # Construct relation where inner ring is far outside the outer ring
        element = {
            "type": "relation",
            "id": 4001,
            "tags": {"type": "multipolygon", "leisure": "park"},
            "members": [
                {
                    "type": "way",
                    "ref": 501,
                    "role": "outer",
                    "geometry": [
                        {"lat": 28.50, "lon": 77.30},
                        {"lat": 28.52, "lon": 77.30},
                        {"lat": 28.52, "lon": 77.32},
                        {"lat": 28.50, "lon": 77.32},
                        {"lat": 28.50, "lon": 77.30},
                    ],
                },
                {
                    "type": "way",
                    "ref": 502,
                    "role": "inner",
                    # Completely outside outer bounds: lat 28.60 > 28.52
                    "geometry": [
                        {"lat": 28.60, "lon": 77.40},
                        {"lat": 28.61, "lon": 77.40},
                        {"lat": 28.61, "lon": 77.41},
                        {"lat": 28.60, "lon": 77.41},
                        {"lat": 28.60, "lon": 77.40},
                    ],
                },
            ],
        }
        geom, err = parse_relation(element, element["tags"])
        self.assertIsNone(geom)
        self.assertIsNotNone(err)
        self.assertIn("unmatched_inner_ring", err)

    def test_relation_with_unsupported_role_is_rejected(self):
        element = {
            "type": "relation",
            "id": 4002,
            "tags": {"type": "multipolygon", "leisure": "park"},
            "members": [
                {
                    "type": "way",
                    "ref": 503,
                    "role": "disputed_boundary",
                    "geometry": [
                        {"lat": 28.50, "lon": 77.30},
                        {"lat": 28.52, "lon": 77.30},
                        {"lat": 28.52, "lon": 77.32},
                        {"lat": 28.50, "lon": 77.32},
                        {"lat": 28.50, "lon": 77.30},
                    ],
                }
            ],
        }
        geom, err = parse_relation(element, element["tags"])
        self.assertIsNone(geom)
        self.assertIn("unsupported_member_role", err)

    def test_duplicate_osm_identities_in_same_payload_handled_safely(self):
        # Two identical nodes with the same osm_type and osm_id in a single payload
        elements = [
            {
                "type": "node",
                "id": 9001,
                "lat": 28.55,
                "lon": 77.35,
                "tags": {"amenity": "hospital", "name": "First Instance"},
            },
            {
                "type": "node",
                "id": 9001,
                "lat": 28.55,
                "lon": 77.35,
                "tags": {"amenity": "hospital", "name": "Second Instance"},
            },
        ]
        parsed, skipped = parse_overpass_elements(elements)
        # Exactly 1 feature parsed, 1 skipped as duplicate
        self.assertEqual(len(parsed), 1)
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0].osm_id, 9001)
        self.assertEqual(
            skipped[0].reason, "duplicate_osm_identity_in_payload"
        )
        self.assertEqual(parsed[0].name, "First Instance")

    def test_malformed_individual_element_does_not_abort_parser(self):
        elements = [
            None,  # Not a dict
            "not_a_dict",
            {"type": "node", "id": "invalid_id"},
            {
                "type": "node",
                "id": 9002,
                "lat": 28.55,
                "lon": 77.35,
                "tags": {"amenity": "clinic"},
            },  # Valid
        ]
        parsed, skipped = parse_overpass_elements(elements)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].osm_id, 9002)
        self.assertEqual(len(skipped), 3)

    def test_parse_public_transport_stop_area_actual_noida_relations(self):
        # Actual Noida stop-area relations from Batch 3 payload
        rel_sec62 = {
            "type": "relation",
            "id": 9679125,
            "tags": {
                "colour": "#4169E1",
                "name": "Noida Sector 62",
                "public_transport": "stop_area",
                "type": "public_transport",
            },
            "members": [
                {"type": "node", "ref": 6539894863, "role": "", "lat": 28.6169878, "lon": 77.3735554},
                {"type": "node", "ref": 4267878882, "role": "stop", "lat": 28.6169878, "lon": 77.3735554},
                {"type": "node", "ref": 5777613716, "role": "stop", "lat": 28.6169878, "lon": 77.3735554},
                {"type": "node", "ref": 13644854431, "role": "", "lat": 28.6171549, "lon": 77.3734062},
                {"type": "node", "ref": 13644854452, "role": "", "lat": 28.6168695, "lon": 77.3734062},
                {"type": "node", "ref": 13644854467, "role": "", "lat": 28.6171549, "lon": 77.3735554},
                {"type": "node", "ref": 13644854457, "role": "", "lat": 28.6168695, "lon": 77.3735554},
            ],
        }
        rel_elec = {
            "type": "relation",
            "id": 9679131,
            "tags": {
                "colour": "#4169E1",
                "name": "Noida Electronic City",
                "public_transport": "stop_area",
                "type": "public_transport",
            },
            "members": [
                {"type": "node", "ref": 6539894868, "role": "", "lat": 28.6277724, "lon": 77.3746654},
                {"type": "node", "ref": 6325711755, "role": "stop", "lat": 28.6277724, "lon": 77.3746654},
                {"type": "node", "ref": 6325711756, "role": "stop", "lat": 28.6277724, "lon": 77.3746654},
                {"type": "node", "ref": 7151095177, "role": "", "lat": 28.6280000, "lon": 77.3748000},
                {"type": "node", "ref": 7151095178, "role": "", "lat": 28.6275000, "lon": 77.3745000},
            ],
        }

        parsed, skipped = parse_overpass_elements([rel_sec62, rel_elec])
        self.assertEqual(len(skipped), 0)
        self.assertEqual(len(parsed), 2)

        feat62 = parsed[0]
        self.assertEqual(feat62.osm_type, "relation")
        self.assertEqual(feat62.osm_id, 9679125)
        self.assertEqual(feat62.category, OSMFeature.Category.TRANSIT)
        self.assertEqual(feat62.feature_class, "public_transport=stop_area")
        self.assertEqual(feat62.name, "Noida Sector 62")
        self.assertIsNone(feat62.geometry)  # Never fabricate station polygons or convex hulls
        self.assertEqual(len(feat62.members), 7)

        # Verify member order and roles verbatim
        self.assertEqual(feat62.members[0].member_ref, 6539894863)
        self.assertEqual(feat62.members[0].role, "")
        self.assertEqual(feat62.members[0].sequence, 0)
        self.assertIsNotNone(feat62.members[0].geometry)
        self.assertEqual(feat62.members[0].geometry.geom_type, "Point")

        self.assertEqual(feat62.members[1].member_ref, 4267878882)
        self.assertEqual(feat62.members[1].role, "stop")
        self.assertEqual(feat62.members[1].sequence, 1)

        feat_elec = parsed[1]
        self.assertEqual(feat_elec.osm_id, 9679131)
        self.assertEqual(len(feat_elec.members), 5)
        self.assertIsNone(feat_elec.geometry)

    def test_parse_relation_blank_and_nonblank_roles_verbatim(self):
        # Ensure role string is preserved verbatim with no stripping or lowercasing
        element = {
            "type": "relation",
            "id": 8801,
            "tags": {"type": "public_transport", "public_transport": "stop_area_group"},
            "members": [
                {"type": "node", "ref": 101, "role": ""},
                {"type": "node", "ref": 102, "role": " Platform 1 "},
                {"type": "way", "ref": 201, "role": "STOP_AREA"},
                {"type": "relation", "ref": 301, "role": "\tentrance\n"},
            ],
        }
        parsed, skipped = parse_overpass_elements([element])
        self.assertEqual(len(skipped), 0)
        self.assertEqual(len(parsed), 1)

        members = parsed[0].members
        self.assertEqual(len(members), 4)
        self.assertEqual(members[0].role, "")
        self.assertEqual(members[1].role, " Platform 1 ")
        self.assertEqual(members[2].role, "STOP_AREA")
        self.assertEqual(members[3].role, "\tentrance\n")

    def test_parse_heterogeneous_member_types_and_way_geometry(self):
        element = {
            "type": "relation",
            "id": 8802,
            "tags": {"type": "public_transport", "public_transport": "stop_area"},
            "members": [
                # 1. Node with coords
                {"type": "node", "ref": 11, "role": "stop", "lat": 28.60, "lon": 77.30},
                # 2. Node without coords (missing geometry, untagged)
                {"type": "node", "ref": 12, "role": "stop"},
                # 3. Way with LineString geometry
                {
                    "type": "way",
                    "ref": 21,
                    "role": "platform",
                    "geometry": [
                        {"lat": 28.60, "lon": 77.30},
                        {"lat": 28.61, "lon": 77.31},
                    ],
                },
                # 4. Way with Polygon geometry (closed + area-implying tags)
                {
                    "type": "way",
                    "ref": 22,
                    "role": "platform",
                    "tags": {"amenity": "shelter"},
                    "geometry": [
                        {"lat": 28.60, "lon": 77.30},
                        {"lat": 28.61, "lon": 77.30},
                        {"lat": 28.61, "lon": 77.31},
                        {"lat": 28.60, "lon": 77.31},
                        {"lat": 28.60, "lon": 77.30},
                    ],
                },
                # 5. Nested relation reference (shallow, no geometry)
                {"type": "relation", "ref": 31, "role": "sub_area"},
            ],
        }
        parsed, skipped = parse_overpass_elements([element])
        self.assertEqual(len(skipped), 0)
        self.assertEqual(len(parsed), 1)

        m = parsed[0].members
        self.assertEqual(len(m), 5)

        # 1. Node point
        self.assertEqual(m[0].member_type, "node")
        self.assertEqual(m[0].geometry.geom_type, "Point")

        # 2. Node missing coords -> geometry is None, does not crash
        self.assertEqual(m[1].member_type, "node")
        self.assertIsNone(m[1].geometry)
        self.assertEqual(m[1].member_tags, {})

        # 3. Way LineString
        self.assertEqual(m[2].member_type, "way")
        self.assertEqual(m[2].geometry.geom_type, "LineString")

        # 4. Way Polygon
        self.assertEqual(m[3].member_type, "way")
        self.assertEqual(m[3].geometry.geom_type, "Polygon")

        # 5. Relation shallow ref
        self.assertEqual(m[4].member_type, "relation")
        self.assertIsNone(m[4].geometry)

    def test_parse_empty_relation(self):
        element = {
            "type": "relation",
            "id": 8803,
            "tags": {"type": "public_transport", "public_transport": "stop_area"},
            "members": [],
        }
        parsed, skipped = parse_overpass_elements([element])
        self.assertEqual(len(skipped), 0)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(len(parsed[0].members), 0)

    def test_parse_malformed_relation_payloads(self):
        # 1. Missing members key
        elem_no_members = {
            "type": "relation",
            "id": 8804,
            "tags": {"type": "public_transport"},
        }
        parsed, skipped = parse_overpass_elements([elem_no_members])
        self.assertEqual(len(parsed), 0)
        self.assertEqual(len(skipped), 1)
        self.assertIn("relation_missing_members", skipped[0].reason)

        # 2. Members is not a list
        elem_members_not_list = {
            "type": "relation",
            "id": 8805,
            "tags": {"type": "public_transport"},
            "members": "invalid_not_list",
        }
        parsed, skipped = parse_overpass_elements([elem_members_not_list])
        self.assertEqual(len(parsed), 0)
        self.assertEqual(len(skipped), 1)
        self.assertIn("relation_members_must_be_list", skipped[0].reason)

        # 3. Member missing ref
        elem_member_no_ref = {
            "type": "relation",
            "id": 8806,
            "tags": {"type": "public_transport"},
            "members": [{"type": "node"}],
        }
        parsed, skipped = parse_overpass_elements([elem_member_no_ref])
        self.assertEqual(len(parsed), 0)
        self.assertEqual(len(skipped), 1)
        self.assertIn("missing_type_or_ref", skipped[0].reason)

        # 4. Member unsupported type
        elem_unsupported_mtype = {
            "type": "relation",
            "id": 8807,
            "tags": {"type": "public_transport"},
            "members": [{"type": "unsupported_unknown", "ref": 999}],
        }
        parsed, skipped = parse_overpass_elements([elem_unsupported_mtype])
        self.assertEqual(len(parsed), 0)
        self.assertEqual(len(skipped), 1)
        self.assertIn("unsupported_type", skipped[0].reason)
