"""Tests for GeoPulse Phase 2B Interactive GIS Explorer.

Covers:
- Explorer view rendering, layout context, study area & run query parameters.
- Category filtering and access classification filtering.
- Logical transit station aggregation and entrance de-duplication.
- Transit entrances sublayer endpoint.
- Feature and population grid-cell detail inspection endpoints.
- On-demand pedestrian isochrone validation, out-of-bounds rejection, contour allow-list,
  service error handling, and CSRF protection.
"""

import json
from unittest.mock import MagicMock, patch

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.test import Client, TestCase
from django.utils import timezone

from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    GridCell,
    PopulationDataset,
)
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea
from apps.geography.routing import (
    IsochroneResult,
    ValhallaConnectionError,
    ValhallaHTTPError,
    ValhallaTimeoutError,
)


class ExplorerPhase2BTests(TestCase):
    """Test suite for Phase 2B interactive GIS explorer."""

    def setUp(self):
        self.client = Client()

        # 1. StudyArea with pilot rectangular polygon
        # 77.36 to 77.38 Lon, 28.61 to 28.63 Lat (approx Noida Sec 62)
        poly = Polygon(
            (
                (77.36, 28.61),
                (77.38, 28.61),
                (77.38, 28.63),
                (77.36, 28.63),
                (77.36, 28.61),
            )
        )
        self.study_area = StudyArea.objects.create(
            name="Noida Sector 62 Pilot",
            slug="noida-sector-62",
            boundary=MultiPolygon(poly, srid=4326),
            metadata={"is_query_bbox": True},
        )

        # 2. ImportBatch & PopulationDataset
        self.batch = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            raw_payload_sha256="abc123" * 10 + "abcd",
            retrieved_at=timezone.now(),
        )
        self.dataset = PopulationDataset.objects.create(
            name="GHS-POP 2025 Test",
            product=PopulationDataset.Product.GHS_POP,
            publisher=PopulationDataset.Publisher.JRC,
            reference_epoch=2025,
            epoch_kind=PopulationDataset.EpochKind.PROJECTION,
            native_resolution_m=100,
            native_crs="EPSG:54009",
            citation="Schiavina et al. 2023 JRC",
            license_name="CC BY 4.0",
            raw_file_path="/tmp/test.tif",
            raw_file_sha256="hash123" * 9 + "h",
            source_batch=self.batch,
        )

        # 3. Grid Cells (one populated, one true zero)
        self.cell_populated = GridCell.objects.create(
            study_area=self.study_area,
            population_source=self.dataset,
            grid_key="cell_pop_1",
            geometry=Polygon(
                (
                    (77.365, 28.615),
                    (77.367, 28.615),
                    (77.367, 28.617),
                    (77.365, 28.617),
                    (77.365, 28.615),
                ),
                srid=4326,
            ),
            population_count=180.5,
            raw_population=180.5,
            area_fraction=1.0,
            cell_area_m2=10000.0,
            col=5,
            row=10,
        )
        self.cell_zero = GridCell.objects.create(
            study_area=self.study_area,
            population_source=self.dataset,
            grid_key="cell_zero_2",
            geometry=Polygon(
                (
                    (77.368, 28.615),
                    (77.370, 28.615),
                    (77.370, 28.617),
                    (77.368, 28.617),
                    (77.368, 28.615),
                ),
                srid=4326,
            ),
            population_count=0.0,
            raw_population=0.0,
            area_fraction=1.0,
            cell_area_m2=10000.0,
            col=6,
            row=10,
        )

        # 4. Standard Non-Transit Features
        self.park = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=101,
            name="Green Valley Park",
            category=OSMFeature.Category.PARKS,
            feature_class="leisure=park",
            geometry=Point(77.366, 28.616, srid=4326),
            tags={"leisure": "park", "name": "Green Valley Park", "access": "yes"},
            source_batch=self.batch,
        )
        self.hospital = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=102,
            name="Apex Hospital",
            category=OSMFeature.Category.HEALTHCARE,
            feature_class="amenity=hospital",
            geometry=Point(77.367, 28.617, srid=4326),
            tags={"amenity": "hospital", "name": "Apex Hospital", "access": "customers"},
            source_batch=self.batch,
        )

        # 5. Standalone Transit Feature (Bus Stop)
        self.bus_stop = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=201,
            name="Sector 62 Bus Shelter",
            category=OSMFeature.Category.TRANSIT,
            feature_class="highway=bus_stop",
            geometry=Point(77.369, 28.618, srid=4326),
            tags={"highway": "bus_stop", "name": "Sector 62 Bus Shelter"},
            source_batch=self.batch,
        )

        # 6. Logical Metro Station: stop_area relation + members
        self.station_rel = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=9001,
            name="Noida Metro Station",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            geometry=None,  # Relation geometry is None
            tags={"type": "public_transport", "public_transport": "stop_area", "name": "Noida Metro Station"},
            source_batch=self.batch,
        )
        # Member 1: Subway Entrance 1 (eligible pedestrian access point)
        self.entrance1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=90011,
            name="Metro Gate 1",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            geometry=Point(77.371, 28.621, srid=4326),
            tags={"railway": "subway_entrance", "name": "Metro Gate 1"},
            source_batch=self.batch,
        )
        self.m_entrance1 = OSMRelationMember.objects.create(
            relation=self.station_rel,
            member_type="node",
            member_ref=90011,
            role="",
            sequence=0,
            geometry=Point(77.371, 28.621, srid=4326),
            member_feature=self.entrance1,
            member_tags={"railway": "subway_entrance", "name": "Metro Gate 1"},
        )
        # Member 2: Subway Entrance 2
        self.entrance2 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=90012,
            name="Metro Gate 2",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            geometry=Point(77.373, 28.623, srid=4326),
            tags={"railway": "subway_entrance", "name": "Metro Gate 2"},
            source_batch=self.batch,
        )
        self.m_entrance2 = OSMRelationMember.objects.create(
            relation=self.station_rel,
            member_type="node",
            member_ref=90012,
            role="",
            sequence=1,
            geometry=Point(77.373, 28.623, srid=4326),
            member_feature=self.entrance2,
            member_tags={"railway": "subway_entrance", "name": "Metro Gate 2"},
        )
        # Member 3: Stop Position (track node — excluded from pedestrian routing)
        self.stop_pos = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=90013,
            name="Track Stop 1",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_position",
            geometry=Point(77.372, 28.622, srid=4326),
            tags={"public_transport": "stop_position"},
            source_batch=self.batch,
        )
        self.m_stop_pos = OSMRelationMember.objects.create(
            relation=self.station_rel,
            member_type="node",
            member_ref=90013,
            role="stop",
            sequence=2,
            geometry=Point(77.372, 28.622, srid=4326),
            member_feature=self.stop_pos,
            member_tags={"public_transport": "stop_position"},
        )

        # 7. AnalysisProfile and Succeeded Run
        self.profile = AnalysisProfile.objects.create(
            name="Standard Test Profile",
            category_weights={"parks": 1.0, "transit": 1.0, "healthcare": 1.0},
            thresholds_minutes=[5, 10, 15],
            is_default=True,
        )
        self.run = AnalysisRun.objects.create(
            study_area=self.study_area,
            population_dataset=self.dataset,
            profile=self.profile,
            status=AnalysisRun.Status.SUCCEEDED,
            config_fingerprint="test_fingerprint",
            source_manifest={"study_area": self.study_area.slug},
            summary_metrics={
                "eligible_population": 180.5,
                "composite_scores": {"mean_score_15": 75.0, "gini_coefficient_15": 0.12},
            },
            duration_seconds=1.4,
            completed_at=timezone.now(),
        )
        self.cell_result = CellAccessibilityResult.objects.create(
            run=self.run,
            grid_cell=self.cell_populated,
            scores={"score_5": 50.0, "score_10": 80.0, "score_15": 90.0},
            category_results={
                "parks": {"min_duration_minutes": 4.5, "status": "reachable"},
                "transit": {"min_duration_minutes": 7.0, "status": "reachable"},
                "healthcare": {"min_duration_minutes": None, "status": "unreachable"},
            },
        )

    # -----------------------------------------------------------------------
    # 1. Explorer View Rendering & Context
    # -----------------------------------------------------------------------

    def test_explore_page_status_and_context(self):
        """GET /explore/ returns 200 with required workspace context."""
        resp = self.client.get("/explore/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("study_area", resp.context)
        self.assertIn("boundary_geojson", resp.context)
        self.assertIn("bounds", resp.context)
        self.assertIn("runs", resp.context)
        self.assertIn("selected_run", resp.context)
        self.assertEqual(resp.context["study_area"].slug, "noida-sector-62")
        self.assertIsNotNone(resp.context["bounds"])
        self.assertContains(resp, "GIS Explorer")
        self.assertContains(resp, "Map Layers")
        self.assertContains(resp, "Pedestrian Isochrone")

    def test_explore_page_with_study_area_param(self):
        """GET /explore/?study_area=... selects the requested StudyArea."""
        resp = self.client.get(f"/explore/?study_area={self.study_area.slug}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["study_area"].pk, self.study_area.pk)

    def test_explore_page_with_run_id_param(self):
        """GET /explore/?run_id=... selects the requested AnalysisRun."""
        resp = self.client.get(f"/explore/?study_area={self.study_area.slug}&run_id={self.run.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["selected_run"].pk, self.run.pk)

    # -----------------------------------------------------------------------
    # 2. Features API, Transit Station De-duplication & Category Filtering
    # -----------------------------------------------------------------------

    def test_features_geojson_transit_station_deduplication(self):
        """Logical station relation is represented as 1 destination; member nodes are not double-counted."""
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/features/?category=transit")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("features", data)
        features = data["features"]

        # Expected transit destinations:
        # 1 logical station (Noida Metro Station) + 1 standalone bus stop = 2 destinations
        self.assertEqual(len(features), 2)

        station_feat = next((f for f in features if f["properties"].get("is_logical_station")), None)
        self.assertIsNotNone(station_feat)
        self.assertEqual(station_feat["properties"]["osm_type"], "relation")
        self.assertEqual(station_feat["properties"]["osm_id"], 9001)
        self.assertEqual(station_feat["properties"]["entrance_count"], 2)
        self.assertEqual(station_feat["properties"]["members_count"], 3)

        # Verify child entrance member nodes (Gate 1, Gate 2) are not in the main feature set
        feature_osm_ids = [f["properties"]["osm_id"] for f in features]
        self.assertNotIn(90011, feature_osm_ids)  # Gate 1
        self.assertNotIn(90012, feature_osm_ids)  # Gate 2
        self.assertNotIn(90013, feature_osm_ids)  # Stop pos

        # Verify standalone bus stop is present
        self.assertIn(201, feature_osm_ids)

        # Verify explicit reconciliation in metadata
        self.assertEqual(data["metadata"]["logical_destinations_count"], 2)
        self.assertEqual(data["metadata"]["routing_targets_count"], 3)

    def test_features_geojson_category_filter(self):
        """Filtering by category returns only features of that canonical category."""
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/features/?category=parks")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["properties"]["category"], "parks")
        self.assertEqual(data["features"][0]["properties"]["osm_id"], 101)

    def test_features_geojson_access_filter(self):
        """Filtering by access level excludes non-matching access ratings."""
        # Hospital has access=customers; park has access=yes (public)
        resp_public = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/features/?access=public,permissive")
        self.assertEqual(resp_public.status_code, 200)
        features_public = resp_public.json()["features"]
        osm_ids_public = [f["properties"]["osm_id"] for f in features_public]
        self.assertIn(101, osm_ids_public)      # park is public
        self.assertNotIn(102, osm_ids_public)   # hospital is customers

        # Filter customers only
        resp_cust = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/features/?access=customers")
        self.assertEqual(resp_cust.status_code, 200)
        features_cust = resp_cust.json()["features"]
        osm_ids_cust = [f["properties"]["osm_id"] for f in features_cust]
        self.assertIn(102, osm_ids_cust)
        self.assertNotIn(101, osm_ids_cust)

    def test_transit_entrances_sublayer_endpoint(self):
        """GET /transit-entrances/ returns child access points with station linkage."""
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/transit-entrances/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("features", data)
        self.assertEqual(len(data["features"]), 2)  # 2 eligible gates

        gate_names = [f["properties"]["name"] for f in data["features"]]
        self.assertIn("Metro Gate 1", gate_names)
        self.assertIn("Metro Gate 2", gate_names)
        self.assertEqual(data["features"][0]["properties"]["station_id"], self.station_rel.pk)

    # -----------------------------------------------------------------------
    # 3. Feature and Population Grid Detail APIs
    # -----------------------------------------------------------------------

    def test_feature_detail_view_success_and_logical_station(self):
        """GET /features/<id>/ returns full inspection metadata and station structure."""
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/features/{self.station_rel.pk}/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["is_logical_station"])
        self.assertEqual(data["relation_id"], 9001)
        self.assertEqual(data["members_count"], 3)
        self.assertEqual(len(data["entrances"]), 2)
        self.assertEqual(len(data["excluded_members"]), 1)
        self.assertEqual(data["excluded_members"][0]["osm_id"], 90013)
        self.assertIn("stop_position", data["excluded_members"][0]["reason"])

    def test_feature_detail_view_not_found(self):
        """GET /features/999999/ returns 404."""
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/features/999999/")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("error", resp.json())

    def test_grid_cell_detail_view_success_and_zero_pop(self):
        """GET /grid/<id>/ distinguishes true zero population from NoData and includes dataset citation."""
        resp_pop = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/grid/{self.cell_populated.pk}/")
        self.assertEqual(resp_pop.status_code, 200)
        data_pop = resp_pop.json()
        self.assertEqual(data_pop["grid_key"], "cell_pop_1")
        self.assertEqual(data_pop["population_count"], 180.5)
        self.assertFalse(data_pop["is_zero_population"])
        self.assertFalse(data_pop["is_nodata"])
        self.assertIn("Schiavina et al. 2023", data_pop["dataset"]["citation"])

        # Check true zero population cell
        resp_zero = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/grid/{self.cell_zero.pk}/")
        self.assertEqual(resp_zero.status_code, 200)
        data_zero = resp_zero.json()
        self.assertTrue(data_zero["is_zero_population"])
        self.assertFalse(data_zero["is_nodata"])

    def test_grid_cell_detail_view_with_analysis_run(self):
        """GET /grid/<id>/?run_id=... embeds travel times and preserves unreachable null values."""
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/grid/{self.cell_populated.pk}/?run_id={self.run.pk}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIsNotNone(data["accessibility_result"])
        cat_res = data["accessibility_result"]["category_results"]
        self.assertEqual(cat_res["parks"]["min_duration_minutes"], 4.5)
        # Healthcare is unreachable: must be None / null, NEVER coerced to 0
        self.assertIsNone(cat_res["healthcare"]["min_duration_minutes"])
        self.assertEqual(cat_res["healthcare"]["status"], "unreachable")

    # -----------------------------------------------------------------------
    # 4. On-Demand Pedestrian Isochrone API
    # -----------------------------------------------------------------------

    @patch("apps.accessibility.api_views.pedestrian_isochrone")
    def test_isochrone_success(self, mock_iso):
        """Valid POST to isochrone returns GeoJSON FeatureCollection with contour metadata."""
        mock_iso.return_value = IsochroneResult(
            contours=[
                {
                    "type": "Feature",
                    "geometry": {"type": "Polygon", "coordinates": [[[77.365, 28.615], [77.368, 28.615], [77.368, 28.618], [77.365, 28.615]]]},
                    "properties": {"contour": 15, "fillColor": "#bf4040"},
                }
            ],
            geojson={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Polygon", "coordinates": [[[77.365, 28.615], [77.368, 28.615], [77.368, 28.618], [77.365, 28.615]]]},
                        "properties": {"contour": 15, "fillColor": "#bf4040"},
                    }
                ],
            },
            raw={},
        )

        resp = self.client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data=json.dumps({"origin": [77.367, 28.617], "contours_minutes": [15]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertIn("metadata", data)
        self.assertEqual(data["metadata"]["origin"], [77.367, 28.617])
        self.assertEqual(data["metadata"]["contours_minutes"], [15])
        self.assertIn("disclaimer", data["metadata"])
        mock_iso.assert_called_once_with(origin=(77.367, 28.617), contours_minutes=[15], timeout=15.0)

    def test_isochrone_rejects_get_request(self):
        """GET request to compute isochrone is rejected with 405 Method Not Allowed."""
        resp = self.client.get(f"/api/v1/study-areas/{self.study_area.slug}/isochrone/")
        self.assertEqual(resp.status_code, 405)

    def test_isochrone_rejects_malformed_json(self):
        """Invalid JSON payload returns 400."""
        resp = self.client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data="not-valid-json",
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "bad_json")

    def test_isochrone_rejects_missing_origin(self):
        """Missing or malformed origin coordinates returns 400."""
        resp = self.client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data=json.dumps({"contours_minutes": [10]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "invalid_origin")

    def test_isochrone_rejects_out_of_bounds_origin(self):
        """Origin far outside the StudyArea boundary returns 400 out_of_bounds."""
        # 12.97, 77.59 is Bangalore, far outside Noida Sector 62
        resp = self.client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data=json.dumps({"origin": [77.5946, 12.9716], "contours_minutes": [10]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "out_of_bounds")

    def test_isochrone_rejects_unsupported_contour_durations(self):
        """Contours outside the allow-list [5, 10, 15] are rejected with 400 invalid_contours."""
        resp = self.client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data=json.dumps({"origin": [77.367, 28.617], "contours_minutes": [30, 45]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "invalid_contours")

    @patch("apps.accessibility.api_views.pedestrian_isochrone")
    def test_isochrone_handles_valhalla_connection_error(self, mock_iso):
        """When Valhalla is unreachable, returns 503 service_unavailable."""
        mock_iso.side_effect = ValhallaConnectionError("Connection refused to Valhalla")
        resp = self.client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data=json.dumps({"origin": [77.367, 28.617], "contours_minutes": [5]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"]["code"], "service_unavailable")

    @patch("apps.accessibility.api_views.pedestrian_isochrone")
    def test_isochrone_handles_valhalla_timeout(self, mock_iso):
        """When routing times out, returns 503 service_unavailable."""
        mock_iso.side_effect = ValhallaTimeoutError("Timed out after 15s")
        resp = self.client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data=json.dumps({"origin": [77.367, 28.617], "contours_minutes": [10]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"]["code"], "service_unavailable")

    @patch("apps.accessibility.api_views.pedestrian_isochrone")
    def test_isochrone_handles_upstream_http_error(self, mock_iso):
        """When Valhalla returns HTTP 500/400, returns 502 routing_error."""
        mock_iso.side_effect = ValhallaHTTPError(500, "Valhalla internal routing error")
        resp = self.client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data=json.dumps({"origin": [77.367, 28.617], "contours_minutes": [15]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json()["error"]["code"], "routing_error")

    def test_isochrone_csrf_enforcement_for_browser_requests(self):
        """Browser requests without CSRF protection fail when CSRF check is enforced."""
        csrf_client = Client(enforce_csrf_checks=True)
        resp = csrf_client.post(
            f"/api/v1/study-areas/{self.study_area.slug}/isochrone/",
            data=json.dumps({"origin": [77.367, 28.617], "contours_minutes": [5]}),
            content_type="application/json",
        )
        # Without CSRF token, Django returns 403 Forbidden
        self.assertEqual(resp.status_code, 403)
