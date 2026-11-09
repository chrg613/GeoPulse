"""Constants for the GHS-POP / population raster ingestion pipeline.

All values documented against the official JRC GHS-POP R2023A technical report
and the GHSL product download page at:
  https://human-settlement.emergency.copernicus.eu/ghs_pop2023.php

Tile naming convention (R2023A, Mollweide / EPSG:54009, 100 m)
--------------------------------------------------------------
Files follow the pattern::

    GHS_POP_E<epoch>_GLOBE_R2023A_54009_100_V1_0_R<row>_C<col>.tif

Tile R5_C20 covers approximately:
  - Mollweide X: 7_000_000 to 8_000_000 m (east)
  - Mollweide Y: 3_000_000 to 4_000_000 m (north)

This tile fully contains Noida (28.6°N, 77.4°E).  The exact bounding box in
EPSG:4326 must be verified programmatically from the raster metadata after
download; we do not hard-code coordinates that could be wrong.
"""

from typing import Final

# ---------------------------------------------------------------------------
# GHS-POP R2023A product constants (verified from official JRC documentation)
# ---------------------------------------------------------------------------
GHS_POP_PRODUCT_NAME: Final[str] = "ghs_pop"
GHS_POP_PUBLISHER: Final[str] = "jrc"
GHS_POP_NATIVE_CRS: Final[str] = "EPSG:54009"
GHS_POP_NATIVE_RESOLUTION_M: Final[int] = 100  # metres per pixel (equal-area)

# The 2025 epoch is a modelled projection, NOT a census-calibrated estimate.
# This distinction must be recorded in PopulationDataset.epoch_kind.
GHS_POP_2025_EPOCH: Final[int] = 2025
GHS_POP_2025_EPOCH_KIND: Final[str] = "projection"

GHS_POP_SOURCE_URL: Final[str] = (
    "https://human-settlement.emergency.copernicus.eu/ghs_pop2023.php"
)

# Full citation required by CC BY 4.0 license terms (JRC official citation)
GHS_POP_CITATION: Final[str] = (
    "Schiavina M., Freire S., Carioli A., MacManus K. (2023): "
    "GHS-POP R2023A - GHS population grid multitemporal (1975-2030), "
    "R2023A. European Commission, Joint Research Centre (JRC). "
    "DOI: 10.2905/2FF68A52-5B5B-4A22-8F40-C41DA8332CFE"
)
GHS_POP_LICENSE: Final[str] = "CC BY 4.0"

# Official modelled-population limitation disclosure (required in every derived report)
GHS_POP_DISCLOSURE: Final[str] = (
    "Population figures are modelled estimates derived from GHS-POP R2023A "
    "(European Commission JRC, Schiavina et al. 2023) calibrated to UN 2025 "
    "projections. The 2025 epoch is a projection, not an observed census value. "
    "Values for pixels partially intersecting the study boundary are allocated by "
    "area weighting under a uniform-within-cell assumption. "
    "Localized post-survey development may not be fully represented."
)

# ---------------------------------------------------------------------------
# Raster processing constants
# ---------------------------------------------------------------------------

# GHS-POP R2023A NoData sentinel value (documented in product metadata)
GHS_POP_NODATA: Final[float] = -200.0

# Projected CRS for metric area calculations (UTM Zone 43N – Noida pilot)
ANALYSIS_CRS: Final[str] = "EPSG:32643"

# Default raw data directory (relative to project BASE_DIR)
DEFAULT_POPULATION_DATA_SUBDIR: Final[str] = "data/raw/population"
