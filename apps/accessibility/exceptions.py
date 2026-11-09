"""Custom exception hierarchy for the accessibility / population ingestion pipeline."""


class PopulationIngestionError(Exception):
    """Base exception for all population raster ingestion failures."""


class RasterFileNotFoundError(PopulationIngestionError):
    """Raised when the specified raster file does not exist on disk."""


class RasterChecksumMismatchError(PopulationIngestionError):
    """Raised when the SHA-256 of the raster file does not match the expected value."""


class RasterCRSError(PopulationIngestionError):
    """Raised when the raster CRS is unrecognised or incompatible."""


class RasterNoValidCellsError(PopulationIngestionError):
    """Raised when clipping the raster to the study area yields zero valid pixels."""


class StudyAreaNotFoundError(PopulationIngestionError):
    """Raised when the specified StudyArea slug does not exist in the database."""


class PopulationDatabaseError(PopulationIngestionError):
    """Raised when a database transaction fails during GridCell upsert."""
