"""Tests for Overpass query generation and bounding box mapping."""

from django.test import TestCase

from apps.geography.ingestion.query import (
    build_overpass_query,
    compute_query_hash,
    get_overpass_bbox_from_geos_extent,
)


class OverpassQueryBuilderTests(TestCase):
    def test_extent_to_overpass_bbox_conversion(self):
        # GEOS extent in EPSG:4326 is (min_lon, min_lat, max_lon, max_lat)
        geos_extent = (77.30, 28.50, 77.40, 28.60)
        # Overpass expects (south, west, north, east) = (min_lat, min_lon, max_lat, max_lon)
        overpass_bbox = get_overpass_bbox_from_geos_extent(geos_extent)
        self.assertEqual(overpass_bbox, (28.50, 77.30, 28.60, 77.40))

    def test_extent_validation_out_of_bounds(self):
        with self.assertRaises(ValueError):
            # Latitude out of bounds
            get_overpass_bbox_from_geos_extent((77.30, -95.0, 77.40, 28.60))

        with self.assertRaises(ValueError):
            # Longitude out of bounds
            get_overpass_bbox_from_geos_extent((185.0, 28.50, 77.40, 28.60))

        with self.assertRaises(ValueError):
            # Inverted latitudes (min > max)
            get_overpass_bbox_from_geos_extent((77.30, 28.70, 77.40, 28.60))

        with self.assertRaises(ValueError):
            # Inverted longitudes (min > max)
            get_overpass_bbox_from_geos_extent((77.50, 28.50, 77.40, 28.60))

    def test_build_overpass_query_deterministic_structure(self):
        bbox = (28.50, 77.30, 28.60, 77.40)
        q1 = build_overpass_query(bbox, timeout_seconds=45.0)
        q2 = build_overpass_query(bbox, timeout_seconds=45.0)

        # Identical inputs yield identical query output
        self.assertEqual(q1, q2)
        self.assertEqual(compute_query_hash(q1), compute_query_hash(q2))

        # Check required Overpass QL structural elements
        self.assertTrue(q1.startswith("[out:json][timeout:45];\n("))
        self.assertTrue(q1.endswith(");\nout geom;"))

        # Verify coordinate ordering in query lines: (min_lat, min_lon, max_lat, max_lon)
        bbox_str = "28.500000,77.300000,28.600000,77.400000"
        self.assertIn(bbox_str, q1)

        # Verify key facility tag categories are present in query
        self.assertIn(
            'nwr["amenity"~"^(hospital|clinic|doctors|pharmacy|dentist|laboratory)$"]',
            q1,
        )
        self.assertIn('nwr["shop"="chemist"]', q1)
        self.assertIn(
            'nwr["amenity"~"^(school|college|university|kindergarten)$"]', q1
        )
        self.assertIn(
            'nwr["leisure"~"^(park|garden|nature_reserve|playground|recreation_ground|pitch|sports_centre|fitness_station)$"]',
            q1,
        )
        self.assertIn('nwr["highway"="bus_stop"]', q1)
        self.assertIn(
            'nwr["public_transport"~"^(station|stop_position|platform|stop_area|stop_area_group)$"]',
            q1,
        )
        self.assertIn('relation["type"="public_transport"]', q1)
        self.assertIn('nwr["amenity"~"^(community_centre|library|post_office|police|fire_station|townhall|courthouse|social_facility)$"]', q1)
