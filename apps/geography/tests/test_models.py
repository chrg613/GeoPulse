from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import TestCase

from apps.geography.models import OSMFeature, StudyArea


class SpatialModelTests(TestCase):
    def test_study_area_accepts_wgs84_multipolygon(self):
        ring = Polygon(
            ((77.35, 28.55), (77.36, 28.55), (77.36, 28.56), (77.35, 28.56), (77.35, 28.55)),
            srid=4326,
        )
        area = StudyArea.objects.create(
            name="Demo block",
            slug="demo-block",
            boundary=MultiPolygon(ring, srid=4326),
        )
        self.assertEqual(area.boundary.srid, 4326)
        self.assertEqual(StudyArea.objects.filter(boundary__intersects=ring).count(), 1)

    def test_osm_feature_identity_is_unique(self):
        from django.contrib.gis.geos import Point
        from django.db import IntegrityError, transaction

        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=12345,
            feature_class="leisure",
            category=OSMFeature.Category.PARKS,
            geometry=Point(77.35, 28.55, srid=4326),
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            OSMFeature.objects.create(
                osm_type=OSMFeature.OSMType.NODE,
                osm_id=12345,
                feature_class="leisure",
                category=OSMFeature.Category.PARKS,
                geometry=Point(77.35, 28.55, srid=4326),
            )
