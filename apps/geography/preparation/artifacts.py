"""Registry, discovery, and linking of regional data artifacts."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from django.conf import settings
from django.contrib.gis.geos import GEOSGeometry, MultiPolygon, Polygon
import rasterio
from rasterio.warp import transform_bounds

from apps.geography.models import RegionalDataArtifact, StudyArea, StudyAreaDatasetLink


def compute_file_sha256(file_path: str | Path, max_bytes: int = 10 * 1024 * 1024) -> str:
    """Compute SHA-256 over up to max_bytes or whole file."""
    path = Path(file_path)
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as f:
        # If file is smaller than 50MB, hash whole file; else sample first 10MB + last 10MB + size
        file_size = path.stat().st_size
        if file_size <= 50 * 1024 * 1024:
            while chunk := f.read(65536):
                h.update(chunk)
        else:
            h.update(f.read(max_bytes))
            f.seek(max(0, file_size - max_bytes))
            h.update(f.read(max_bytes))
            h.update(str(file_size).encode("ascii"))
    return h.hexdigest()


def discover_and_register_local_artifacts() -> list[RegionalDataArtifact]:
    """Scan local storage directories and register discovered regional artifacts."""
    base_dir = Path(settings.BASE_DIR)
    registered: list[RegionalDataArtifact] = []

    # 1. OSM PBF extract: Northern Zone
    pbf_north = base_dir / "data/raw/pbf/northern-zone-latest.osm.pbf"
    if pbf_north.is_file():
        # Extent of Northern Zone: roughly 72°E-89°E, 24°N-36°N
        extent_geom = Polygon.from_bbox((72.0, 24.0, 89.0, 36.0))
        art, _ = RegionalDataArtifact.objects.get_or_create(
            artifact_type=RegionalDataArtifact.ArtifactType.OSM_EXTRACT,
            file_path=str(pbf_north.relative_to(base_dir)),
            defaults={
                "name": "Northern Zone OSM PBF (Geofabrik)",
                "coverage_extent": extent_geom,
                "file_size_bytes": pbf_north.stat().st_size,
                "attribution": "© OpenStreetMap contributors",
                "license_name": "ODbL",
                "source_version": "northern-zone-latest",
                "source_url": "https://download.geofabrik.de/asia/india/northern-zone-latest.osm.pbf",
                "status": RegionalDataArtifact.Status.READY,
                "metadata": {"region": "northern-zone", "format": "pbf"},
            },
        )
        registered.append(art)

    # 2. OSM PBF extract: Central Zone
    pbf_central = base_dir / "data/raw/pbf/central-zone-latest.osm.pbf"
    if pbf_central.is_file():
        # Extent of Central Zone: roughly 74°E-84°E, 18°N-27°N
        extent_geom = Polygon.from_bbox((74.0, 18.0, 84.0, 27.0))
        art, _ = RegionalDataArtifact.objects.get_or_create(
            artifact_type=RegionalDataArtifact.ArtifactType.OSM_EXTRACT,
            file_path=str(pbf_central.relative_to(base_dir)),
            defaults={
                "name": "Central Zone OSM PBF (Geofabrik)",
                "coverage_extent": extent_geom,
                "file_size_bytes": pbf_central.stat().st_size,
                "attribution": "© OpenStreetMap contributors",
                "license_name": "ODbL",
                "source_version": "central-zone-latest",
                "source_url": "https://download.geofabrik.de/asia/india/central-zone-latest.osm.pbf",
                "status": RegionalDataArtifact.Status.READY,
                "metadata": {"region": "central-zone", "format": "pbf"},
            },
        )
        registered.append(art)

    # 3. Population raster: GHS-POP R6_C26
    pop_tif = base_dir / "data/raw/population/GHS_POP_E2025_GLOBE_R2023A_54009_100_V1_0_R6_C26.tif"
    if pop_tif.is_file():
        try:
            with rasterio.open(pop_tif) as src:
                wgs84_bounds = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
                poly = Polygon.from_bbox(wgs84_bounds)
                art, _ = RegionalDataArtifact.objects.get_or_create(
                    artifact_type=RegionalDataArtifact.ArtifactType.POPULATION_TILE,
                    file_path=str(pop_tif.relative_to(base_dir)),
                    defaults={
                        "name": "GHS-POP R2023A 2025 100m Tile R6_C26",
                        "coverage_extent": poly,
                        "file_size_bytes": pop_tif.stat().st_size,
                        "crs": "EPSG:54009",
                        "resolution": "100m",
                        "attribution": "European Commission, Joint Research Centre (JRC)",
                        "license_name": "CC BY 4.0",
                        "source_version": "R2023A",
                        "source_url": "https://human-settlement.emergency.copernicus.eu/ghs_pop2023.php",
                        "status": RegionalDataArtifact.Status.READY,
                        "metadata": {
                            "tile_id": "R6_C26",
                            "epoch": 2025,
                            "epoch_kind": "projection",
                            "wgs84_bounds": list(wgs84_bounds),
                        },
                    },
                )
                registered.append(art)
        except Exception:
            pass

    # 4. Valhalla Routing Graph
    valhalla_tar = base_dir / "data/valhalla/custom_files/valhalla_tiles.tar"
    if valhalla_tar.is_file():
        # Graph bounds around NCR: approx 76.8°E to 77.8°E, 28.2°N to 28.9°N
        graph_extent = Polygon.from_bbox((76.8, 28.2, 77.8, 28.9))
        art, _ = RegionalDataArtifact.objects.get_or_create(
            artifact_type=RegionalDataArtifact.ArtifactType.VALHALLA_GRAPH,
            file_path=str(valhalla_tar.relative_to(base_dir)),
            defaults={
                "name": "Valhalla Pedestrian Routing Graph (NCR/Noida)",
                "coverage_extent": graph_extent,
                "file_size_bytes": valhalla_tar.stat().st_size,
                "attribution": "© OpenStreetMap contributors / Valhalla Routing Engine",
                "license_name": "ODbL",
                "source_version": "noida-ncr-pedestrian",
                "status": RegionalDataArtifact.Status.READY,
                "metadata": {
                    "costing": "pedestrian",
                    "engine": "valhalla",
                    "router_url": getattr(settings, "VALHALLA_BASE_URL", "http://localhost:8002"),
                },
            },
        )
        registered.append(art)

    return registered


def find_covering_artifacts(study_area: StudyArea) -> dict[str, list[RegionalDataArtifact]]:
    """Find regional artifacts covering or intersecting the study area."""
    discover_and_register_local_artifacts()
    boundary = study_area.boundary

    osm_artifacts = list(
        RegionalDataArtifact.objects.filter(
            artifact_type__in=[
                RegionalDataArtifact.ArtifactType.OSM_EXTRACT,
                RegionalDataArtifact.ArtifactType.OSM_OVERPASS,
            ],
            status=RegionalDataArtifact.Status.READY,
            coverage_extent__intersects=boundary,
        )
    )

    pop_artifacts = list(
        RegionalDataArtifact.objects.filter(
            artifact_type__in=[
                RegionalDataArtifact.ArtifactType.POPULATION_TILE,
                RegionalDataArtifact.ArtifactType.POPULATION_MOSAIC,
            ],
            status=RegionalDataArtifact.Status.READY,
            coverage_extent__intersects=boundary,
        )
    )

    routing_artifacts = list(
        RegionalDataArtifact.objects.filter(
            artifact_type=RegionalDataArtifact.ArtifactType.VALHALLA_GRAPH,
            status=RegionalDataArtifact.Status.READY,
            coverage_extent__intersects=boundary,
        )
    )

    return {
        "osm": osm_artifacts,
        "population": pop_artifacts,
        "routing": routing_artifacts,
    }


def link_artifacts_to_study_area(
    study_area: StudyArea,
    artifacts: dict[str, list[RegionalDataArtifact]],
) -> list[StudyAreaDatasetLink]:
    """Create or update StudyAreaDatasetLink records for covering artifacts."""
    links: list[StudyAreaDatasetLink] = []

    role_map = {
        "osm": "osm_source",
        "population": "population_source",
        "routing": "routing_graph",
    }

    for key, art_list in artifacts.items():
        role = role_map.get(key, "source")
        for art in art_list:
            coverage_status = "full"
            if art.coverage_extent and not art.coverage_extent.covers(study_area.boundary):
                coverage_status = "partial"
            link, _ = StudyAreaDatasetLink.objects.update_or_create(
                study_area=study_area,
                artifact=art,
                role=role,
                defaults={
                    "coverage_status": coverage_status,
                    "is_active": True,
                    "metadata": {"linked_name": art.name},
                },
            )
            links.append(link)

    return links
