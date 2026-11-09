"""OpenStreetMap ingestion package for GeoPulse."""

from apps.geography.ingestion.classifier import classify_tags, extract_feature_name
from apps.geography.ingestion.client import OverpassClient
from apps.geography.ingestion.exceptions import (
    GeometryReconstructionError,
    IngestionDatabaseError,
    IngestionError,
    OverpassClientError,
    OverpassPayloadTooLargeError,
    OverpassPermanentError,
    OverpassResponseInvalidError,
    OverpassTransientError,
    StudyAreaNotFoundError,
)
from apps.geography.ingestion.parser import (
    ParsedFeature,
    SkippedElement,
    parse_overpass_elements,
    validate_coordinate,
    validate_overpass_payload,
)
from apps.geography.ingestion.query import (
    build_overpass_query,
    compute_query_hash,
    get_overpass_bbox_from_geos_extent,
)
from apps.geography.ingestion.service import IngestionResult, OSMIngestionService

__all__ = [
    "OSMIngestionService",
    "IngestionResult",
    "OverpassClient",
    "build_overpass_query",
    "compute_query_hash",
    "get_overpass_bbox_from_geos_extent",
    "classify_tags",
    "extract_feature_name",
    "parse_overpass_elements",
    "validate_coordinate",
    "validate_overpass_payload",
    "ParsedFeature",
    "SkippedElement",
    "IngestionError",
    "StudyAreaNotFoundError",
    "OverpassClientError",
    "OverpassPermanentError",
    "OverpassTransientError",
    "OverpassPayloadTooLargeError",
    "OverpassResponseInvalidError",
    "GeometryReconstructionError",
    "IngestionDatabaseError",
]
