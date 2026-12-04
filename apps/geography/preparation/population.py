"""Multi-tile population raster ingestion and coverage resolution for Phase 2F."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from django.conf import settings
from django.contrib.gis.geos import Polygon
import rasterio
from rasterio.warp import transform_bounds

from apps.accessibility.population.service import (
    PopulationIngestionResult,
    PopulationIngestionService,
)
from apps.geography.models import (
    RegionalDataArtifact,
    StudyArea,
    StudyAreaDatasetLink,
)

logger = logging.getLogger(__name__)


def find_intersecting_population_tiles(
    study_area: StudyArea,
) -> list[RegionalDataArtifact]:
    """Find all registered GHS-POP raster tiles that intersect the study area boundary."""
    return list(
        RegionalDataArtifact.objects.filter(
            artifact_type__in=[
                RegionalDataArtifact.ArtifactType.POPULATION_TILE,
                RegionalDataArtifact.ArtifactType.POPULATION_MOSAIC,
            ],
            status=RegionalDataArtifact.Status.READY,
            coverage_extent__intersects=study_area.boundary,
        )
    )


class MultiTilePopulationService:
    """Manages windowed multi-tile population ingestion across one or more intersecting GHS-POP tiles."""

    def __init__(self) -> None:
        self.service = PopulationIngestionService()
        self.base_dir = Path(settings.BASE_DIR)

    def ingest_study_area(
        self, study_area: StudyArea
    ) -> tuple[bool, str, dict[str, Any]]:
        """Ingest population cells for a StudyArea across all intersecting raster tiles.

        Returns:
            (success, summary_message, stats_dict)
        """
        tiles = find_intersecting_population_tiles(study_area)
        if not tiles:
            return (
                False,
                "Study area is outside the geographic extent of all available GHS-POP population tiles.",
                {"tile_count": 0, "cells_created": 0, "total_population": 0.0},
            )

        total_created = 0
        total_updated = 0
        total_unchanged = 0
        total_skipped = 0
        total_pop = 0.0
        used_tiles = []

        for tile_artifact in tiles:
            tile_path = self.base_dir / tile_artifact.file_path
            if not tile_path.is_file():
                logger.warning("Population tile file missing on disk: %s", tile_path)
                continue

            try:
                res: PopulationIngestionResult = self.service.run(
                    study_area_slug=study_area.slug,
                    raster_path=tile_path,
                )
                total_created += res.cells_created
                total_updated += res.cells_updated
                total_unchanged += res.cells_unchanged
                total_skipped += res.nodata_cells_skipped
                total_pop += res.total_population
                used_tiles.append(tile_artifact.name)

                # Link artifact to study area
                StudyAreaDatasetLink.objects.update_or_create(
                    study_area=study_area,
                    artifact=tile_artifact,
                    role="population_source",
                    defaults={
                        "coverage_status": "full"
                        if tile_artifact.coverage_extent.covers(study_area.boundary)
                        else "partial",
                        "is_active": True,
                        "metadata": {
                            "cells_created": res.cells_created,
                            "total_population": res.total_population,
                        },
                    },
                )
            except Exception as exc:
                logger.exception("Failed ingesting population tile %s: %s", tile_artifact.name, exc)

        if not used_tiles:
            return (
                False,
                "Failed to ingest population from any intersecting raster tile.",
                {"tile_count": 0, "cells_created": 0, "total_population": 0.0},
            )

        summary = (
            f"Successfully ingested population across {len(used_tiles)} tile(s): "
            f"{total_created} cells created, {total_updated} updated, "
            f"total population: {total_pop:.1f}."
        )
        return (
            True,
            summary,
            {
                "tile_count": len(used_tiles),
                "used_tiles": used_tiles,
                "cells_created": total_created,
                "cells_updated": total_updated,
                "cells_unchanged": total_unchanged,
                "nodata_cells_skipped": total_skipped,
                "total_population": total_pop,
            },
        )
