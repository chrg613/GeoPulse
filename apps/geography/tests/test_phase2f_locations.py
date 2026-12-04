"""Unit and regression tests for Phase 2F Gate F1: Location Discovery & Boundary Preview."""

import json
import math
from unittest.mock import MagicMock, patch
import urllib.error

from django.contrib.gis.geos import MultiPolygon, Polygon
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from apps.geography.locations.boundary import (
    OSMBoundaryError,
    OSMBoundaryNotFoundError,
    OSMBoundaryService,
)
from apps.geography.locations.geocoder import (
    GeocoderConnectionError,
    GeocoderRateLimitError,
    GeocoderTimeoutError,
    LocationSuggestion,
    PhotonGeocoderProvider,
)
from apps.geography.locations.upload import validate_uploaded_geojson
from apps.geography.locations.validators import (
    BoundaryValidationError,
    calculate_planar_area_km2,
    validate_boundary_geometry,
)


class PhotonGeocoderTests(SimpleTestCase):
    """Tests for Photon autocomplete provider and result normalisation."""

    def setUp(self):
        cache.clear()
        self.provider = PhotonGeocoderProvider(base_url="https://mock.photon.test", timeout=3.0)

    @patch("urllib.request.urlopen")
    def test_search_success_and_normalization(self, mock_urlopen):
        """Valid query returns normalized suggestions with place classification."""
        sample_photon_response = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [77.3653, 28.6272]},
                    "properties": {
                        "osm_id": 1234567,
                        "osm_type": "R",
                        "osm_key": "boundary",
                        "osm_value": "administrative",
                        "name": "Noida",
                        "country": "India",
                        "countrycode": "IN",
                        "state": "Uttar Pradesh",
                        "district": "Gautam Buddha Nagar",
                        "city": "Noida",
                        "extent": [77.30, 28.50, 77.45, 28.65],
                        "type": "city",
                    },
                },
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [77.3700, 28.6300]},
                    "properties": {
                        "osm_id": 987654,
                        "osm_type": "N",
                        "osm_key": "amenity",
                        "osm_value": "hospital",
                        "name": "Fortis Hospital",
                        "country": "India",
                        "countrycode": "IN",
                        "state": "Uttar Pradesh",
                        "city": "Noida",
                        "type": "hospital",
                    },
                },
            ],
        }

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps(sample_photon_response).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        results = self.provider.search("Noida", limit=5, lang="en")
        self.assertEqual(len(results), 2)

        # 1. First result: Administrative Relation (Boundary candidate)
        r1 = results[0]
        self.assertEqual(r1.provider, "photon")
        self.assertEqual(r1.osm_type, "relation")
        self.assertEqual(r1.osm_id, 1234567)
        self.assertEqual(r1.name, "Noida")
        self.assertIn("Uttar Pradesh", r1.display_name)
        self.assertEqual(r1.place_type, "administrative")
        self.assertTrue(r1.boundary_candidate)
        self.assertIsNotNone(r1.extent)

        # 2. Second result: Node POI (NOT a boundary candidate)
        r2 = results[1]
        self.assertEqual(r2.osm_type, "node")
        self.assertEqual(r2.name, "Fortis Hospital")
        self.assertFalse(r2.boundary_candidate)
        self.assertIn("Point-only node", r2.candidate_reason)

    @patch("urllib.request.urlopen")
    def test_search_caching(self, mock_urlopen):
        """Repeated identical queries use server-side cache without re-requesting upstream."""
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"features": []}).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        # First call hits mock
        res1 = self.provider.search("Indirapuram")
        self.assertEqual(mock_urlopen.call_count, 1)

        # Second call hits cache
        res2 = self.provider.search("Indirapuram")
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(len(res1), len(res2))

    def test_short_query_returns_empty(self):
        """Query with fewer than 2 characters immediately returns empty list."""
        self.assertEqual(self.provider.search("a"), [])
        self.assertEqual(self.provider.search(""), [])

    @patch("urllib.request.urlopen")
    def test_upstream_errors_handled(self, mock_urlopen):
        """Timeouts and HTTP errors raise typed GeocoderError exceptions."""
        mock_urlopen.side_effect = TimeoutError("Connection timed out")
        with self.assertRaises(GeocoderTimeoutError):
            self.provider.search("Noida Timeout Test")

        mock_urlopen.side_effect = urllib.error.URLError("Network unreachable")
        with self.assertRaises(GeocoderConnectionError):
            self.provider.search("Noida Network Test")


class OSMBoundaryServiceTests(SimpleTestCase):
    """Tests for exact OSM object geometry retrieval and polygon reconstruction."""

    def setUp(self):
        cache.clear()
        self.service = OSMBoundaryService(overpass_url="https://mock.overpass.test", timeout=5.0)

    @patch("urllib.request.urlopen")
    def test_assemble_relation_with_outer_and_inner_rings(self, mock_urlopen):
        """Relation with outer boundary and inner hole is assembled into valid MultiPolygon."""
        overpass_payload = {
            "elements": [
                {
                    "type": "relation",
                    "id": 99999,
                    "tags": {"name": "Test Sector", "boundary": "administrative"},
                    "members": [
                        # Outer ring (square from 77.30, 28.50 to 77.34, 28.54)
                        {
                            "type": "way",
                            "ref": 101,
                            "role": "outer",
                            "geometry": [
                                {"lon": 77.30, "lat": 28.50},
                                {"lon": 77.34, "lat": 28.50},
                                {"lon": 77.34, "lat": 28.54},
                                {"lon": 77.30, "lat": 28.54},
                                {"lon": 77.30, "lat": 28.50},
                            ],
                        },
                        # Inner hole (square from 77.31, 28.51 to 77.32, 28.52)
                        {
                            "type": "way",
                            "ref": 102,
                            "role": "inner",
                            "geometry": [
                                {"lon": 77.31, "lat": 28.51},
                                {"lon": 77.32, "lat": 28.51},
                                {"lon": 77.32, "lat": 28.52},
                                {"lon": 77.31, "lat": 28.52},
                                {"lon": 77.31, "lat": 28.51},
                            ],
                        },
                    ],
                }
            ]
        }

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps(overpass_payload).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        mpoly, meta = self.service.get_boundary_by_osm_id("relation", 99999)
        self.assertIsInstance(mpoly, MultiPolygon)
        self.assertTrue(mpoly.valid)
        self.assertEqual(meta["name"], "Test Sector")
        self.assertTrue(meta["has_holes"])
        self.assertGreater(meta["area_km2"], 0.1)

    @patch("urllib.request.urlopen")
    def test_assemble_closed_way_boundary(self, mock_urlopen):
        """Closed way boundary is assembled into valid MultiPolygon."""
        overpass_payload = {
            "elements": [
                {
                    "type": "way",
                    "id": 88888,
                    "tags": {"name": "Enclosed Park", "leisure": "park"},
                    "geometry": [
                        {"lon": 77.35, "lat": 28.60},
                        {"lon": 77.36, "lat": 28.60},
                        {"lon": 77.36, "lat": 28.61},
                        {"lon": 77.35, "lat": 28.61},
                        {"lon": 77.35, "lat": 28.60},
                    ],
                }
            ]
        }

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps(overpass_payload).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        mpoly, meta = self.service.get_boundary_by_osm_id("way", 88888)
        self.assertIsInstance(mpoly, MultiPolygon)
        self.assertTrue(mpoly.valid)
        self.assertEqual(meta["name"], "Enclosed Park")
        self.assertFalse(meta["has_holes"])

    @patch("urllib.request.urlopen")
    def test_osm_boundary_not_found(self, mock_urlopen):
        """Missing OSM object raises OSMBoundaryNotFoundError."""
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"elements": []}).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        with self.assertRaises(OSMBoundaryNotFoundError):
            self.service.get_boundary_by_osm_id("relation", 4040404)


class BoundaryValidatorTests(SimpleTestCase):
    """Tests for geometry topology, area thresholds, and antimeridian checks."""

    def test_valid_polygon_converted_to_multipolygon(self):
        """Valid single Polygon is accepted and coerced to MultiPolygon."""
        poly = Polygon(((77.35, 28.60), (77.38, 28.60), (77.38, 28.63), (77.35, 28.63), (77.35, 28.60)))
        mpoly, meta = validate_boundary_geometry(poly)
        self.assertIsInstance(mpoly, MultiPolygon)
        self.assertTrue(mpoly.valid)
        self.assertGreater(meta["area_km2"], 1.0)
        self.assertEqual(meta["polygon_count"], 1)

    def test_area_exceeds_maximum_rejected(self):
        """Excessively large geometries (> 2500 km²) are rejected with clear explanation."""
        # A huge box spanning several degrees
        huge_poly = Polygon(((70.0, 20.0), (85.0, 20.0), (85.0, 30.0), (70.0, 30.0), (70.0, 20.0)))
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_boundary_geometry(huge_poly, max_area_km2=2500.0)
        self.assertIn("exceeds the maximum analytical limit", str(ctx.exception))

    def test_antimeridian_crossing_rejected(self):
        """Antimeridian-spanning geometries (> 180° longitude span) are rejected."""
        wide_poly = Polygon(((-170.0, 10.0), (170.0, 10.0), (170.0, 20.0), (-170.0, 20.0), (-170.0, 10.0)))
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_boundary_geometry(wide_poly)
        self.assertIn("antimeridian", str(ctx.exception))

    def test_vertex_count_cap_enforced(self):
        """Geometries exceeding vertex limits are rejected."""
        # Create circle with 150 points, validate with max_vertices=50
        pts = [(77.30 + 0.05 * math.cos(2 * math.pi * i / 150), 28.50 + 0.05 * math.sin(2 * math.pi * i / 150)) for i in range(150)]
        pts.append(pts[0])
        poly = Polygon(pts)
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_boundary_geometry(poly, max_vertices=50)
        self.assertIn("vertices, exceeding the maximum limit", str(ctx.exception))


class GeoJSONUploadTests(SimpleTestCase):
    """Tests for manual drawing and GeoJSON file upload parsing."""

    def test_valid_geojson_feature_collection(self):
        """Valid GeoJSON FeatureCollection is parsed and validated."""
        geojson = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [[77.35, 28.60], [77.37, 28.60], [77.37, 28.62], [77.35, 28.62], [77.35, 28.60]]
                        ],
                    },
                    "properties": {"name": "Custom Sector"},
                }
            ],
        }
        mpoly, meta = validate_uploaded_geojson(json.dumps(geojson))
        self.assertIsInstance(mpoly, MultiPolygon)
        self.assertTrue(mpoly.valid)
        self.assertEqual(meta["source_type"], "geojson_upload")

    def test_malformed_geojson_rejected(self):
        """Invalid JSON or non-polygon GeoJSON is rejected with clear error."""
        with self.assertRaises(BoundaryValidationError):
            validate_uploaded_geojson(b"not json at all")

        point_geojson = {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [77.35, 28.60]},
        }
        with self.assertRaises(BoundaryValidationError):
            validate_uploaded_geojson(json.dumps(point_geojson))


class LocationAPITests(TestCase):
    """Integration tests for location discovery and boundary endpoints."""

    def setUp(self):
        cache.clear()
        self.client = Client()

    @patch("apps.geography.locations.geocoder.PhotonGeocoderProvider.search")
    def test_autocomplete_endpoint(self, mock_search):
        """GET /api/v1/locations/autocomplete/ returns suggestions from geocoder."""
        mock_search.return_value = [
            LocationSuggestion(
                provider="photon",
                provider_id="R123",
                osm_type="relation",
                osm_id=123,
                name="Noida",
                display_name="Noida, Uttar Pradesh, India",
                place_type="city",
                country="India",
                country_code="IN",
                state="Uttar Pradesh",
                city="Noida",
                district="Gautam Buddha Nagar",
                postcode="201301",
                coordinate=[77.36, 28.62],
                extent=[77.30, 28.55, 77.42, 28.68],
                boundary_candidate=True,
                candidate_reason="Administrative polygon",
            )
        ]

        resp = self.client.get(reverse("location_autocomplete"), {"q": "Noida", "limit": 5})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["name"], "Noida")
        self.assertTrue(data["results"][0]["boundary_candidate"])

    @patch("apps.geography.locations.boundary.OSMBoundaryService.get_boundary_by_osm_id")
    def test_boundary_endpoint_success(self, mock_get_boundary):
        """GET /api/v1/locations/boundary/ returns GeoJSON Feature for valid OSM element."""
        poly = Polygon(((77.35, 28.60), (77.38, 28.60), (77.38, 28.63), (77.35, 28.63), (77.35, 28.60)))
        mpoly = MultiPolygon(poly, srid=4326)
        mock_get_boundary.return_value = (
            mpoly,
            {
                "name": "Noida",
                "osm_type": "relation",
                "osm_id": 12345,
                "area_km2": 15.5,
                "attribution": "© OpenStreetMap contributors",
            },
        )

        resp = self.client.get(reverse("location_boundary"), {"osm_type": "relation", "osm_id": "12345"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["type"], "Feature")
        self.assertEqual(data["geometry"]["type"], "MultiPolygon")
        self.assertEqual(data["properties"]["name"], "Noida")

    def test_validate_geometry_endpoint(self):
        """POST /api/v1/locations/validate-geometry/ parses and returns validated GeoJSON."""
        geojson_payload = {
            "type": "Feature",
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [[77.35, 28.60], [77.37, 28.60], [77.37, 28.62], [77.35, 28.62], [77.35, 28.60]]
                ],
            },
        }

        resp = self.client.post(
            reverse("location_validate_geometry"),
            data=json.dumps(geojson_payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["type"], "Feature")
        self.assertEqual(data["geometry"]["type"], "MultiPolygon")
        self.assertGreater(data["properties"]["area_km2"], 0.1)
