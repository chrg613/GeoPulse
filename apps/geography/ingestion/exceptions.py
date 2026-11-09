"""Custom exception hierarchy for OSM ingestion."""


class IngestionError(Exception):
    """Base exception for all OSM ingestion pipeline failures."""


class StudyAreaNotFoundError(IngestionError):
    """Raised when the specified study area cannot be found in the database."""


class OverpassClientError(IngestionError):
    """Base exception for Overpass API client communication failures."""


class OverpassPermanentError(OverpassClientError):
    """Raised on 4xx client errors or malformed queries that must not be retried."""


class OverpassTransientError(OverpassClientError):
    """Raised when transient errors (429, 502, 503, 504, timeout) exhaust all retries."""


class OverpassPayloadTooLargeError(OverpassClientError):
    """Raised when response payload exceeds the configured maximum byte budget."""


class OverpassResponseInvalidError(OverpassClientError):
    """Raised when Overpass returns an unparseable or corrupted payload."""


class GeometryReconstructionError(IngestionError):
    """Raised when geometry cannot be reconstructed into valid spatial types."""


class IngestionDatabaseError(IngestionError):
    """Raised when database transaction fails unexpectedly during upsert."""
