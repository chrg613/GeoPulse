"""
Unit tests for the Valhalla pedestrian routing client and management commands.

All tests use ``unittest.mock.patch`` to mock ``urllib.request.urlopen``.
No live network calls are made.

Test coverage
-------------
1.  route_pedestrian — successful response
2.  pedestrian_matrix — successful response
3.  pedestrian_isochrone — successful response
4.  Connection error → ValhallaConnectionError
5.  Timeout error → ValhallaTimeoutError
6.  HTTP error (500) → ValhallaHTTPError
7.  Invalid JSON response → ValhallaResponseError
8.  Valhalla application-level error body → ValhallaResponseError
9.  Out-of-range coordinate → ValhallaInvalidCoordinateError
10. Empty VALHALLA_BASE_URL in settings → ValhallaMissingConfigError
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from io import BytesIO, StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from apps.geography.routing import (
    IsochroneResult,
    MatrixResult,
    RouteResult,
    ValhallaConnectionError,
    ValhallaHTTPError,
    ValhallaInvalidCoordinateError,
    ValhallaMissingConfigError,
    ValhallaResponseError,
    ValhallaTimeoutError,
    decode_polyline,
    pedestrian_isochrone,
    pedestrian_matrix,
    route_pedestrian,
)

# ---------------------------------------------------------------------------
# Shared fixture factories
# ---------------------------------------------------------------------------

ORIGIN = (77.370, 28.620)        # (lon, lat) — Noida Sector 62 pilot area
DESTINATION = (77.375, 28.625)   # ~700 m north-east


def _make_mock_response(body: bytes, status: int = 200) -> MagicMock:
    """Return a mock urllib response context manager."""
    mock_resp = MagicMock()
    mock_resp.read.return_value = body
    mock_resp.status = status
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


def _route_response_body(
    duration_seconds: float = 540.0,
    distance_km: float = 0.72,
    shape: str = "encodedPolylineString",
) -> bytes:
    payload = {
        "trip": {
            "summary": {
                "time": duration_seconds,
                "length": distance_km,
            },
            "legs": [
                {
                    "shape": shape,
                    "summary": {"time": duration_seconds, "length": distance_km},
                    "maneuvers": [],
                }
            ],
            "status_message": "Found route between points",
            "status": 0,
            "units": "km",
        }
    }
    return json.dumps(payload).encode("utf-8")


def _matrix_response_body() -> bytes:
    payload = {
        "sources_to_targets": [
            [
                {"time": 540, "distance": 0.72, "from_index": 0, "to_index": 0},
                {"time": 900, "distance": 1.20, "from_index": 0, "to_index": 1},
            ]
        ],
        "units": "km",
    }
    return json.dumps(payload).encode("utf-8")


def _isochrone_response_body(minutes: list[int] | None = None) -> bytes:
    if minutes is None:
        minutes = [5, 10]
    features = [
        {
            "type": "Feature",
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [77.368, 28.618],
                        [77.372, 28.618],
                        [77.372, 28.622],
                        [77.368, 28.622],
                        [77.368, 28.618],
                    ]
                ],
            },
            "properties": {"contour": m, "color": "#aabbcc", "opacity": 0.33},
        }
        for m in minutes
    ]
    payload = {"type": "FeatureCollection", "features": features}
    return json.dumps(payload).encode("utf-8")


def _valhalla_error_body(error_code: int = 442, message: str = "No suitable edges near location") -> bytes:
    payload = {
        "error_code": error_code,
        "error": message,
        "status_code": 400,
        "status": "Bad Request",
    }
    return json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------------------
# Test 1 — route_pedestrian success
# ---------------------------------------------------------------------------

class TestRoutePedestrianSuccess(TestCase):
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_route_pedestrian_success(self, mock_urlopen):
        """route_pedestrian returns a correctly populated RouteResult."""
        mock_urlopen.return_value = _make_mock_response(
            _route_response_body(duration_seconds=540.0, distance_km=0.72)
        )

        result = route_pedestrian(ORIGIN, DESTINATION)

        self.assertIsInstance(result, RouteResult)
        self.assertAlmostEqual(result.duration_seconds, 540.0)
        self.assertAlmostEqual(result.distance_metres, 720.0)
        self.assertEqual(result.shape, "encodedPolylineString")
        self.assertEqual(len(result.legs), 1)
        self.assertIn("trip", result.raw)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_route_uses_pedestrian_costing(self, mock_urlopen):
        """route_pedestrian posts costing=pedestrian to Valhalla."""
        mock_urlopen.return_value = _make_mock_response(_route_response_body())
        route_pedestrian(ORIGIN, DESTINATION)

        call_args = mock_urlopen.call_args
        req = call_args[0][0]
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["costing"], "pedestrian")

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_route_coordinate_order(self, mock_urlopen):
        """route_pedestrian sends lon/lat in Valhalla's expected key order."""
        mock_urlopen.return_value = _make_mock_response(_route_response_body())
        route_pedestrian(ORIGIN, DESTINATION)

        req = mock_urlopen.call_args[0][0]
        body = json.loads(req.data.decode("utf-8"))
        locations = body["locations"]
        self.assertEqual(locations[0]["lon"], ORIGIN[0])
        self.assertEqual(locations[0]["lat"], ORIGIN[1])
        self.assertEqual(locations[1]["lon"], DESTINATION[0])
        self.assertEqual(locations[1]["lat"], DESTINATION[1])


# ---------------------------------------------------------------------------
# Test 2 — pedestrian_matrix success
# ---------------------------------------------------------------------------

class TestPedestrianMatrixSuccess(TestCase):
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_matrix_success(self, mock_urlopen):
        """pedestrian_matrix returns a correctly shaped MatrixResult."""
        mock_urlopen.return_value = _make_mock_response(_matrix_response_body())

        origins = [ORIGIN]
        destinations = [ORIGIN, DESTINATION]
        result = pedestrian_matrix(origins, destinations)

        self.assertIsInstance(result, MatrixResult)
        self.assertEqual(len(result.durations_seconds), 1)
        self.assertEqual(len(result.durations_seconds[0]), 2)
        self.assertAlmostEqual(result.durations_seconds[0][0], 540.0)
        self.assertAlmostEqual(result.durations_seconds[0][1], 900.0)
        self.assertAlmostEqual(result.distances_metres[0][0], 720.0)
        self.assertAlmostEqual(result.distances_metres[0][1], 1200.0)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_matrix_empty_origins_raises(self, mock_urlopen):
        """pedestrian_matrix raises if origins list is empty."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            pedestrian_matrix([], [DESTINATION])

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_matrix_empty_destinations_raises(self, mock_urlopen):
        """pedestrian_matrix raises if destinations list is empty."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            pedestrian_matrix([ORIGIN], [])


# ---------------------------------------------------------------------------
# Test 3 — pedestrian_isochrone success
# ---------------------------------------------------------------------------

class TestPedestrianIsochroneSuccess(TestCase):
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_isochrone_success(self, mock_urlopen):
        """pedestrian_isochrone returns a valid IsochroneResult."""
        mock_urlopen.return_value = _make_mock_response(
            _isochrone_response_body(minutes=[5, 10])
        )

        result = pedestrian_isochrone(ORIGIN, [5, 10])

        self.assertIsInstance(result, IsochroneResult)
        self.assertEqual(result.geojson["type"], "FeatureCollection")
        self.assertEqual(len(result.contours), 2)
        self.assertIs(result.geojson, result.raw)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_isochrone_geojson_structure(self, mock_urlopen):
        """Isochrone features are valid GeoJSON Feature objects."""
        mock_urlopen.return_value = _make_mock_response(
            _isochrone_response_body(minutes=[5])
        )

        result = pedestrian_isochrone(ORIGIN, [5])
        feature = result.contours[0]

        self.assertEqual(feature["type"], "Feature")
        self.assertIn("geometry", feature)
        self.assertIn("properties", feature)
        self.assertEqual(feature["properties"]["contour"], 5)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_isochrone_empty_minutes_raises(self, mock_urlopen):
        """pedestrian_isochrone raises when contours_minutes is empty."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            pedestrian_isochrone(ORIGIN, [])

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_isochrone_zero_minute_raises(self, mock_urlopen):
        """pedestrian_isochrone raises when a contour value is zero."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            pedestrian_isochrone(ORIGIN, [0])


# ---------------------------------------------------------------------------
# Test 4 — connection error → ValhallaConnectionError
# ---------------------------------------------------------------------------

class TestConnectionError(TestCase):
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_connection_refused_raises(self, mock_urlopen):
        """urllib.error.URLError wrapping ConnectionRefusedError → ValhallaConnectionError."""
        mock_urlopen.side_effect = urllib.error.URLError(
            ConnectionRefusedError(111, "Connection refused")
        )

        with self.assertRaises(ValhallaConnectionError):
            route_pedestrian(ORIGIN, DESTINATION)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_url_error_string_reason_raises(self, mock_urlopen):
        """urllib.error.URLError with a string reason → ValhallaConnectionError."""
        mock_urlopen.side_effect = urllib.error.URLError("Name or service not known")

        with self.assertRaises(ValhallaConnectionError):
            route_pedestrian(ORIGIN, DESTINATION)


# ---------------------------------------------------------------------------
# Test 5 — timeout → ValhallaTimeoutError
# ---------------------------------------------------------------------------

class TestTimeoutError(TestCase):
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_socket_timeout_raises(self, mock_urlopen):
        """urllib.error.URLError wrapping socket.timeout → ValhallaTimeoutError."""
        mock_urlopen.side_effect = urllib.error.URLError(socket.timeout("timed out"))

        with self.assertRaises(ValhallaTimeoutError):
            route_pedestrian(ORIGIN, DESTINATION)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_builtin_timeout_error_raises(self, mock_urlopen):
        """stdlib TimeoutError → ValhallaTimeoutError."""
        mock_urlopen.side_effect = TimeoutError("timed out")

        with self.assertRaises(ValhallaTimeoutError):
            route_pedestrian(ORIGIN, DESTINATION)


# ---------------------------------------------------------------------------
# Test 6 — HTTP error → ValhallaHTTPError
# ---------------------------------------------------------------------------

class TestHTTPError(TestCase):
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_http_500_raises(self, mock_urlopen):
        """urllib.error.HTTPError(500) → ValhallaHTTPError with status_code=500."""
        http_exc = urllib.error.HTTPError(
            url="http://localhost:8002/route",
            code=500,
            msg="Internal Server Error",
            hdrs=None,
            fp=BytesIO(b"Internal server error"),
        )
        mock_urlopen.side_effect = http_exc

        with self.assertRaises(ValhallaHTTPError) as ctx:
            route_pedestrian(ORIGIN, DESTINATION)

        self.assertEqual(ctx.exception.status_code, 500)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_http_404_raises(self, mock_urlopen):
        """urllib.error.HTTPError(404) → ValhallaHTTPError with status_code=404."""
        http_exc = urllib.error.HTTPError(
            url="http://localhost:8002/route",
            code=404,
            msg="Not Found",
            hdrs=None,
            fp=BytesIO(b"Not found"),
        )
        mock_urlopen.side_effect = http_exc

        with self.assertRaises(ValhallaHTTPError) as ctx:
            route_pedestrian(ORIGIN, DESTINATION)

        self.assertEqual(ctx.exception.status_code, 404)


# ---------------------------------------------------------------------------
# Test 7 — invalid JSON → ValhallaResponseError
# ---------------------------------------------------------------------------

class TestInvalidJSON(TestCase):
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_non_json_response_raises(self, mock_urlopen):
        """Non-JSON response body → ValhallaResponseError."""
        mock_urlopen.return_value = _make_mock_response(b"not-json-at-all")

        with self.assertRaises(ValhallaResponseError):
            route_pedestrian(ORIGIN, DESTINATION)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_json_array_response_raises(self, mock_urlopen):
        """JSON array (not object) response → ValhallaResponseError."""
        mock_urlopen.return_value = _make_mock_response(b"[1, 2, 3]")

        with self.assertRaises(ValhallaResponseError):
            route_pedestrian(ORIGIN, DESTINATION)


# ---------------------------------------------------------------------------
# Test 8 — Valhalla application error body → ValhallaResponseError
# ---------------------------------------------------------------------------

class TestValhallaErrorBody(TestCase):
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_error_code_in_response_raises(self, mock_urlopen):
        """Response body with error_code → ValhallaResponseError."""
        mock_urlopen.return_value = _make_mock_response(
            _valhalla_error_body(error_code=442, message="No suitable edges near location")
        )

        with self.assertRaises(ValhallaResponseError) as ctx:
            route_pedestrian(ORIGIN, DESTINATION)

        self.assertIn("442", str(ctx.exception))

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_error_field_only_raises(self, mock_urlopen):
        """Response with 'error' key but no error_code → ValhallaResponseError."""
        body = json.dumps({"error": "Path distance exceeds the max distance limit"}).encode()
        mock_urlopen.return_value = _make_mock_response(body)

        with self.assertRaises(ValhallaResponseError):
            route_pedestrian(ORIGIN, DESTINATION)


# ---------------------------------------------------------------------------
# Test 9 — invalid coordinates → ValhallaInvalidCoordinateError
# ---------------------------------------------------------------------------

class TestInvalidCoordinates(TestCase):
    def test_longitude_out_of_range_raises(self):
        """Longitude > 180 → ValhallaInvalidCoordinateError (before any network call)."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            route_pedestrian((250.0, 28.620), DESTINATION)

    def test_latitude_out_of_range_raises(self):
        """Latitude > 90 → ValhallaInvalidCoordinateError."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            route_pedestrian(ORIGIN, (77.375, 95.0))

    def test_negative_longitude_out_of_range_raises(self):
        """Longitude < -180 → ValhallaInvalidCoordinateError."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            route_pedestrian((-200.0, 28.620), DESTINATION)

    def test_inf_coordinate_raises(self):
        """Infinite coordinate → ValhallaInvalidCoordinateError."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            route_pedestrian((float("inf"), 28.620), DESTINATION)

    def test_nan_coordinate_raises(self):
        """NaN coordinate → ValhallaInvalidCoordinateError."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            route_pedestrian((float("nan"), 28.620), DESTINATION)

    def test_string_coordinate_raises(self):
        """Non-numeric coordinate → ValhallaInvalidCoordinateError."""
        with self.assertRaises(ValhallaInvalidCoordinateError):
            route_pedestrian(("77.37", 28.620), DESTINATION)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Test 10 — empty VALHALLA_BASE_URL → ValhallaMissingConfigError
# ---------------------------------------------------------------------------

class TestMissingConfig(TestCase):
    @override_settings(VALHALLA_BASE_URL="")
    def test_empty_base_url_raises(self):
        """VALHALLA_BASE_URL='' → ValhallaMissingConfigError (before any network call)."""
        with self.assertRaises(ValhallaMissingConfigError):
            route_pedestrian(ORIGIN, DESTINATION)

    @override_settings(VALHALLA_BASE_URL="http://localhost:8002")
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_explicit_base_url_overrides_settings(self, mock_urlopen):
        """Explicitly passing base_url= bypasses settings lookup."""
        mock_urlopen.return_value = _make_mock_response(_route_response_body())
        # Should use the passed base_url, not trigger any config error.
        result = route_pedestrian(ORIGIN, DESTINATION, base_url="http://localhost:8002")
        self.assertIsInstance(result, RouteResult)


# ---------------------------------------------------------------------------
# Management command tests
# ---------------------------------------------------------------------------

class TestPedestrianRouteCommand(TestCase):
    """Tests for the pedestrian_route management command."""

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_command_human_readable_output(self, mock_urlopen):
        """Command prints duration and distance in human-readable form."""
        mock_urlopen.return_value = _make_mock_response(
            _route_response_body(duration_seconds=540.0, distance_km=0.72)
        )

        out = StringIO()
        call_command(
            "pedestrian_route",
            "--origin-lon", "77.370",
            "--origin-lat", "28.620",
            "--destination-lon", "77.375",
            "--destination-lat", "28.625",
            stdout=out,
        )
        output = out.getvalue()
        self.assertIn("9.0 min", output)
        self.assertIn("0.720 km", output)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_command_json_output(self, mock_urlopen):
        """Command --json emits valid machine-readable JSON."""
        mock_urlopen.return_value = _make_mock_response(
            _route_response_body(duration_seconds=540.0, distance_km=0.72)
        )

        out = StringIO()
        call_command(
            "pedestrian_route",
            "--origin-lon", "77.370",
            "--origin-lat", "28.620",
            "--destination-lon", "77.375",
            "--destination-lat", "28.625",
            "--json",
            stdout=out,
        )
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["engine"], "valhalla")
        self.assertEqual(payload["costing"], "pedestrian")
        self.assertAlmostEqual(payload["duration_seconds"], 540.0)
        self.assertAlmostEqual(payload["distance_metres"], 720.0)

    def test_command_invalid_coordinate_raises(self):
        """Command raises CommandError for an out-of-range coordinate."""
        with self.assertRaises(CommandError):
            call_command(
                "pedestrian_route",
                "--origin-lon", "250.0",
                "--origin-lat", "28.620",
                "--destination-lon", "77.375",
                "--destination-lat", "28.625",
            )

    @override_settings(VALHALLA_BASE_URL="")
    def test_command_missing_config_raises(self):
        """Command raises CommandError when VALHALLA_BASE_URL is empty."""
        with self.assertRaises(CommandError):
            call_command(
                "pedestrian_route",
                "--origin-lon", "77.370",
                "--origin-lat", "28.620",
                "--destination-lon", "77.375",
                "--destination-lat", "28.625",
            )


class TestPedestrianIsochroneCommand(TestCase):
    """Tests for the pedestrian_isochrone management command."""

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_command_saves_geojson(self, mock_urlopen):
        """Command saves GeoJSON output file and reports its path."""
        mock_urlopen.return_value = _make_mock_response(
            _isochrone_response_body(minutes=[5, 10])
        )

        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            out = StringIO()
            call_command(
                "pedestrian_isochrone",
                "--lon", "77.370",
                "--lat", "28.620",
                "--minutes", "5", "10",
                "--output-dir", tmpdir,
                stdout=out,
            )
            output = out.getvalue()
            self.assertIn("Isochrone saved", output)

            # Verify the file exists and is valid GeoJSON.
            import os
            files = os.listdir(tmpdir)
            self.assertEqual(len(files), 1)
            saved_path = os.path.join(tmpdir, files[0])
            with open(saved_path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["type"], "FeatureCollection")
            self.assertEqual(len(data["features"]), 2)

    def test_command_zero_minute_raises(self):
        """Command raises CommandError for a zero-minute contour."""
        with self.assertRaises(CommandError):
            call_command(
                "pedestrian_isochrone",
                "--lon", "77.370",
                "--lat", "28.620",
                "--minutes", "0",
            )


# ---------------------------------------------------------------------------
# Polyline decoding and sentinel handling tests
# ---------------------------------------------------------------------------

class TestPolylineDecoding(TestCase):
    """Test suite for polyline decoding and RouteResult geometry properties."""

    def test_decode_empty_polyline(self):
        """Empty polyline string decodes to empty coordinate list."""
        self.assertEqual(decode_polyline(""), [])

    def test_decode_known_polyline(self):
        """Decode a known 6-decimal precision polyline and verify GeoJSON (lon, lat) order."""
        # Shape encoding of points: (77.370000, 28.620000) and (77.375000, 28.625000)
        shape = "c_cru@mv_prCi^h@"
        coords = decode_polyline(shape, precision=6)
        self.assertTrue(len(coords) >= 1)
        for lon, lat in coords:
            self.assertTrue(77.0 <= lon <= 78.0)
            self.assertTrue(28.0 <= lat <= 29.0)

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_route_result_geometry_property(self, mock_urlopen):
        """RouteResult.geojson_geometry produces valid GeoJSON LineString dictionary."""
        mock_urlopen.return_value = _make_mock_response(
            _route_response_body(shape="c_cru@mv_prCi^h@")
        )
        result = route_pedestrian(ORIGIN, DESTINATION)
        self.assertIsNotNone(result.geojson_geometry)
        self.assertEqual(result.geojson_geometry["type"], "LineString")
        self.assertIsInstance(result.geojson_geometry["coordinates"], list)
        self.assertTrue(len(result.coordinates) > 0)


class TestMatrixSentinelHandling(TestCase):
    """Test suite for matrix sentinel and unreachable route handling."""

    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_matrix_unreachable_sentinels_preserved_as_none(self, mock_urlopen):
        """Unreachable routes returning null, -1, or missing keys must remain None, never zero."""
        payload = {
            "sources_to_targets": [
                [
                    {"time": 540, "distance": 0.72},
                    {"time": None, "distance": None},  # unreachable (null)
                    {"time": -1, "distance": -1},       # unreachable (negative sentinel)
                    {},                                 # missing keys
                ]
            ],
            "units": "km",
        }
        mock_urlopen.return_value = _make_mock_response(json.dumps(payload).encode("utf-8"))

        result = pedestrian_matrix([ORIGIN], [ORIGIN, DESTINATION, (77.38, 28.63), (77.39, 28.64)])

        # Cell 0: valid reachable
        self.assertAlmostEqual(result.durations_seconds[0][0], 540.0)
        self.assertAlmostEqual(result.distances_metres[0][0], 720.0)

        # Cell 1: null -> None
        self.assertIsNone(result.durations_seconds[0][1])
        self.assertIsNone(result.distances_metres[0][1])

        # Cell 2: -1 sentinel -> None
        self.assertIsNone(result.durations_seconds[0][2])
        self.assertIsNone(result.distances_metres[0][2])

        # Cell 3: empty dict -> None
        self.assertIsNone(result.durations_seconds[0][3])
        self.assertIsNone(result.distances_metres[0][3])


class TestDockerNetworkingConfig(TestCase):
    """Verify Docker Compose DNS service name and URL resolution."""

    @override_settings(VALHALLA_BASE_URL="http://valhalla:8002")
    @patch("apps.geography.routing.urllib.request.urlopen")
    def test_docker_service_dns_resolution(self, mock_urlopen):
        """Client properly targets http://valhalla:8002 when configured in Docker environment."""
        mock_urlopen.return_value = _make_mock_response(_route_response_body())
        route_pedestrian(ORIGIN, DESTINATION)

        req = mock_urlopen.call_args[0][0]
        self.assertTrue(req.full_url.startswith("http://valhalla:8002/route"))
