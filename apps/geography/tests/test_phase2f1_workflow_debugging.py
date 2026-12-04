"""Phase 2F.1 — Workflow Debugging & Regression Test Suite.

Verifies:
1. BUG 1: Location autocomplete geocoder normalization, query parameters, error responses (504, 429, 502), and empty states.
2. BUG 2: GeoJSON upload validation (FeatureCollection, MultiPolygon, holes preservation, wrapped dicts, size limit, rejection of invalid files).
3. BUG 3: Manual polygon drawing serialization ([lon, lat] order, closed rings, topology checks, creation with boundary_kind="manual_draw").
4. BUG 4: StudyArea session context persistence, no silent fallback to Noida, analysis launcher defaulting to active session area, and full integration.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import Client, TestCase
from django.urls import reverse

from apps.accessibility.models import AnalysisRun, PopulationDataset
from apps.geography.locations.geocoder import (
    GeocoderRateLimitError,
    GeocoderResponseError,
    GeocoderTimeoutError,
    LocationSuggestion,
)
from apps.geography.locations.upload import MAX_UPLOAD_BYTES, validate_uploaded_geojson
from apps.geography.locations.validators import BoundaryValidationError
from apps.geography.models import StudyArea
from apps.geography.preparation.service import enqueue_study_area_preparation, run_preparation_pipeline

User = get_user_model()


class LocationAutocompleteWorkflowTests(TestCase):
    """BUG 1: Autocomplete request-to-response normalization and error handling."""

    def setUp(self) -> None:
        self.client = Client()

    @patch("apps.geography.locations.views.get_geocoder_provider")
    def test_autocomplete_returns_suggestions_with_display_name_and_coordinate(self, mock_provider_factory: MagicMock) -> None:
        mock_provider = MagicMock()
        mock_suggestion = LocationSuggestion(
            provider="photon",
            provider_id="R18814682",
            osm_type="relation",
            osm_id=18814682,
            name="Indirapuram",
            display_name="Indirapuram, Ghaziabad, Uttar Pradesh, India",
            place_type="neighbourhood",
            country="India",
            country_code="IN",
            state="Uttar Pradesh",
            city="Ghaziabad",
            district="Ghaziabad",
            postcode="201014",
            coordinate=[77.3712, 28.6385],
            extent=[77.360, 28.625, 77.385, 28.650],
            boundary_candidate=True,
            candidate_reason="Administrative or locality polygon mapped in OpenStreetMap.",
        )
        mock_provider.search.return_value = [mock_suggestion]
        mock_provider_factory.return_value = mock_provider

        resp = self.client.get(reverse("location_autocomplete"), {"q": "Indirapuram", "limit": 6})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        # Both 'results' and 'suggestions' keys provided for client resilience
        self.assertIn("results", data)
        self.assertIn("suggestions", data)
        self.assertEqual(data["count"], 1)

        item = data["results"][0]
        self.assertEqual(item["name"], "Indirapuram")
        self.assertEqual(item["display_name"], "Indirapuram, Ghaziabad, Uttar Pradesh, India")
        self.assertEqual(item["coordinate"], [77.3712, 28.6385])
        self.assertTrue(item["boundary_candidate"])

    @patch("apps.geography.locations.views.get_geocoder_provider")
    def test_autocomplete_empty_search_returns_zero_count(self, mock_provider_factory: MagicMock) -> None:
        mock_provider = MagicMock()
        mock_provider.search.return_value = []
        mock_provider_factory.return_value = mock_provider

        resp = self.client.get(reverse("location_autocomplete"), {"q": "NonExistentPlaceXYZ123"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["results"], [])
        self.assertEqual(data["suggestions"], [])

    @patch("apps.geography.locations.views.get_geocoder_provider")
    def test_autocomplete_upstream_timeout_returns_504(self, mock_provider_factory: MagicMock) -> None:
        mock_provider = MagicMock()
        mock_provider.search.side_effect = GeocoderTimeoutError("Photon geocoder timed out.")
        mock_provider_factory.return_value = mock_provider

        resp = self.client.get(reverse("location_autocomplete"), {"q": "Noida"})
        self.assertEqual(resp.status_code, 504)
        data = resp.json()
        self.assertEqual(data["code"], "upstream_timeout")
        self.assertIn("timed out", data["error"])

    @patch("apps.geography.locations.views.get_geocoder_provider")
    def test_autocomplete_rate_limited_returns_429(self, mock_provider_factory: MagicMock) -> None:
        mock_provider = MagicMock()
        mock_provider.search.side_effect = GeocoderRateLimitError("Rate limit exceeded.")
        mock_provider_factory.return_value = mock_provider

        resp = self.client.get(reverse("location_autocomplete"), {"q": "Noida"})
        self.assertEqual(resp.status_code, 429)
        data = resp.json()
        self.assertEqual(data["code"], "rate_limited")

    @patch("apps.geography.locations.views.get_geocoder_provider")
    def test_autocomplete_upstream_error_returns_502(self, mock_provider_factory: MagicMock) -> None:
        mock_provider = MagicMock()
        mock_provider.search.side_effect = GeocoderResponseError("HTTP 502 Bad Gateway from upstream.")
        mock_provider_factory.return_value = mock_provider

        resp = self.client.get(reverse("location_autocomplete"), {"q": "Noida"})
        self.assertEqual(resp.status_code, 502)
        data = resp.json()
        self.assertEqual(data["code"], "geocoder_error")


class GeoJSONUploadWorkflowTests(TestCase):
    """BUG 2: Upload parsing, holes preservation, wrapped dicts, size restriction, validation error handling."""

    def setUp(self) -> None:
        self.client = Client()

    def test_validate_feature_collection_preserves_holes(self) -> None:
        # Exterior ring with an interior hole
        exterior = [(77.35, 28.60), (77.38, 28.60), (77.38, 28.63), (77.35, 28.63), (77.35, 28.60)]
        hole = [(77.36, 28.61), (77.37, 28.61), (77.37, 28.62), (77.36, 28.62), (77.36, 28.61)]
        geojson_fc = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [exterior, hole],
                    },
                    "properties": {"name": "Area with Hole"},
                }
            ],
        }

        resp = self.client.post(
            reverse("location_validate_geometry"),
            data=json.dumps({"geometry": geojson_fc}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("properties", data)
        self.assertIn("metadata", data)
        self.assertTrue(data["properties"]["has_holes"])
        self.assertGreater(data["properties"]["area_km2"], 0.1)

    def test_validate_multipolygon_components(self) -> None:
        poly1 = [(77.35, 28.60), (77.36, 28.60), (77.36, 28.61), (77.35, 28.61), (77.35, 28.60)]
        poly2 = [(77.37, 28.62), (77.38, 28.62), (77.38, 28.63), (77.37, 28.63), (77.37, 28.62)]
        geojson_mp = {
            "type": "MultiPolygon",
            "coordinates": [[poly1], [poly2]],
        }

        resp = self.client.post(
            reverse("location_validate_geometry"),
            data=json.dumps({"geometry": geojson_mp}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["properties"]["polygon_count"], 2)

    def test_validate_geometry_wrapped_in_dict(self) -> None:
        raw_poly = {
            "type": "Polygon",
            "coordinates": [[(77.35, 28.60), (77.37, 28.60), (77.37, 28.62), (77.35, 28.62), (77.35, 28.60)]],
        }
        # Wrapped in {"geometry": ...} as sent by frontend
        payload = {"geometry": raw_poly}
        resp = self.client.post(
            reverse("location_validate_geometry"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("geometry", data)
        self.assertEqual(data["geometry"]["type"], "MultiPolygon")

    def test_validate_geometry_size_limit_enforced(self) -> None:
        oversized = b"x" * (MAX_UPLOAD_BYTES + 1024)
        with self.assertRaises(BoundaryValidationError) as ctx:
            validate_uploaded_geojson(oversized)
        self.assertIn("exceeds maximum size limit", str(ctx.exception))

    def test_invalid_geojson_cannot_create_study_area(self) -> None:
        # Self-intersecting bowtie polygon
        invalid_poly = {
            "type": "Polygon",
            "coordinates": [[(77.35, 28.60), (77.37, 28.62), (77.37, 28.60), (77.35, 28.62), (77.35, 28.60)]],
        }
        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps({"name": "Bowtie Area", "boundary": invalid_poly}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(StudyArea.objects.filter(name="Bowtie Area").exists())


class ManualDrawingWorkflowTests(TestCase):
    """BUG 3: Manual polygon drawing serialization, ring closing, and validation."""

    def setUp(self) -> None:
        self.client = Client()

    def test_manual_drawing_unclosed_ring_fixed_and_validated(self) -> None:
        # Drawn points where last point != first point
        unclosed_ring = [
            [77.351234, 28.601234],
            [77.371234, 28.601234],
            [77.371234, 28.621234],
            [77.351234, 28.621234],
        ]
        # Simulate frontend ring closure
        ring = list(unclosed_ring)
        if ring[0] != ring[-1]:
            ring.append(ring[0])

        poly_geojson = {"type": "Polygon", "coordinates": [ring]}
        resp = self.client.post(
            reverse("location_validate_geometry"),
            data=json.dumps({"geometry": poly_geojson}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertGreater(data["properties"]["area_km2"], 0.5)

    def test_manual_drawing_creates_study_area_with_kind_manual_draw(self) -> None:
        ring = [
            [77.350, 28.600],
            [77.370, 28.600],
            [77.370, 28.620],
            [77.350, 28.620],
            [77.350, 28.600],
        ]
        poly_geojson = {"type": "Polygon", "coordinates": [ring]}
        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps({
                "name": "Custom Hand Drawn Sector",
                "boundary": poly_geojson,
                "boundary_kind": "manual_draw",
                "boundary_source_ref": "manual:interactive_draw",
            }),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        sa = StudyArea.objects.get(slug=resp.json()["slug"])
        self.assertEqual(sa.boundary_kind, "manual_draw")
        self.assertEqual(sa.boundary_source_ref, "manual:interactive_draw")


class StudyAreaContextAndSessionTests(TestCase):
    """BUG 4: StudyArea context persistence, no silent fallback to Noida, analysis launcher routing."""

    def setUp(self) -> None:
        self.client = Client()
        poly = Polygon([(77.35, 28.60), (77.38, 28.60), (77.38, 28.63), (77.35, 28.63), (77.35, 28.60)])
        self.noida_pilot = StudyArea.objects.create(
            name="Noida Sector 62 Pilot",
            slug="noida-sector-62",
            boundary=MultiPolygon(poly, srid=4326),
            status=StudyArea.Status.READY,
        )
        poly2 = Polygon([(77.36, 28.63), (77.39, 28.63), (77.39, 28.66), (77.36, 28.66), (77.36, 28.63)])
        self.indirapuram = StudyArea.objects.create(
            name="Indirapuram Pilot",
            slug="indirapuram-pilot",
            boundary=MultiPolygon(poly2, srid=4326),
            status=StudyArea.Status.READY,
        )

    def test_create_study_area_sets_active_session_slug(self) -> None:
        poly3 = {"type": "Polygon", "coordinates": [[(77.40, 28.60), (77.42, 28.60), (77.42, 28.62), (77.40, 28.62), (77.40, 28.60)]]}
        resp = self.client.post(
            "/api/v1/study-areas/",
            data=json.dumps({"name": "Vasundhara Sector", "boundary": poly3}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        slug = resp.json()["slug"]
        self.assertEqual(self.client.session.get("active_study_area_slug"), slug)

    def test_query_param_updates_session_active_slug(self) -> None:
        resp = self.client.get(f"/explore/?study_area={self.indirapuram.slug}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.session.get("active_study_area_slug"), self.indirapuram.slug)
        self.assertEqual(resp.context["study_area"].slug, self.indirapuram.slug)

    def test_invalid_study_area_param_returns_404_no_silent_fallback(self) -> None:
        """Never silently fall back to Noida when an invalid StudyArea slug is requested."""
        resp = self.client.get("/explore/?study_area=completely-invalid-slug-999")
        self.assertEqual(resp.status_code, 404)

        resp2 = self.client.get("/analysis/new/?study_area=completely-invalid-slug-999")
        self.assertEqual(resp2.status_code, 404)

        resp3 = self.client.get("/?study_area=completely-invalid-slug-999")
        self.assertEqual(resp3.status_code, 404)

    def test_analysis_run_creation_uses_specified_slug(self) -> None:
        with patch("apps.accessibility.api_views.AccessibilityAnalysisEngine") as mock_engine_cls:
            mock_engine = MagicMock()
            mock_run = MagicMock(pk=101, status="succeeded", duration_seconds=1.2, summary_metrics={}, source_manifest={})
            mock_engine.run.return_value = mock_run
            mock_engine_cls.return_value = mock_engine

            resp = self.client.post(
                "/api/v1/analysis-runs/",
                data=json.dumps({"study_area_slug": self.indirapuram.slug}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 201)
            # Verify the engine was invoked with the specified study area
            call_kwargs = mock_engine_cls.call_args[1]
            self.assertEqual(call_kwargs["study_area"], self.indirapuram)

    def test_analysis_run_creation_uses_active_session_slug_when_omitted(self) -> None:
        # Set session active study area
        session = self.client.session
        session["active_study_area_slug"] = self.indirapuram.slug
        session.save()

        with patch("apps.accessibility.api_views.AccessibilityAnalysisEngine") as mock_engine_cls:
            mock_engine = MagicMock()
            mock_run = MagicMock(pk=102, status="succeeded", duration_seconds=1.0, summary_metrics={}, source_manifest={})
            mock_engine.run.return_value = mock_run
            mock_engine_cls.return_value = mock_engine

            resp = self.client.post(
                "/api/v1/analysis-runs/",
                data=json.dumps({}),  # No slug passed
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 201)
            call_kwargs = mock_engine_cls.call_args[1]
            self.assertEqual(call_kwargs["study_area"], self.indirapuram)

    def test_analysis_run_creation_rejects_nonexistent_study_area(self) -> None:
        resp = self.client.post(
            "/api/v1/analysis-runs/",
            data=json.dumps({"study_area_slug": "non-existent-area-404"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)
        err = resp.json()["error"]
        msg = err["message"] if isinstance(err, dict) else str(err)
        self.assertIn("not found", msg)
