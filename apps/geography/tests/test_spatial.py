"""Focused PostGIS-backed tests for the spatial query engine and nearby_features command."""

import json
from io import StringIO

from django.contrib.gis.geos import LineString, Point, Polygon
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from apps.geography.models import OSMFeature
from apps.geography.spatial import (
    NearbyFeatureResult,
    SpatialQueryError,
    count_features_within_radius,
    find_features_within_radius,
    find_nearest_by_category,
    find_nearest_features,
)


class SpatialQueryEngineTests(TestCase):
    """Test suite for PostGIS-backed spatial query functions."""

    def setUp(self):
        self.origin_lon = 77.3700
        self.origin_lat = 28.6200

        # Feature 1: Point ~100m North (Parks)
        self.feat_near_point = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=101,
            feature_class="leisure",
            category=OSMFeature.Category.PARKS,
            name="Near Point Park",
            geometry=Point(77.3700, 28.6209, srid=4326),
            tags={"leisure": "park", "access": "yes"},
        )

        # Feature 2: LineString ~200m East (Transit)
        self.feat_line = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.WAY,
            osm_id=102,
            feature_class="highway",
            category=OSMFeature.Category.TRANSIT,
            name="Transit Bus Route",
            geometry=LineString(
                ((77.3720, 28.6190), (77.3720, 28.6210)),
                srid=4326,
            ),
            tags={"highway": "service"},
        )

        # Feature 3: Polygon ~300m North-East (Education)
        self.feat_polygon = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.WAY,
            osm_id=103,
            feature_class="amenity",
            category=OSMFeature.Category.EDUCATION,
            name="Community College Campus",
            geometry=Polygon(
                (
                    (77.3725, 28.6225),
                    (77.3745, 28.6225),
                    (77.3745, 28.6245),
                    (77.3725, 28.6245),
                    (77.3725, 28.6225),
                ),
                srid=4326,
            ),
            tags={"amenity": "college"},
        )

        # Feature 4: Point ~600m South (Healthcare, private access)
        self.feat_private_clinic = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=104,
            feature_class="amenity",
            category=OSMFeature.Category.HEALTHCARE,
            name="Private Diagnostic Center",
            geometry=Point(77.3700, 28.6146, srid=4326),
            tags={"amenity": "clinic", "access": "private"},
        )

        # Feature 5: Point ~2500m Far North (Civic)
        self.feat_far = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=105,
            feature_class="amenity",
            category=OSMFeature.Category.CIVIC,
            name="District Courthouse",
            geometry=Point(77.3700, 28.6425, srid=4326),
            tags={"amenity": "courthouse"},
        )

        # Features 6 & 7: Exactly equal distance points for deterministic ordering
        # Co-located at ~400m West
        self.feat_tie_1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=200,
            feature_class="leisure",
            category=OSMFeature.Category.PARKS,
            name="Pocket Garden B",
            geometry=Point(77.3659, 28.6200, srid=4326),
            tags={"leisure": "garden"},
        )
        self.feat_tie_2 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=150,
            feature_class="leisure",
            category=OSMFeature.Category.PARKS,
            name="Pocket Garden A",
            geometry=Point(77.3659, 28.6200, srid=4326),
            tags={"leisure": "garden"},
        )

    # 1. Nearest feature ordering
    def test_find_nearest_features_ordering(self):
        results = find_nearest_features(
            lon=self.origin_lon,
            lat=self.origin_lat,
            limit=10,
        )
        self.assertEqual(len(results), 7)
        # Verify distance is monotonically non-decreasing
        distances = [r.distance_m for r in results]
        self.assertEqual(distances, sorted(distances))
        # Nearest must be Feature 101 (~100m)
        self.assertEqual(results[0].osm_id, 101)
        self.assertEqual(results[0].geometry_type, "Point")

    # 2. Radius filtering
    def test_find_features_within_radius(self):
        # 500m radius should include 101 (~100m), 102 (~195m), 103 (~380m), 150 & 200 (~400m)
        # Excludes 104 (~600m) and 105 (~2500m)
        results = find_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=500,
        )
        osm_ids = [r.osm_id for r in results]
        self.assertIn(101, osm_ids)
        self.assertIn(102, osm_ids)
        self.assertIn(103, osm_ids)
        self.assertIn(150, osm_ids)
        self.assertIn(200, osm_ids)
        self.assertNotIn(104, osm_ids)
        self.assertNotIn(105, osm_ids)
        for r in results:
            self.assertLessEqual(r.distance_m, 500.0)

    # 3. Category filtering
    def test_category_filtering(self):
        results = find_nearest_features(
            lon=self.origin_lon,
            lat=self.origin_lat,
            category="education",
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].osm_id, 103)
        self.assertEqual(results[0].category, "education")

    # 4. Correct metre-based distance calculations
    def test_metre_based_distances(self):
        results = find_nearest_features(
            lon=self.origin_lon,
            lat=self.origin_lat,
            limit=1,
        )
        # 0.0009 degrees latitude offset at equator is ~100.02 metres
        near = results[0]
        self.assertAlmostEqual(near.distance_m, 100.0, delta=5.0)
        self.assertGreater(near.distance_m, 95.0)
        self.assertLess(near.distance_m, 105.0)

    # 5. Point, 6. Polygon, 7. LineString geometries
    def test_various_geometry_types(self):
        results = find_nearest_features(
            lon=self.origin_lon,
            lat=self.origin_lat,
            limit=10,
        )
        types = {r.geometry_type for r in results}
        self.assertIn("Point", types)
        self.assertIn("LineString", types)
        self.assertIn("Polygon", types)

    # 8. NULL geometry exclusion
    def test_null_geometry_exclusion(self):
        # Verify that the spatial query engine explicitly enforces
        # "geometry IS NOT NULL" in the SQL where clause.
        from apps.geography.spatial import _base_queryset, _validated_origin
        origin = _validated_origin(self.origin_lon, self.origin_lat)
        qs = _base_queryset(origin)
        self.assertIn('"geography_osmfeature"."geometry" IS NOT NULL', str(qs.query))

        # Also verify radius base queryset contains the constraint
        qs_radius = _base_queryset(origin, radius_m=500.0)
        self.assertIn('"geography_osmfeature"."geometry" IS NOT NULL', str(qs_radius.query))

    # 9. Invalid coordinates validation
    def test_invalid_coordinates(self):
        invalid_cases = [
            (200.0, 28.0),   # Longitude out of range
            (-190.0, 28.0),
            (77.0, 95.0),    # Latitude out of range
            (77.0, -95.0),
            (float("nan"), 28.0),
            (77.0, float("inf")),
            ("invalid", 28.0),
        ]
        for lon, lat in invalid_cases:
            with self.subTest(lon=lon, lat=lat):
                with self.assertRaises(SpatialQueryError):
                    find_nearest_features(lon=lon, lat=lat)

    # 10. Invalid radii and limits validation
    def test_invalid_radii_and_limits(self):
        with self.assertRaises(SpatialQueryError):
            find_features_within_radius(lon=77.0, lat=28.0, radius_m=-10)
        with self.assertRaises(SpatialQueryError):
            find_features_within_radius(lon=77.0, lat=28.0, radius_m=0)
        with self.assertRaises(SpatialQueryError):
            find_features_within_radius(lon=77.0, lat=28.0, radius_m=float("nan"))
        with self.assertRaises(SpatialQueryError):
            find_nearest_features(lon=77.0, lat=28.0, limit=0)
        with self.assertRaises(SpatialQueryError):
            find_nearest_features(lon=77.0, lat=28.0, limit=-5)

    # 11. Empty result sets
    def test_empty_result_sets(self):
        # Querying an isolated radius where no features exist
        results = find_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=10.0,  # Nearest feature is ~100m away
        )
        self.assertEqual(results, [])

    # 12. Equal-distance deterministic ordering
    def test_deterministic_tie_breaking(self):
        # Features 150 and 200 are at identical coordinates and distances
        results = find_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=500,
        )
        tie_results = [r for r in results if r.osm_id in (150, 200)]
        self.assertEqual(len(tie_results), 2)
        # Equal distance
        self.assertAlmostEqual(tie_results[0].distance_m, tie_results[1].distance_m, places=4)
        # Deterministic tie-breaker: osm_id 150 must come before 200
        self.assertEqual(tie_results[0].osm_id, 150)
        self.assertEqual(tie_results[1].osm_id, 200)

    # 13. Count features within radius
    def test_count_features_within_radius(self):
        counts = count_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=500,
        )
        # In 500m: 101, 150, 200 (parks) = 3; 102 (transit) = 1; 103 (education) = 1
        self.assertEqual(counts["parks"], 3)
        self.assertEqual(counts["transit"], 1)
        self.assertEqual(counts["education"], 1)
        self.assertEqual(counts["healthcare"], 0)
        self.assertEqual(counts["civic"], 0)

        # Filtered by category
        single_count = count_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=500,
            category="parks",
        )
        self.assertEqual(single_count, {"parks": 3})

    # 14. Find nearest by category
    def test_find_nearest_by_category(self):
        by_cat = find_nearest_by_category(
            lon=self.origin_lon,
            lat=self.origin_lat,
        )
        self.assertEqual(len(by_cat["parks"]), 1)
        self.assertEqual(by_cat["parks"][0].osm_id, 101)

        self.assertEqual(len(by_cat["transit"]), 1)
        self.assertEqual(by_cat["transit"][0].osm_id, 102)

        self.assertEqual(len(by_cat["education"]), 1)
        self.assertEqual(by_cat["education"][0].osm_id, 103)

        self.assertEqual(len(by_cat["healthcare"]), 1)
        self.assertEqual(by_cat["healthcare"][0].osm_id, 104)

        self.assertEqual(len(by_cat["civic"]), 1)
        self.assertEqual(by_cat["civic"][0].osm_id, 105)

        self.assertEqual(len(by_cat["other"]), 0)

    # 15. Access filtering and preserving unspecified access
    def test_access_filtering(self):
        # 1. Feature 104 is explicit access=private
        # With default include_unspecified_access=True:
        all_results = find_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=1000,
        )
        self.assertEqual(len(all_results), 6)  # 101, 102, 103, 104, 150, 200

        # Filter for public: includes explicit public (101) + unspecified (102, 103, 150, 200)
        public_results = find_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=1000,
            access="public",
            include_unspecified_access=True,
        )
        public_ids = [r.osm_id for r in public_results]
        self.assertIn(101, public_ids)
        self.assertNotIn(104, public_ids)  # 104 is private, excluded

        # Explicitly exclude unspecified: only 101 has access=yes
        strictly_public = find_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=1000,
            access="public",
            include_unspecified_access=False,
        )
        self.assertEqual([r.osm_id for r in strictly_public], [101])

        # Filter for private only
        private_results = find_features_within_radius(
            lon=self.origin_lon,
            lat=self.origin_lat,
            radius_m=1000,
            access="private",
            include_unspecified_access=False,
        )
        self.assertEqual([r.osm_id for r in private_results], [104])


class NearbyFeaturesCommandTests(TestCase):
    """Test suite for the nearby_features management command."""

    def setUp(self):
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=501,
            feature_class="leisure",
            category=OSMFeature.Category.PARKS,
            name="Central Sector Park",
            geometry=Point(77.3710, 28.6210, srid=4326),
            tags={"leisure": "park"},
        )

    def test_command_text_output(self):
        out = StringIO()
        call_command(
            "nearby_features",
            "--lon",
            "77.3700",
            "--lat",
            "28.6200",
            "--radius-m",
            "500",
            stdout=out,
        )
        output = out.getvalue()
        self.assertIn("GEOPULSE NEARBY FACILITIES REPORT", output)
        self.assertIn("Central Sector Park", output)
        self.assertIn("parks", output)
        self.assertIn("straight-line geodetic distances", output)

    def test_command_json_output(self):
        out = StringIO()
        call_command(
            "nearby_features",
            "--lon",
            "77.3700",
            "--lat",
            "28.6200",
            "--radius-m",
            "500",
            "--json",
            stdout=out,
        )
        data = json.loads(out.getvalue())
        self.assertEqual(data["origin"]["lon"], 77.37)
        self.assertEqual(data["origin"]["lat"], 28.62)
        self.assertEqual(data["radius_m"], 500.0)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["features"][0]["name"], "Central Sector Park")
        self.assertIn("distance_m", data["features"][0])

    def test_command_invalid_coordinates_raises_command_error(self):
        with self.assertRaises(CommandError):
            call_command(
                "nearby_features",
                "--lon",
                "250.0",
                "--lat",
                "28.6200",
            )
