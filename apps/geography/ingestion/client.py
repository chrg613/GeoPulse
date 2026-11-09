"""HTTP client for querying Overpass API instances with bounded retries."""

import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from apps.geography.ingestion.constants import (
    DEFAULT_BACKOFF_FACTOR,
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_MAX_RETRIES,
    DEFAULT_OVERPASS_ENDPOINT,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_USER_AGENT,
)
from apps.geography.ingestion.exceptions import (
    OverpassClientError,
    OverpassPayloadTooLargeError,
    OverpassPermanentError,
    OverpassResponseInvalidError,
    OverpassTransientError,
)

logger = logging.getLogger(__name__)


class OverpassClient:
    """Robust, bounded HTTP client for the OpenStreetMap Overpass API.

    Features:
    - Strict finite socket connect/read timeout.
    - Descriptive User-Agent header.
    - Chunked response reading to prevent unbounded memory consumption.
    - Bounded exponential backoff retries for transient errors (429, 502, 503, 504, timeout).
    - Respects 'Retry-After' header if present.
    - Immediate failure on client/syntax errors (400, 401, 403, 404, 422) without retrying.
    - Validation of JSON payload structure and Overpass runtime remarks.
    """

    def __init__(
        self,
        endpoint: str = DEFAULT_OVERPASS_ENDPOINT,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.endpoint = endpoint
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.max_response_bytes = max_response_bytes
        self.sleeper = sleeper

    def _read_bounded_body(self, response: Any) -> bytes:
        """Stream chunks from the response up to max_response_bytes."""
        chunks: list[bytes] = []
        total_bytes = 0
        chunk_size = 65536  # 64 KiB chunks

        while True:
            chunk = response.read(chunk_size)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > self.max_response_bytes:
                raise OverpassPayloadTooLargeError(
                    f"Overpass response exceeded maximum allowed payload size "
                    f"({self.max_response_bytes} bytes). Total read so far: {total_bytes} bytes."
                )
            chunks.append(chunk)

        return b"".join(chunks)

    def _parse_retry_after(self, headers: Any) -> float | None:
        """Parse Retry-After header value in seconds if present."""
        if not headers:
            return None
        header_val = headers.get("Retry-After")
        if not header_val:
            return None
        try:
            val = float(header_val)
            if val > 0:
                return min(val, 120.0)  # Bound sleep to at most 120s
        except (ValueError, TypeError):
            pass
        return None

    def query(self, query_str: str) -> tuple[dict[str, Any], bytes]:
        """Execute an Overpass QL query against the endpoint.

        Args:
            query_str: The raw Overpass QL query text.

        Returns:
            tuple[dict[str, Any], bytes]: (parsed_json_dict, raw_response_bytes)

        Raises:
            OverpassPermanentError: On 400 or other non-retryable client errors.
            OverpassTransientError: When transient server/rate errors exhaust retries.
            OverpassPayloadTooLargeError: When response size exceeds budget.
            OverpassResponseInvalidError: When response is not valid JSON.
        """
        post_data = urllib.parse.urlencode({"data": query_str}).encode("utf-8")
        headers = {
            "User-Agent": self.user_agent,
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "Accept": "application/json",
        }

        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(
                self.endpoint, data=post_data, headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw_bytes = self._read_bounded_body(resp)

                # Validate JSON decode
                try:
                    data = json.loads(raw_bytes.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    snippet = raw_bytes[:200].decode("utf-8", errors="replace")
                    raise OverpassResponseInvalidError(
                        f"Response is not valid JSON: {exc}. Preview: {snippet}"
                    ) from exc

                from apps.geography.ingestion.parser import validate_overpass_payload
                validate_overpass_payload(data)

                # Check if Overpass embedded a runtime error / timeout in the JSON remark
                remark = str(data.get("remark", "")).lower()
                if "runtime error" in remark or "timed out" in remark:
                    if attempt < self.max_retries:
                        sleep_time = self.backoff_factor * (2**attempt)
                        logger.warning(
                            "Overpass query returned runtime error remark (%s). "
                            "Retrying in %.1fs (attempt %d/%d)...",
                            data.get("remark"),
                            sleep_time,
                            attempt + 1,
                            self.max_retries,
                        )
                        self.sleeper(sleep_time)
                        continue
                    else:
                        raise OverpassTransientError(
                            f"Overpass server-side runtime error: {data.get('remark')}"
                        )

                return data, raw_bytes

            except urllib.error.HTTPError as exc:
                status_code = exc.code
                headers = exc.headers

                # Permanent client errors - NEVER retry
                if status_code in (400, 401, 403, 404, 422):
                    try:
                        err_body = exc.read(2048).decode(
                            "utf-8", errors="replace"
                        )
                    except Exception:
                        err_body = ""
                    raise OverpassPermanentError(
                        f"Overpass permanent client error HTTP {status_code} ({exc.reason}): {err_body}"
                    ) from exc

                # Transient server / rate-limiting errors - retry with backoff
                if status_code in (429, 502, 503, 504):
                    if attempt < self.max_retries:
                        retry_after = self._parse_retry_after(headers)
                        sleep_time = (
                            retry_after
                            if retry_after is not None
                            else (self.backoff_factor * (2**attempt))
                        )
                        logger.warning(
                            "Overpass HTTP %d (%s). Retrying in %.1fs (attempt %d/%d)...",
                            status_code,
                            exc.reason,
                            sleep_time,
                            attempt + 1,
                            self.max_retries,
                        )
                        self.sleeper(sleep_time)
                        continue
                    else:
                        raise OverpassTransientError(
                            f"Overpass transient HTTP {status_code} ({exc.reason}) "
                            f"exhausted all {self.max_retries} retries."
                        ) from exc

                # Other HTTP errors
                raise OverpassClientError(
                    f"Unexpected HTTP {status_code} from Overpass ({exc.reason})"
                ) from exc

            except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
                if attempt < self.max_retries:
                    sleep_time = self.backoff_factor * (2**attempt)
                    logger.warning(
                        "Overpass network timeout/error: %s. Retrying in %.1fs (attempt %d/%d)...",
                        exc,
                        sleep_time,
                        attempt + 1,
                        self.max_retries,
                    )
                    self.sleeper(sleep_time)
                    continue
                else:
                    raise OverpassTransientError(
                        f"Overpass network connection failed after {self.max_retries} retries: {exc}"
                    ) from exc

        raise OverpassTransientError(
            f"Overpass query failed after {self.max_retries} retries."
        )
