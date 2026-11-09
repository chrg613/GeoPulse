"""Tests for OverpassClient network communication, retries, and error handling."""

import io
import json
import urllib.error
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.geography.ingestion.client import OverpassClient
from apps.geography.ingestion.exceptions import (
    OverpassPayloadTooLargeError,
    OverpassPermanentError,
    OverpassResponseInvalidError,
    OverpassTransientError,
)


class DummyHTTPResponse:
    def __init__(self, body_bytes: bytes, headers: dict | None = None, code: int = 200):
        self.stream = io.BytesIO(body_bytes)
        self.headers = headers or {}
        self.code = code

    def read(self, size: int = -1):
        return self.stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


class OverpassClientTests(SimpleTestCase):
    def setUp(self):
        self.sleep_calls: list[float] = []

        def mock_sleep(seconds: float):
            self.sleep_calls.append(seconds)

        self.mock_sleep = mock_sleep
        self.client = OverpassClient(
            endpoint="https://overpass-mock.local/api/interpreter",
            timeout=10.0,
            max_retries=2,
            backoff_factor=1.0,
            max_response_bytes=1024,  # 1 KiB limit for tests
            sleeper=self.mock_sleep,
        )

    @patch("urllib.request.urlopen")
    def test_query_success_first_attempt(self, mock_urlopen):
        payload = {"version": 0.6, "elements": [{"type": "node", "id": 1}]}
        body_bytes = json.dumps(payload).encode("utf-8")
        mock_urlopen.return_value = DummyHTTPResponse(body_bytes)

        data, raw_bytes = self.client.query("node(1); out geom;")

        self.assertEqual(data["version"], 0.6)
        self.assertEqual(raw_bytes, body_bytes)
        self.assertEqual(len(self.sleep_calls), 0)
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("urllib.request.urlopen")
    def test_retry_on_429_too_many_requests_then_succeed(self, mock_urlopen):
        payload = {"version": 0.6, "elements": []}
        success_response = DummyHTTPResponse(json.dumps(payload).encode("utf-8"))

        http_429 = urllib.error.HTTPError(
            url="https://overpass-mock.local",
            code=429,
            msg="Too Many Requests",
            hdrs={"Retry-After": "3.5"},
            fp=io.BytesIO(b"Rate limit exceeded"),
        )

        mock_urlopen.side_effect = [http_429, success_response]

        data, raw_bytes = self.client.query("node(1);")

        self.assertEqual(data["elements"], [])
        self.assertEqual(mock_urlopen.call_count, 2)
        # Verify respected Retry-After value
        self.assertEqual(self.sleep_calls, [3.5])

    @patch("urllib.request.urlopen")
    def test_retry_on_504_gateway_timeout(self, mock_urlopen):
        payload = {"version": 0.6, "elements": []}
        success_response = DummyHTTPResponse(json.dumps(payload).encode("utf-8"))

        http_504 = urllib.error.HTTPError(
            url="https://overpass-mock.local",
            code=504,
            msg="Gateway Timeout",
            hdrs={},
            fp=io.BytesIO(b"Gateway Timeout"),
        )

        mock_urlopen.side_effect = [http_504, success_response]

        data, _ = self.client.query("node(1);")
        self.assertEqual(data["elements"], [])
        self.assertEqual(mock_urlopen.call_count, 2)
        # Exponential backoff without Retry-After: backoff_factor * (2 ** 0) = 1.0
        self.assertEqual(self.sleep_calls, [1.0])

    @patch("urllib.request.urlopen")
    def test_permanent_400_bad_request_fails_immediately_without_retry(self, mock_urlopen):
        http_400 = urllib.error.HTTPError(
            url="https://overpass-mock.local",
            code=400,
            msg="Bad Request",
            hdrs={},
            fp=io.BytesIO(b"Query syntax error at line 1"),
        )
        mock_urlopen.side_effect = http_400

        with self.assertRaises(OverpassPermanentError) as ctx:
            self.client.query("invalid query syntax")

        self.assertIn("HTTP 400", str(ctx.exception))
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(len(self.sleep_calls), 0)

    @patch("urllib.request.urlopen")
    def test_transient_errors_exhaust_retries(self, mock_urlopen):
        http_503 = urllib.error.HTTPError(
            url="https://overpass-mock.local",
            code=503,
            msg="Service Unavailable",
            hdrs={},
            fp=io.BytesIO(b"Service Unavailable"),
        )
        # Fails all attempts (1 initial + 2 retries = 3 calls)
        mock_urlopen.side_effect = [http_503, http_503, http_503]

        with self.assertRaises(OverpassTransientError) as ctx:
            self.client.query("node(1);")

        self.assertIn("exhausted all 2 retries", str(ctx.exception))
        self.assertEqual(mock_urlopen.call_count, 3)
        self.assertEqual(self.sleep_calls, [1.0, 2.0])

    @patch("urllib.request.urlopen")
    def test_response_exceeding_max_bytes_raises_error(self, mock_urlopen):
        # Limit is 1024 bytes; return 2000 bytes
        big_body = b"A" * 2000
        mock_urlopen.return_value = DummyHTTPResponse(big_body)

        with self.assertRaises(OverpassPayloadTooLargeError) as ctx:
            self.client.query("node(1);")

        self.assertIn("exceeded maximum allowed payload size", str(ctx.exception))

    @patch("urllib.request.urlopen")
    def test_invalid_json_raises_response_invalid_error(self, mock_urlopen):
        html_error = b"<html><head><title>Error</title></head><body>502 Bad Gateway</body></html>"
        mock_urlopen.return_value = DummyHTTPResponse(html_error)

        with self.assertRaises(OverpassResponseInvalidError):
            self.client.query("node(1);")
