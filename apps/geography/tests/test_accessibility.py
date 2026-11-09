"""
Unit tests for the pedestrian accessibility analysis engine (Sprint 5 & 5.1).

All tests use ``unittest.mock.patch`` to mock ``urllib.request.urlopen``
(the underlying HTTP transport used by ``routing.pedestrian_matrix``).
No live Valhalla or external network calls are made.

Test coverage
-------------
1.  Cumulative thresholds:
    - 4-minute feature appears in 5-, 10-, and 15-minute bands.
    - 7-minute feature appears in 10- and 15-minute bands (not 5-minute).
    - 17-minute valid route classified as BEYOND_MAX_THRESHOLD, not unroutable.
    - Exact threshold boundary inclusion (<= 300s included in <=5min).
    - Category aggregation accuracy across cumulative bands.
2.  Unroutable vs. beyond threshold:
    - Null matrix response values classified as UNROUTABLE (not zero).
    - Sentinel / negative values in matrix classified as UNROUTABLE.
3.  Invalid candidate handling:
    - None geometry handled safely as INVALID_CANDIDATE.
    - Empty geometry returns None candidate.
    - Unsupported geometry type (e.g. GeometryCollection) returns None candidate.
4.  Diagnostics & Statuses:
    - Total candidates, successfully routed, beyond threshold, unroutable, invalid counts.
    - JSON serialization contains every status string.
    - JSON feature dictionaries contain all required fields.
5.  Empty datasets:
    - Empty database returns valid result with 0 counts without error.
6.  Routing candidate geometry strategies:
    - Point geometry uses mapped coordinates directly.
    - Polygon uses point_on_surface (not centroid).
    - LineString uses midpoint at 50% arc length.
7.  Snap distance warnings:
    - Excessive snap (>300m) sets snap_warning=True and triggers diagnostic warning.
    - Snap within threshold leaves snap_warning=False.
8.  Access policy:
    - "exclude_private" filters private features.
    - "all" includes all features regardless of access tags.
9.  Transit disclaimer:
    - Transit warning included when transit features exist.
10. Coordinate validation:
    - Out-of-range longitude raises ValhallaInvalidCoordinateError.
    - Out-of-range latitude raises ValhallaInvalidCoordinateError.
    - Valid coordinates pass validation cleanly.
11. Matrix batching:
    - Destination count > MATRIX_BATCH_SIZE triggers multiple matrix batches.
"""

from __future__ import annotations

import json
from io import StringIO
from unittest.mock import MagicMock, patch

from django.contrib.gis.geos import LineString, Point, Polygon
from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.geography.accessibility import (
    MATRIX_BATCH_SIZE,
    MAX_ACCEPTABLE_SNAP_METRES,
    AccessCandidate,
    AccessibilityResult,
    ExcludedMember,
    FeatureAccessResult,
    LogicalTransitDestination,
    ReachabilityStatus,
    ThresholdBand,
    _routing_candidate,
    analyze_accessibility,
    classify_station_member,
    extract_station_access_candidates,
)
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember
from apps.geography.routing import ValhallaInvalidCoordinateError


# ---------------------------------------------------------------------------
# Shared fixture factories
# ---------------------------------------------------------------------------

ORIGIN = (77.370, 28.620)  # (lon, lat) — Noida Sector 62
_VALHALLA_URL = "http://testserver:8002"


def _make_import_batch(**kwargs) -> ImportBatch:
    defaults = dict(
        source_kind=ImportBatch.SourceKind.OVERPASS,
        source_url="https://overpass-api.de/api/interpreter",
        status=ImportBatch.Status.SUCCEEDED,
        feature_count=1,
    )
    defaults.update(kwargs)
    return ImportBatch.objects.create(**defaults)


def _make_feature(
    batch: ImportBatch,
    *,
    osm_type: str = OSMFeature.OSMType.NODE,
    osm_id: int = 1,
    category: str = OSMFeature.Category.PARKS,
    feature_class: str = "leisure=park",
    name: str = "Test Park",
    tags: dict | None = None,
    geometry=None,
) -> OSMFeature:
    if geometry is None:
        geometry = Point(77.370, 28.620, srid=4326)
    if tags is None:
        tags = {}
    return OSMFeature.objects.create(
        osm_type=osm_type,
        osm_id=osm_id,
        category=category,
        feature_class=feature_class,
        name=name,
        tags=tags,
        geometry=geometry,
        source_batch=batch,
    )


def _matrix_response(
    durations: list[float | None],
    distances: list[float | None],
    snapped_coords: list[tuple[float, float] | None] | None = None,
) -> bytes:
    """Build a Valhalla-style sources_to_targets response body."""
    cells = []
    targets = []
    for i, (d, dist) in enumerate(zip(durations, distances)):
        if d is None or dist is None:
            cell = {"time": None, "distance": None}
        else:
            cell = {"time": d, "distance": dist}

        if snapped_coords and i < len(snapped_coords) and snapped_coords[i]:
            slon, slat = snapped_coords[i]
            cell["to_lon"] = slon
            cell["to_lat"] = slat
            targets.append({"lon": slon, "lat": slat})
        else:
            targets.append({"lon": 77.370, "lat": 28.620})

        cells.append(cell)

    payload = {
        "sources": [{"lon": ORIGIN[0], "lat": ORIGIN[1]}],
        "targets": targets,
        "sources_to_targets": [cells],
    }
    return json.dumps(payload).encode("utf-8")


def _mock_urlopen(response_body: bytes, status: int = 200):
    """Return a context-manager mock for urllib.request.urlopen."""
    mock_resp = MagicMock()
    mock_resp.read.return_value = response_body
    mock_resp.status = status
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


# ---------------------------------------------------------------------------
# Test Suites
# ---------------------------------------------------------------------------


class TestCumulativeThresholds(TestCase):
    """Test cumulative reachability semantics (Sprint 5.1)."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()
        self.f_4min = _make_feature(
            self.batch,
            osm_id=101,
            name="A 4min Park",
            category=OSMFeature.Category.PARKS,
            geometry=Point(77.370, 28.620, srid=4326),
        )
        self.f_7min = _make_feature(
            self.batch,
            osm_id=102,
            name="B 7min Park",
            category=OSMFeature.Category.PARKS,
            geometry=Point(77.371, 28.621, srid=4326),
        )
        self.f_17min = _make_feature(
            self.batch,
            osm_id=103,
            name="C 17min Park",
            category=OSMFeature.Category.PARKS,
            geometry=Point(77.380, 28.630, srid=4326),
        )

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_cumulative_threshold_inclusion(self, mock_urlopen) -> None:
        """
        A 4-minute feature must appear in all three bands (5, 10, 15).
        A 7-minute feature must appear in 10- and 15-minute bands.
        A 17-minute feature must appear in beyond_max_threshold.
        """
        body = _matrix_response(
            durations=[240.0, 420.0, 1020.0],
            distances=[0.3, 0.55, 1.4],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5, 10, 15])

        band5 = result.bands[0]
        band10 = result.bands[1]
        band15 = result.bands[2]

        ids_5 = {f.osm_id for f in band5.features}
        ids_10 = {f.osm_id for f in band10.features}
        ids_15 = {f.osm_id for f in band15.features}

        self.assertIn(101, ids_5, "4-minute feature must be in 5-min threshold")
        self.assertIn(101, ids_10, "4-minute feature must be in 10-min threshold")
        self.assertIn(101, ids_15, "4-minute feature must be in 15-min threshold")

        self.assertNotIn(102, ids_5, "7-minute feature must NOT be in 5-min threshold")
        self.assertIn(102, ids_10, "7-minute feature must be in 10-min threshold")
        self.assertIn(102, ids_15, "7-minute feature must be in 15-min threshold")

        self.assertNotIn(103, ids_5)
        self.assertNotIn(103, ids_10)
        self.assertNotIn(103, ids_15)

        beyond_ids = {f.osm_id for f in result.beyond_max_threshold}
        self.assertIn(103, beyond_ids, "17-minute feature must be in beyond_max_threshold")

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_exact_threshold_boundary_inclusion(self, mock_urlopen) -> None:
        """Duration exactly equal to threshold (300.0s) is included in <=5min band."""
        body = _matrix_response(
            durations=[300.0, 301.0, 600.0],
            distances=[0.4, 0.41, 0.8],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5, 10])
        ids_5 = {f.osm_id for f in result.bands[0].features}
        self.assertIn(101, ids_5, "Exactly 300s must be included in <=5min threshold")
        self.assertNotIn(102, ids_5, "301s must NOT be included in <=5min threshold")

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_category_aggregation(self, mock_urlopen) -> None:
        """counts_by_category reflects features within cumulative threshold."""
        body = _matrix_response(
            durations=[200.0, 500.0, 1200.0],
            distances=[0.25, 0.65, 1.6],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5, 10, 15])
        self.assertEqual(result.bands[0].counts_by_category.get("parks", 0), 1)
        self.assertEqual(result.bands[1].counts_by_category.get("parks", 0), 2)
        self.assertEqual(result.bands[2].counts_by_category.get("parks", 0), 2)


class TestUnroutableAndSentinelHandling(TestCase):
    """Test distinction between unroutable and valid routes."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()
        self.feat = _make_feature(
            self.batch,
            osm_id=201,
            name="Unreachable Feature",
            geometry=Point(77.370, 28.620, srid=4326),
        )

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_null_matrix_response_becomes_unroutable(self, mock_urlopen) -> None:
        """Null time in matrix becomes unroutable with duration_seconds=None (not 0)."""
        body = _matrix_response(durations=[None], distances=[None])
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5, 10, 15])

        f = result.features[0]
        self.assertIn(f.status, (ReachabilityStatus.UNROUTABLE, ReachabilityStatus.UNSNAPPABLE))
        self.assertIsNone(f.duration_seconds)
        self.assertIsNone(f.distance_metres)

        for band in result.bands:
            self.assertEqual(len(band.features), 0)
        self.assertEqual(len(result.beyond_max_threshold), 0)

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_negative_sentinel_matrix_response_becomes_unroutable(self, mock_urlopen) -> None:
        """Negative sentinel (-1) time from Valhalla is parsed as None (unroutable)."""
        payload = {
            "sources": [{"lon": ORIGIN[0], "lat": ORIGIN[1]}],
            "targets": [{"lon": 77.370, "lat": 28.620}],
            "sources_to_targets": [[{"time": -1, "distance": -1}]],
        }
        mock_urlopen.return_value = _mock_urlopen(json.dumps(payload).encode("utf-8"))

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5])
        f = result.features[0]
        self.assertIsNone(f.duration_seconds)
        self.assertIn(f.status, (ReachabilityStatus.UNROUTABLE, ReachabilityStatus.UNSNAPPABLE))


class TestInvalidCandidateHandling(TestCase):
    """Test identification of invalid candidate geometries."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()
        self.valid_feat = _make_feature(
            self.batch,
            osm_id=301,
            name="Valid Feature",
            geometry=Point(77.370, 28.620, srid=4326),
        )

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.accessibility._routing_candidate")
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_failed_candidate_prep_becomes_invalid_candidate(
        self, mock_urlopen, mock_cand
    ) -> None:
        """When _routing_candidate returns None, feature is classified as INVALID_CANDIDATE."""
        mock_cand.return_value = None

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5, 10, 15])

        self.assertEqual(len(result.invalid_candidates), 1)
        inv = result.invalid_candidates[0]
        self.assertEqual(inv.osm_id, 301)
        self.assertEqual(inv.status, ReachabilityStatus.INVALID_CANDIDATE)
        self.assertIsNone(inv.routing_candidate)
        self.assertIsNone(inv.duration_seconds)
        mock_urlopen.assert_not_called()

    def test_empty_geometry_becomes_invalid_candidate(self) -> None:
        """Empty geometry returns None from _routing_candidate."""
        from unittest.mock import MagicMock as MM
        feat = MM(spec=OSMFeature)
        mock_geom = MM()
        mock_geom.empty = True
        feat.geometry = mock_geom
        self.assertIsNone(_routing_candidate(feat))

    def test_unsupported_geometry_type_returns_none(self) -> None:
        """Unsupported geometry type returns None candidate."""
        from unittest.mock import MagicMock as MM
        feat = MM(spec=OSMFeature)
        mock_geom = MM()
        mock_geom.empty = False
        mock_geom.geom_type = "GeometryCollection"
        feat.geometry = mock_geom
        self.assertIsNone(_routing_candidate(feat))


class TestEmptyDataset(TestCase):
    """Test analysis over an empty database."""

    def test_empty_database_returns_clean_result(self) -> None:
        """When no features exist, analysis returns empty bands with 0 counts."""
        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5, 10, 15])

        self.assertEqual(result.total_candidates, 0)
        self.assertEqual(result.successfully_routed_count, 0)
        self.assertEqual(result.reachable_within_threshold_count, 0)
        self.assertEqual(len(result.beyond_max_threshold), 0)
        self.assertEqual(len(result.unroutable), 0)
        self.assertEqual(len(result.invalid_candidates), 0)
        for band in result.bands:
            self.assertEqual(len(band.features), 0)


class TestJsonSerializationAllStatuses(TestCase):
    """Test that all ReachabilityStatus values serialize properly to JSON."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()
        _make_feature(self.batch, osm_id=401, name="A Near", geometry=Point(77.370, 28.620, srid=4326))
        _make_feature(self.batch, osm_id=402, name="B Far", geometry=Point(77.371, 28.621, srid=4326))
        _make_feature(self.batch, osm_id=403, name="C Null", geometry=Point(77.372, 28.622, srid=4326))

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_json_contains_all_diagnostic_and_status_fields(self, mock_urlopen) -> None:
        """JSON output contains diagnostics, statuses, and cumulative summary."""
        body = _matrix_response(
            durations=[200.0, 1200.0, None],
            distances=[0.25, 1.6, None],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        out = StringIO()
        call_command(
            "analyze_accessibility",
            "--lon", "77.370",
            "--lat", "28.620",
            "--json",
            stdout=out,
        )
        data = json.loads(out.getvalue())

        self.assertIn("diagnostics", data)
        diag = data["diagnostics"]
        self.assertEqual(diag["total_candidates"], 3)
        self.assertEqual(diag["successfully_routed"], 2)
        self.assertEqual(diag["reachable_within_max_threshold"], 1)
        self.assertEqual(diag["beyond_max_threshold"], 1)
        self.assertGreaterEqual(diag["unroutable"] + diag["unsnappable"], 1)

        statuses = {f["status"] for f in data["features"]}
        self.assertIn(ReachabilityStatus.REACHABLE_WITHIN_THRESHOLD, statuses)
        self.assertIn(ReachabilityStatus.BEYOND_MAX_THRESHOLD, statuses)

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_json_features_have_required_fields(self, mock_urlopen) -> None:
        """Each feature dictionary in JSON contains all documented fields."""
        body = _matrix_response(durations=[100.0, 200.0, 300.0], distances=[0.1, 0.2, 0.3])
        mock_urlopen.return_value = _mock_urlopen(body)

        out = StringIO()
        call_command(
            "analyze_accessibility",
            "--lon", "77.370",
            "--lat", "28.620",
            "--json",
            stdout=out,
        )
        data = json.loads(out.getvalue())

        required_feature_fields = {
            "osm_id", "osm_type", "name", "category", "feature_class",
            "duration_seconds", "duration_minutes",
            "distance_metres", "access_level", "status",
            "geometry_type", "routing_candidate", "snap_warning",
        }
        for feat in data["features"]:
            missing = required_feature_fields - set(feat.keys())
            self.assertFalse(missing, f"Feature missing fields: {missing}")


class TestRoutingCandidateStrategies(TestCase):
    """Test geometry candidate derivation strategies."""

    def test_point_geometry_candidate(self) -> None:
        """Point geometry candidate uses its own coordinates directly."""
        pt = Point(77.370, 28.620, srid=4326)
        from unittest.mock import MagicMock as MM
        feat = MM(spec=OSMFeature)
        feat.geometry = pt

        candidate = _routing_candidate(feat)
        self.assertIsNotNone(candidate)
        self.assertAlmostEqual(candidate[0], 77.370, places=5)
        self.assertAlmostEqual(candidate[1], 28.620, places=5)

    def test_polygon_uses_point_on_surface(self) -> None:
        """Polygon routing candidate must equal point_on_surface coordinates."""
        poly = Polygon(
            ((77.370, 28.620), (77.372, 28.620), (77.372, 28.622),
             (77.370, 28.622), (77.370, 28.620)),
            srid=4326,
        )
        from unittest.mock import MagicMock as MM
        feat = MM(spec=OSMFeature)
        feat.geometry = poly

        candidate = _routing_candidate(feat)
        self.assertIsNotNone(candidate)
        pt = poly.point_on_surface
        self.assertAlmostEqual(candidate[0], pt.x, places=5)
        self.assertAlmostEqual(candidate[1], pt.y, places=5)

    def test_linestring_candidate_is_midpoint(self) -> None:
        """LineString candidate is the arc-length midpoint at 50%."""
        ls = LineString(
            ((77.370, 28.620), (77.371, 28.620), (77.372, 28.620)),
            srid=4326,
        )
        from unittest.mock import MagicMock as MM
        feat = MM(spec=OSMFeature)
        feat.geometry = ls

        candidate = _routing_candidate(feat)
        self.assertIsNotNone(candidate)
        expected = ls.interpolate_normalized(0.5)
        self.assertAlmostEqual(candidate[0], expected.x, places=5)
        self.assertAlmostEqual(candidate[1], expected.y, places=5)


class TestSnapDistanceWarnings(TestCase):
    """Test snap distance threshold warning detection."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()
        self.feat = _make_feature(
            self.batch,
            osm_id=501,
            geometry=Point(77.370, 28.620, srid=4326),
        )

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_snap_warning_flag_when_exceeding_threshold(self, mock_urlopen) -> None:
        """When Valhalla snaps > MAX_ACCEPTABLE_SNAP_METRES, snap_warning=True."""
        snapped_lon = 77.370 + 0.005  # ~400m away
        snapped_lat = 28.620
        body = _matrix_response(
            durations=[200.0],
            distances=[0.4],
            snapped_coords=[(snapped_lon, snapped_lat)],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5])
        f = result.features[0]
        self.assertTrue(f.snap_warning)
        self.assertGreater(f.snap_distance_metres, MAX_ACCEPTABLE_SNAP_METRES)

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_no_snap_warning_when_snap_within_threshold(self, mock_urlopen) -> None:
        """When Valhalla snaps within MAX_ACCEPTABLE_SNAP_METRES, snap_warning=False."""
        snapped_lon = 77.370 + 0.0001  # ~10m away
        snapped_lat = 28.620
        body = _matrix_response(
            durations=[200.0],
            distances=[0.4],
            snapped_coords=[(snapped_lon, snapped_lat)],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5])
        f = result.features[0]
        self.assertFalse(f.snap_warning)


class TestAccessPolicyFiltering(TestCase):
    """Test access policy filtering."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()
        self.f_pub = _make_feature(self.batch, osm_id=601, name="Public Park", tags={})
        self.f_priv = _make_feature(self.batch, osm_id=602, name="Private Club", tags={"access": "private"})

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_exclude_private_filters_private_feature(self, mock_urlopen) -> None:
        """exclude_private policy excludes private features."""
        body = _matrix_response(durations=[100.0], distances=[0.1])
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, access_policy="exclude_private")
        ids = {f.osm_id for f in result.features}
        self.assertIn(601, ids)
        self.assertNotIn(602, ids)

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_all_policy_includes_private_features(self, mock_urlopen) -> None:
        """all policy includes private features."""
        body = _matrix_response(durations=[100.0, 200.0], distances=[0.1, 0.2])
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, access_policy="all")
        ids = {f.osm_id for f in result.features}
        self.assertIn(601, ids)
        self.assertIn(602, ids)


class TestTransitRawWarning(TestCase):
    """Test raw transit element warning preservation."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()
        _make_feature(
            self.batch,
            osm_id=701,
            category=OSMFeature.Category.TRANSIT,
            feature_class="highway=bus_stop",
        )

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_transit_warning_present(self, mock_urlopen) -> None:
        """Transit results include the raw element warning."""
        body = _matrix_response(durations=[100.0], distances=[0.1])
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN)
        transit_warnings = [w for w in result.warnings if "TRANSIT NOTE" in w.upper()]
        self.assertTrue(transit_warnings)


class TestCoordinateValidation(TestCase):
    """Test coordinate range validation."""

    def test_invalid_longitude_raises(self) -> None:
        with self.assertRaises(ValhallaInvalidCoordinateError):
            analyze_accessibility(origin=(200.0, 28.0))

    def test_invalid_latitude_raises(self) -> None:
        with self.assertRaises(ValhallaInvalidCoordinateError):
            analyze_accessibility(origin=(77.0, 100.0))

    def test_valid_coordinate_does_not_raise(self) -> None:
        import apps.geography.routing as routing_module
        routing_module._validate_coordinate(77.370, 28.620, "origin")


class TestMatrixBatching(TestCase):
    """Test chunked matrix requests for large destination sets."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()
        self.dest_count = MATRIX_BATCH_SIZE + 5
        for i in range(self.dest_count):
            _make_feature(
                self.batch,
                osm_id=900 + i,
                name=f"Feature {i}",
                geometry=Point(77.370 + i * 0.0001, 28.620, srid=4326),
            )

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_multiple_matrix_calls_for_large_destination_set(self, mock_urlopen) -> None:
        """When destination count exceeds MATRIX_BATCH_SIZE, multiple HTTP requests are made."""
        def side_effect(request, timeout=None):
            body = request.data
            payload = json.loads(body.decode("utf-8"))
            n_targets = len(payload["targets"])
            resp_body = _matrix_response(
                durations=[120.0] * n_targets,
                distances=[0.15] * n_targets,
            )
            return _mock_urlopen(resp_body)

        mock_urlopen.side_effect = side_effect

        result = analyze_accessibility(
            ORIGIN,
            thresholds_minutes=[5],
            max_features=self.dest_count + 10,
        )

        self.assertGreater(mock_urlopen.call_count, 1)
        self.assertEqual(len(result.features), self.dest_count)


class TestLogicalTransitAggregationNoidaSector62(TestCase):
    """
    Test stop-area aggregation on Noida Sector 62 (relation 9679125).

    Verifies:
    - 7 members classified into 4 subway entrances and 3 excluded (centroid + stops).
    - Metro station counted as 1 logical destination instead of 7 independent features.
    - Walking time is minimum across legitimate pedestrian entrances (Gate 1).
    - Verbatim role strings preserved.
    - Member features excluded from standalone results.
    """

    def setUp(self) -> None:
        self.batch = _make_import_batch()

        # Parent stop_area relation
        self.rel_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=9679125,
            name="Noida Sector 62",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            tags={
                "colour": "#4169E1",
                "name": "Noida Sector 62",
                "public_transport": "stop_area",
                "type": "public_transport",
            },
            geometry=None,
            source_batch=self.batch,
        )

        # 1. Station centroid
        self.node_centroid = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=6539894863,
            name="Noida Sector 62",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=station",
            tags={"name": "Noida Sector 62", "public_transport": "station", "railway": "station"},
            geometry=Point(77.3735554, 28.6169878, srid=4326),
            source_batch=self.batch,
        )

        # 2 & 3. Track stop positions
        self.node_stop1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=4267878882,
            name="Noida Sector 62",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_position",
            tags={"name": "Noida Sector 62", "public_transport": "stop_position", "railway": "stop"},
            geometry=Point(77.3735554, 28.6169878, srid=4326),
            source_batch=self.batch,
        )
        self.node_stop2 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=5777613716,
            name="Noida Sector 62",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_position",
            tags={"name": "Noida Sector 62", "public_transport": "stop_position", "railway": "stop"},
            geometry=Point(77.3735554, 28.6169878, srid=4326),
            source_batch=self.batch,
        )

        # 4, 5, 6, 7. Entrances & Lifts
        self.node_gate1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=13644854431,
            name="Noida Sector 62 Metro Station Gate Number 1",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            tags={"name": "Noida Sector 62 Metro Station Gate Number 1", "railway": "subway_entrance", "ref": "1"},
            geometry=Point(77.3734062, 28.6171549, srid=4326),
            source_batch=self.batch,
        )
        self.node_gate2 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=13644854452,
            name="Noida Sector 62 Metro Station Gate Number 2",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            tags={"name": "Noida Sector 62 Metro Station Gate Number 2", "railway": "subway_entrance", "ref": "2"},
            geometry=Point(77.3734062, 28.6168695, srid=4326),
            source_batch=self.batch,
        )
        self.node_lift3 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=13644854467,
            name="Noida Sector 62 Metro Station Lift Number 3",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            tags={"name": "Noida Sector 62 Metro Station Lift Number 3", "railway": "subway_entrance", "highway": "elevator", "ref": "3"},
            geometry=Point(77.3735554, 28.6171549, srid=4326),
            source_batch=self.batch,
        )
        self.node_lift4 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=13644854457,
            name="Noida Sector 62 Metro Station Lift Number 4",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            tags={"name": "Noida Sector 62 Metro Station Lift Number 4", "railway": "subway_entrance", "highway": "elevator", "ref": "4"},
            geometry=Point(77.3735554, 28.6168695, srid=4326),
            source_batch=self.batch,
        )

        # Create OSMRelationMember records
        members_data = [
            ("node", 6539894863, "", 0, self.node_centroid.geometry, self.node_centroid),
            ("node", 4267878882, "stop", 1, self.node_stop1.geometry, self.node_stop1),
            ("node", 5777613716, "stop", 2, self.node_stop2.geometry, self.node_stop2),
            ("node", 13644854431, "", 3, self.node_gate1.geometry, self.node_gate1),
            ("node", 13644854452, "", 4, self.node_gate2.geometry, self.node_gate2),
            ("node", 13644854467, "", 5, self.node_lift3.geometry, self.node_lift3),
            ("node", 13644854457, "", 6, self.node_lift4.geometry, self.node_lift4),
        ]
        self.members = [
            OSMRelationMember.objects.create(
                relation=self.rel_feat,
                member_type=mtype,
                member_ref=mref,
                role=role,
                sequence=seq,
                geometry=geom,
                member_feature=mf,
                member_tags=mf.tags,
            )
            for mtype, mref, role, seq, geom, mf in members_data
        ]

    def test_member_classification(self) -> None:
        """Verify each of the 7 members is classified correctly."""
        candidates, excluded = extract_station_access_candidates(self.members)
        self.assertEqual(len(candidates), 4)
        self.assertEqual(len(excluded), 3)

        # Centroid excluded
        c_exc = [e for e in excluded if e.osm_id == 6539894863][0]
        self.assertEqual(c_exc.reason, "station_centroid")

        # Stop positions excluded
        s1_exc = [e for e in excluded if e.osm_id == 4267878882][0]
        self.assertEqual(s1_exc.reason, "stop_position")
        self.assertEqual(s1_exc.role, "stop")

        s2_exc = [e for e in excluded if e.osm_id == 5777613716][0]
        self.assertEqual(s2_exc.reason, "stop_position")

        # Entrances present
        c_ids = {c.osm_id for c in candidates}
        self.assertEqual(c_ids, {13644854431, 13644854452, 13644854467, 13644854457})

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_aggregation_end_to_end_minimum_walking_time(self, mock_urlopen) -> None:
        """
        Routing to 4 entrances: Gate 1 is closest (360s = 6min).
        Metro station is represented as exactly 1 facility with 360s travel time.
        """
        # Durations for 4 targets: Gate 1=360s (6min), Gate 2=480s (8min), Lift 3=420s (7min), Lift 4=540s (9min)
        body = _matrix_response(
            durations=[360.0, 480.0, 420.0, 540.0],
            distances=[250.0, 350.0, 300.0, 400.0],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5, 10, 15])

        # Exactly 1 destination evaluated (not 7 or 8!)
        self.assertEqual(result.total_candidates, 1)
        self.assertEqual(len(result.features), 1)

        st_feat = result.features[0]
        self.assertEqual(st_feat.osm_type, "relation")
        self.assertEqual(st_feat.osm_id, 9679125)
        self.assertEqual(st_feat.name, "Noida Sector 62")
        self.assertEqual(st_feat.category, OSMFeature.Category.TRANSIT)
        self.assertEqual(st_feat.duration_seconds, 360.0)
        self.assertEqual(st_feat.duration_minutes, 6.0)
        self.assertEqual(st_feat.status, ReachabilityStatus.REACHABLE_WITHIN_THRESHOLD)

        # Cumulative bands: <=5min: 0, <=10min: 1, <=15min: 1
        self.assertEqual(len(result.bands[0].features), 0)  # <= 5min
        self.assertEqual(len(result.bands[1].features), 1)  # <= 10min
        self.assertEqual(len(result.bands[2].features), 1)  # <= 15min

        # Inspect LogicalTransitDestination detail
        self.assertEqual(len(result.logical_transit_destinations), 1)
        st = result.logical_transit_destinations[0]
        self.assertEqual(st.relation_osm_id, 9679125)
        self.assertIsNotNone(st.best_candidate)
        self.assertEqual(st.best_candidate.osm_id, 13644854431)
        self.assertIn("Gate Number 1", st.best_candidate.name)
        self.assertEqual(st.min_duration_seconds, 360.0)
        self.assertEqual(st.diagnostic_status, "ok")
        self.assertEqual(len(st.access_candidates), 4)
        self.assertEqual(len(st.excluded_members), 3)

        # Check serialization
        d = result.to_dict()
        self.assertIn("logical_transit_destinations", d)
        self.assertEqual(len(d["logical_transit_destinations"]), 1)
        st_dict = d["logical_transit_destinations"][0]
        self.assertEqual(st_dict["name"], "Noida Sector 62")
        self.assertEqual(st_dict["min_duration_minutes"], 6.0)
        self.assertEqual(st_dict["access_candidates_count"], 4)
        self.assertEqual(st_dict["excluded_members_count"], 3)


class TestLogicalTransitAggregationNoidaElectronicCity(TestCase):
    """Test stop-area aggregation on Noida Electronic City (relation 9679131)."""

    def setUp(self) -> None:
        self.batch = _make_import_batch()

        self.rel_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=9679131,
            name="Noida Electronic City",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            tags={"name": "Noida Electronic City", "public_transport": "stop_area", "type": "public_transport"},
            geometry=None,
            source_batch=self.batch,
        )

        self.node_centroid = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=6539894868,
            name="Noida Electronic City",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=station",
            tags={"name": "Noida Electronic City", "public_transport": "station", "railway": "station"},
            geometry=Point(77.3746654, 28.6277724, srid=4326),
            source_batch=self.batch,
        )
        self.node_stop1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=6325711755,
            name="Noida Electronic City",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_position",
            tags={"name": "Noida Electronic City", "public_transport": "stop_position", "railway": "stop"},
            geometry=Point(77.3746654, 28.6277724, srid=4326),
            source_batch=self.batch,
        )
        self.node_stop2 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=6325711756,
            name="Noida Electronic City",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_position",
            tags={"name": "Noida Electronic City", "public_transport": "stop_position", "railway": "stop"},
            geometry=Point(77.3746654, 28.6277724, srid=4326),
            source_batch=self.batch,
        )
        self.node_ent1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=7151095178,
            name="Noida Electronic City Entrance 1",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            tags={"name": "Noida Electronic City", "railway": "subway_entrance", "ref": "1"},
            geometry=Point(77.3745000, 28.6275000, srid=4326),
            source_batch=self.batch,
        )
        self.node_ent3 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=7151095177,
            name="Noida Electronic City Entrance 3",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            tags={"name": "Noida Electronic City", "railway": "subway_entrance", "ref": "3"},
            geometry=Point(77.3748000, 28.6280000, srid=4326),
            source_batch=self.batch,
        )

        members_data = [
            ("node", 6539894868, "", 0, self.node_centroid.geometry, self.node_centroid),
            ("node", 6325711755, "stop", 1, self.node_stop1.geometry, self.node_stop1),
            ("node", 6325711756, "stop", 2, self.node_stop2.geometry, self.node_stop2),
            ("node", 7151095177, "", 3, self.node_ent3.geometry, self.node_ent3),
            ("node", 7151095178, "", 4, self.node_ent1.geometry, self.node_ent1),
        ]
        self.members = [
            OSMRelationMember.objects.create(
                relation=self.rel_feat,
                member_type=mtype,
                member_ref=mref,
                role=role,
                sequence=seq,
                geometry=geom,
                member_feature=mf,
                member_tags=mf.tags,
            )
            for mtype, mref, role, seq, geom, mf in members_data
        ]

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_electronic_city_reaches_within_5min(self, mock_urlopen) -> None:
        """Ref 1 is reachable in 240s (4 min), placing station in <=5min band."""
        # 2 entrances routed: Entrance 3=400s, Entrance 1=240s
        body = _matrix_response(
            durations=[400.0, 240.0],
            distances=[300.0, 180.0],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, thresholds_minutes=[5, 10, 15])
        self.assertEqual(result.total_candidates, 1)

        st = result.logical_transit_destinations[0]
        self.assertEqual(st.min_duration_seconds, 240.0)
        self.assertEqual(st.best_candidate.osm_id, 7151095178)
        self.assertEqual(len(st.access_candidates), 2)
        self.assertEqual(len(st.excluded_members), 3)

        # In <= 5min band
        self.assertEqual(len(result.bands[0].features), 1)


class TestStopAreaNoEligibleEntrances(TestCase):
    """
    Test a stop-area relation that has only track stop positions and centroid,
    and no mapped pedestrian entrances.
    """

    def setUp(self) -> None:
        self.batch = _make_import_batch()

        self.rel_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=8888,
            name="Entrance-less Station",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            tags={"name": "Entrance-less Station", "public_transport": "stop_area"},
            geometry=None,
            source_batch=self.batch,
        )
        self.node_stop = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=88881,
            name="Track Stop",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_position",
            tags={"public_transport": "stop_position", "railway": "stop"},
            geometry=Point(77.37, 28.62, srid=4326),
            source_batch=self.batch,
        )
        self.node_centroid = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=88882,
            name="Station Centroid",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=station",
            tags={"public_transport": "station", "railway": "station"},
            geometry=Point(77.37, 28.62, srid=4326),
            source_batch=self.batch,
        )

        OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="node",
            member_ref=88881,
            role="stop",
            sequence=0,
            geometry=self.node_stop.geometry,
            member_feature=self.node_stop,
            member_tags=self.node_stop.tags,
        )
        OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="node",
            member_ref=88882,
            role="",
            sequence=1,
            geometry=self.node_centroid.geometry,
            member_feature=self.node_centroid,
            member_tags=self.node_centroid.tags,
        )

    def test_no_eligible_access_candidates_reported_explicitly(self) -> None:
        """
        When no entrances exist, the relation reports 'no_eligible_access_candidates'
        without inventing a centroid entrance.
        """
        result = analyze_accessibility(ORIGIN)

        self.assertEqual(len(result.logical_transit_destinations), 1)
        st = result.logical_transit_destinations[0]
        self.assertEqual(st.diagnostic_status, "no_eligible_access_candidates")
        self.assertEqual(st.status, ReachabilityStatus.INVALID_CANDIDATE)
        self.assertIsNone(st.best_candidate)
        self.assertIsNone(st.min_duration_seconds)
        self.assertEqual(len(st.access_candidates), 0)
        self.assertEqual(len(st.excluded_members), 2)

        # Classified as invalid candidate
        self.assertEqual(len(result.invalid_candidates), 1)
        self.assertEqual(result.invalid_candidates[0].osm_id, 8888)


class TestTransitAggregationPrioritization(TestCase):
    """
    Test that explicit pedestrian entrances take precedence over platforms.
    """

    def setUp(self) -> None:
        self.batch = _make_import_batch()

        self.rel_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=7777,
            name="Mixed Station",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            tags={"name": "Mixed Station", "public_transport": "stop_area"},
            geometry=None,
            source_batch=self.batch,
        )
        # Platform node
        self.m_platform = OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="node",
            member_ref=7771,
            role="platform",
            sequence=0,
            geometry=Point(77.371, 28.621, srid=4326),
            member_tags={"public_transport": "platform"},
        )
        # Subway entrance node
        self.m_entrance = OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="node",
            member_ref=7772,
            role="",
            sequence=1,
            geometry=Point(77.372, 28.622, srid=4326),
            member_tags={"railway": "subway_entrance", "name": "Gate A"},
        )

    def test_entrance_subsumes_platform(self) -> None:
        """When an explicit entrance exists, platform members are subsumed."""
        candidates, excluded = extract_station_access_candidates(
            [self.m_platform, self.m_entrance]
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].osm_id, 7772)
        self.assertEqual(candidates[0].candidate_type, "subway_entrance")

        self.assertEqual(len(excluded), 1)
        self.assertEqual(excluded[0].osm_id, 7771)
        self.assertEqual(excluded[0].reason, "subsumed_by_explicit_entrances")


class TestTransitAggregationPlatformFallback(TestCase):
    """
    Test that when NO explicit entrance exists, Point platforms can serve
    as access points (e.g. for bus stops).
    """

    def setUp(self) -> None:
        self.batch = _make_import_batch()

        self.rel_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=6666,
            name="Bus Stop Area",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            tags={"name": "Bus Stop Area", "public_transport": "stop_area"},
            geometry=None,
            source_batch=self.batch,
        )
        self.m_plat1 = OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="node",
            member_ref=6661,
            role="platform",
            sequence=0,
            geometry=Point(77.371, 28.621, srid=4326),
            member_tags={"highway": "bus_stop", "public_transport": "platform", "name": "Northbound"},
        )
        self.m_plat2 = OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="node",
            member_ref=6662,
            role="platform",
            sequence=1,
            geometry=Point(77.372, 28.622, srid=4326),
            member_tags={"highway": "bus_stop", "public_transport": "platform", "name": "Southbound"},
        )

    def test_point_platforms_eligible_when_no_entrances(self) -> None:
        candidates, excluded = extract_station_access_candidates([self.m_plat1, self.m_plat2])
        self.assertEqual(len(candidates), 2)
        self.assertEqual(len(excluded), 0)
        self.assertEqual({c.osm_id for c in candidates}, {6661, 6662})


class TestWayPlatformExcluded(TestCase):
    """
    Test Rule 7: Do not blindly route to arbitrary platform midpoints on ways.
    """

    def setUp(self) -> None:
        self.batch = _make_import_batch()

        self.rel_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=5555,
            name="Train Station Area",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            tags={"name": "Train Station Area", "public_transport": "stop_area"},
            geometry=None,
            source_batch=self.batch,
        )
        # Platform way
        self.m_way_plat = OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="way",
            member_ref=5551,
            role="platform",
            sequence=0,
            geometry=LineString((77.370, 28.620), (77.372, 28.622), srid=4326),
            member_tags={"railway": "platform"},
        )

    def test_way_platform_is_excluded(self) -> None:
        candidates, excluded = extract_station_access_candidates([self.m_way_plat])
        self.assertEqual(len(candidates), 0)
        self.assertEqual(len(excluded), 1)
        self.assertEqual(excluded[0].reason, "arbitrary_platform_midpoint")


class TestTransitAggregationWithStandaloneBusStops(TestCase):
    """
    Test that standalone bus stops remain independent and are not subsumed.
    """

    def setUp(self) -> None:
        self.batch = _make_import_batch()

        # Station relation with 1 entrance member
        self.rel_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=4444,
            name="Sector Metro",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            tags={"name": "Sector Metro", "public_transport": "stop_area"},
            geometry=None,
            source_batch=self.batch,
        )
        self.ent_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=44441,
            name="Sector Metro Gate",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            tags={"railway": "subway_entrance"},
            geometry=Point(77.371, 28.621, srid=4326),
            source_batch=self.batch,
        )
        OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="node",
            member_ref=44441,
            role="",
            sequence=0,
            geometry=self.ent_feat.geometry,
            member_feature=self.ent_feat,
            member_tags=self.ent_feat.tags,
        )

        # 2 Standalone bus stops (not in any relation)
        self.bus1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=44491,
            name="Standalone Bus Stop 1",
            category=OSMFeature.Category.TRANSIT,
            feature_class="highway=bus_stop",
            geometry=Point(77.375, 28.625, srid=4326),
            source_batch=self.batch,
        )
        self.bus2 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=44492,
            name="Standalone Bus Stop 2",
            category=OSMFeature.Category.TRANSIT,
            feature_class="highway=bus_stop",
            geometry=Point(77.376, 28.626, srid=4326),
            source_batch=self.batch,
        )

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_standalone_bus_stops_remain_independent(self, mock_urlopen) -> None:
        # 3 targets routed: 2 standalone bus stops + 1 station entrance
        body = _matrix_response(
            durations=[180.0, 240.0, 300.0],
            distances=[150.0, 200.0, 250.0],
        )
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN)

        # 3 features total: 2 bus stops + 1 metro station (member entrance is not independent)
        self.assertEqual(result.total_candidates, 3)
        self.assertEqual(len(result.features), 3)

        ids = {f.osm_id for f in result.features}
        self.assertIn(44491, ids)
        self.assertIn(44492, ids)
        self.assertIn(4444, ids)
        # Member entrance itself is NOT in standalone features
        self.assertNotIn(44441, ids)


class TestAggregateTransitFlagBackwardCompatibility(TestCase):
    """
    Test aggregate_transit=False preserves previous behaviour.
    """

    def setUp(self) -> None:
        self.batch = _make_import_batch()

        self.rel_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=3333,
            name="Raw Relation",
            category=OSMFeature.Category.TRANSIT,
            feature_class="public_transport=stop_area",
            tags={"name": "Raw Relation", "public_transport": "stop_area"},
            geometry=None,
            source_batch=self.batch,
        )
        self.node_feat = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=33331,
            name="Member Node",
            category=OSMFeature.Category.TRANSIT,
            feature_class="railway=subway_entrance",
            tags={"railway": "subway_entrance"},
            geometry=Point(77.371, 28.621, srid=4326),
            source_batch=self.batch,
        )
        OSMRelationMember.objects.create(
            relation=self.rel_feat,
            member_type="node",
            member_ref=33331,
            role="",
            sequence=0,
            geometry=self.node_feat.geometry,
            member_feature=self.node_feat,
            member_tags=self.node_feat.tags,
        )

    @override_settings(VALHALLA_BASE_URL=_VALHALLA_URL)
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_unaggregated_mode(self, mock_urlopen) -> None:
        body = _matrix_response(durations=[180.0], distances=[150.0])
        mock_urlopen.return_value = _mock_urlopen(body)

        result = analyze_accessibility(ORIGIN, aggregate_transit=False)

        # When unaggregated, the relation is an invalid candidate (null geom) and the node is independent
        self.assertEqual(result.total_candidates, 2)
        self.assertEqual(len(result.invalid_candidates), 1)
        self.assertEqual(result.invalid_candidates[0].osm_id, 3333)
        self.assertEqual(len(result.logical_transit_destinations), 0)
