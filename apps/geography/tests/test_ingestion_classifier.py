"""Tests for tag classification, tag normalization, and name extraction."""

from django.test import TestCase

from apps.geography.ingestion.classifier import (
    AccessLevel,
    classify_tags,
    extract_feature_name,
    interpret_access,
)
from apps.geography.models import OSMFeature


class TagClassifierTests(TestCase):
    def test_healthcare_classification(self):
        cat, f_class = classify_tags({"amenity": "hospital", "name": "AIIMS"})
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "amenity=hospital")

        cat, f_class = classify_tags({"healthcare": "clinic"})
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "healthcare=clinic")

    def test_education_classification(self):
        cat, f_class = classify_tags({"amenity": "school", "name": "DPS"})
        self.assertEqual(cat, OSMFeature.Category.EDUCATION)
        self.assertEqual(f_class, "amenity=school")

        cat, f_class = classify_tags({"amenity": "university"})
        self.assertEqual(cat, OSMFeature.Category.EDUCATION)
        self.assertEqual(f_class, "amenity=university")

    def test_parks_classification(self):
        cat, f_class = classify_tags({"leisure": "park", "name": "Central Park"})
        self.assertEqual(cat, OSMFeature.Category.PARKS)
        self.assertEqual(f_class, "leisure=park")

        cat, f_class = classify_tags({"landuse": "recreation_ground"})
        self.assertEqual(cat, OSMFeature.Category.PARKS)
        self.assertEqual(f_class, "landuse=recreation_ground")

    def test_transit_classification(self):
        cat, f_class = classify_tags({"highway": "bus_stop"})
        self.assertEqual(cat, OSMFeature.Category.TRANSIT)
        self.assertEqual(f_class, "highway=bus_stop")

        cat, f_class = classify_tags({"public_transport": "station"})
        self.assertEqual(cat, OSMFeature.Category.TRANSIT)
        self.assertEqual(f_class, "public_transport=station")

        cat, f_class = classify_tags({"railway": "station"})
        self.assertEqual(cat, OSMFeature.Category.TRANSIT)
        self.assertEqual(f_class, "railway=station")

    def test_civic_classification(self):
        cat, f_class = classify_tags({"amenity": "library", "name": "City Library"})
        self.assertEqual(cat, OSMFeature.Category.CIVIC)
        self.assertEqual(f_class, "amenity=library")

        cat, f_class = classify_tags({"office": "government"})
        self.assertEqual(cat, OSMFeature.Category.CIVIC)
        self.assertEqual(f_class, "office=government")

    def test_fallback_other_classification(self):
        cat, f_class = classify_tags({"shop": "supermarket"})
        self.assertEqual(cat, OSMFeature.Category.OTHER)
        self.assertEqual(f_class, "shop=supermarket")

        cat, f_class = classify_tags({"custom_unrecognized_key": "val"})
        self.assertEqual(cat, OSMFeature.Category.OTHER)
        self.assertEqual(f_class, "other")

        cat, f_class = classify_tags({})
        self.assertEqual(cat, OSMFeature.Category.OTHER)
        self.assertEqual(f_class, "other")

    def test_overlapping_tags_precedence_healthcare_over_parks(self):
        # A hospital campus with landscaped park grounds
        tags = {
            "amenity": "hospital",
            "leisure": "park",
            "name": "General Hospital Gardens",
        }
        cat, f_class = classify_tags(tags)
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "amenity=hospital")

    def test_overlapping_tags_precedence_education_over_civic(self):
        # A school building that contains a library
        tags = {
            "amenity": "school",
            "building": "school",
            "library": "yes",
            "name": "School Campus",
        }
        cat, f_class = classify_tags(tags)
        self.assertEqual(cat, OSMFeature.Category.EDUCATION)
        self.assertEqual(f_class, "amenity=school")

    def test_name_extraction(self):
        self.assertEqual(extract_feature_name({"name": "District Hospital"}), "District Hospital")
        self.assertEqual(extract_feature_name({"name:en": "Sector 62 Park"}), "Sector 62 Park")
        self.assertEqual(extract_feature_name({}), "")
        # Very long name truncated to 240 chars
        long_name = "A" * 300
        self.assertEqual(len(extract_feature_name({"name": long_name})), 240)

    def test_healthcare_diagnostic_facilities(self):
        # amenity=laboratory
        cat, f_class = classify_tags({"amenity": "laboratory", "name": "Pathology Lab"})
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "amenity=laboratory")

        # healthcare=laboratory
        cat, f_class = classify_tags({"healthcare": "laboratory", "name": "Dr Lal PathLabs"})
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "healthcare=laboratory")

        # healthcare=diagnostic_centre
        cat, f_class = classify_tags({"healthcare": "diagnostic_centre", "name": "City Imaging"})
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "healthcare=diagnostic_centre")

        # healthcare=sample_collection
        cat, f_class = classify_tags({"healthcare": "sample_collection"})
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "healthcare=sample_collection")

    def test_chemist_classification_not_equated_with_pharmacy(self):
        # Ordinary chemist shop
        cat_chemist, f_class_chemist = classify_tags({"shop": "chemist", "name": "Local Chemist"})
        self.assertEqual(cat_chemist, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class_chemist, "shop=chemist")

        # Pharmacy with prescription dispensing
        cat_pharmacy, f_class_pharmacy = classify_tags({"amenity": "pharmacy", "name": "Apollo Pharmacy"})
        self.assertEqual(cat_pharmacy, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class_pharmacy, "amenity=pharmacy")

        # Explicitly verify shop=chemist is NOT equated with amenity=pharmacy
        self.assertNotEqual(f_class_chemist, f_class_pharmacy)
        self.assertNotEqual(f_class_chemist, "amenity=pharmacy")

        # Chemist with explicit dispensing=yes
        cat_disp, f_class_disp = classify_tags({"shop": "chemist", "dispensing": "yes"})
        self.assertEqual(cat_disp, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class_disp, "shop=chemist;dispensing=yes")

    def test_recreation_and_sports_classification(self):
        # leisure=pitch
        cat, f_class = classify_tags({"leisure": "pitch", "sport": "cricket", "name": "Sector 62 Pitch"})
        self.assertEqual(cat, OSMFeature.Category.PARKS)
        self.assertEqual(f_class, "leisure=pitch")

        # leisure=sports_centre
        cat, f_class = classify_tags({"leisure": "sports_centre", "name": "Community Sports Club"})
        self.assertEqual(cat, OSMFeature.Category.PARKS)
        self.assertEqual(f_class, "leisure=sports_centre")

        # leisure=fitness_station (outdoor gym)
        cat, f_class = classify_tags({"leisure": "fitness_station", "outdoor": "yes"})
        self.assertEqual(cat, OSMFeature.Category.PARKS)
        self.assertEqual(f_class, "leisure=fitness_station")

    def test_postal_partner_distinguished_from_full_service(self):
        # Full-service post office
        cat_full, f_class_full = classify_tags({"amenity": "post_office", "name": "India Post Sector 62"})
        self.assertEqual(cat_full, OSMFeature.Category.CIVIC)
        self.assertEqual(f_class_full, "amenity=post_office")

        # Postal partner / franchise courier (e.g. DTDC counter)
        cat_partner, f_class_partner = classify_tags(
            {"amenity": "post_office", "post_office": "post_partner", "name": "DTDC Courier"}
        )
        self.assertEqual(cat_partner, OSMFeature.Category.CIVIC)
        self.assertEqual(f_class_partner, "post_office=post_partner")

        # Must be distinct feature_class
        self.assertNotEqual(f_class_full, f_class_partner)

    def test_access_restriction_interpretations(self):
        self.assertEqual(interpret_access({"access": "yes"}), AccessLevel.PUBLIC)
        self.assertEqual(interpret_access({"access": "public"}), AccessLevel.PUBLIC)
        self.assertEqual(interpret_access({"access": "permissive"}), AccessLevel.PERMISSIVE)
        self.assertEqual(interpret_access({"access": "private"}), AccessLevel.PRIVATE)
        self.assertEqual(interpret_access({"access": "no"}), AccessLevel.PRIVATE)
        self.assertEqual(interpret_access({"access": "customers"}), AccessLevel.CUSTOMERS)
        self.assertEqual(interpret_access({"access": "destination"}), AccessLevel.RESTRICTED)
        self.assertEqual(interpret_access({"access": "permit"}), AccessLevel.RESTRICTED)
        self.assertEqual(interpret_access({}), AccessLevel.UNSPECIFIED)

    def test_permissive_not_equal_to_private(self):
        # Requirement: Do not treat access=permissive as equivalent to access=private.
        permissive_level = interpret_access({"access": "permissive"})
        private_level = interpret_access({"access": "private"})
        no_level = interpret_access({"access": "no"})

        self.assertNotEqual(permissive_level, private_level)
        self.assertNotEqual(permissive_level, no_level)
        self.assertEqual(permissive_level, "permissive")
        self.assertEqual(private_level, "private")

    def test_feature_access_level_property(self):
        from django.contrib.gis.geos import Point

        feat_permissive = OSMFeature(
            osm_type=OSMFeature.OSMType.WAY,
            osm_id=487610698,
            category=OSMFeature.Category.PARKS,
            feature_class="leisure=garden",
            name="NetEdge Garden",
            tags={"access": "permissive", "leisure": "garden"},
            geometry=Point(77.36, 28.62, srid=4326),
        )
        self.assertEqual(feat_permissive.access_level, "permissive")

        feat_private = OSMFeature(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=4427437392,
            category=OSMFeature.Category.CIVIC,
            feature_class="amenity=community_centre",
            name="Reserve Bank Ashiana Apartments",
            tags={"access": "private", "amenity": "community_centre"},
            geometry=Point(77.36, 28.62, srid=4326),
        )
        self.assertEqual(feat_private.access_level, "private")

        feat_unspecified = OSMFeature(
            osm_type=OSMFeature.OSMType.WAY,
            osm_id=71655395,
            category=OSMFeature.Category.PARKS,
            feature_class="leisure=park",
            tags={"leisure": "park"},
            geometry=Point(77.36, 28.62, srid=4326),
        )
        self.assertEqual(feat_unspecified.access_level, "unspecified")

    def test_precedence_and_false_positive_cases(self):
        # 1. School campus with a sports pitch: Education precedes Parks/Pitch
        tags_school_pitch = {
            "amenity": "school",
            "leisure": "pitch",
            "name": "Delhi Public School Ground",
        }
        cat, f_class = classify_tags(tags_school_pitch)
        self.assertEqual(cat, OSMFeature.Category.EDUCATION)
        self.assertEqual(f_class, "amenity=school")

        # 2. Hospital with attached diagnostic laboratory: Healthcare precedes other tags
        tags_hosp_lab = {
            "amenity": "hospital",
            "healthcare": "laboratory",
            "name": "Fortis Hospital Diagnostics",
        }
        cat, f_class = classify_tags(tags_hosp_lab)
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "amenity=hospital")

        # 3. Supermarket selling health products: shop=supermarket must not be classified as chemist
        tags_supermarket = {"shop": "supermarket", "name": "Big Bazaar"}
        cat, f_class = classify_tags(tags_supermarket)
        self.assertEqual(cat, OSMFeature.Category.OTHER)
        self.assertEqual(f_class, "shop=supermarket")

        # 4. Chemist that is also tagged with other shop keys
        tags_chemist = {"shop": "chemist", "name": "Sector 62 Chemist"}
        cat, f_class = classify_tags(tags_chemist)
        self.assertEqual(cat, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(f_class, "shop=chemist")

        # 5. University club room tagged as community_centre: categorized as civic,
        # but access is interpretable if tagged
        tags_sac = {
            "amenity": "community_centre",
            "name": "Student Activity Center",
            "access": "students",
        }
        cat, f_class = classify_tags(tags_sac)
        self.assertEqual(cat, OSMFeature.Category.CIVIC)
        self.assertEqual(f_class, "amenity=community_centre")
        self.assertEqual(interpret_access(tags_sac), "students")
