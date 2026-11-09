# Valhalla Pedestrian Routing — Setup Guide

GeoPulse integrates [Valhalla](https://github.com/valhalla/valhalla) as an optional
pedestrian routing engine via the [GIS-OPS Valhalla Docker distribution](https://github.com/gis-ops/docker-valhalla).
This guide explains how to build routing tiles for the Noida Sector 62 pilot area
and start the routing service.

> [!IMPORTANT]
> The Valhalla service is **optional**.  Ordinary GeoPulse development (OSM ingestion,
> spatial queries, audit commands) works without it.  Start it only when you need
> network-based pedestrian routing or isochrones.

---

## Architecture & Docker Networking

- **Image**: `ghcr.io/gis-ops/docker-valhalla/valhalla:latest`
- **Compose Service**: `valhalla` (under `profiles: [routing]`)
- **Internal Container DNS**: `http://valhalla:8002` (used by the `web` container)
- **Host Port**: `http://localhost:8002` (forwarded for local host development)
- **Data Mount**: `./data/valhalla/custom_files:/custom_files`
- **Environment**: `VALHALLA_BASE_URL` in `.env` defaults to `http://valhalla:8002` inside Compose.

---

## Step 1 — Obtain OSM regional extract

Geofabrik partitions India into Zonal extracts.
- **Northern Zone**: covers Delhi and surrounding northern states (`https://download.geofabrik.de/asia/india/northern-zone-latest.osm.pbf`)
- **Central Zone**: covers Uttar Pradesh (including Noida) and central states (`https://download.geofabrik.de/asia/india/central-zone-latest.osm.pbf`)

Download the extract into `data/raw/pbf/` (never committed to Git):

```bash
mkdir -p data/raw/pbf data/valhalla/custom_files

# Download the extract
curl -L -C - -o data/raw/pbf/northern-zone-latest.osm.pbf \
  https://download.geofabrik.de/asia/india/northern-zone-latest.osm.pbf
```

---

## Step 2 — Crop the extract to the buffered Noida pilot area

The Noida pilot bounding box is approximately `(77.30, 28.55, 77.44, 28.69)` —
providing a comfortable buffer around Sector 62 while retaining complete ways and routing topology:

```bash
docker run --rm \
  -v "$(pwd)/data/raw/pbf":/input \
  -v "$(pwd)/data/valhalla/custom_files":/output \
  stefda/osmium-tool \
  osmium extract \
  --bbox 77.30,28.55,77.44,28.69 \
  --strategy complete_ways \
  /input/northern-zone-latest.osm.pbf \
  -o /output/noida-pilot.osm.pbf \
  --overwrite
```

This produces a compact extract (`noida-pilot.osm.pbf`, ~1–5 MB).

---

## Step 3 — Start Valhalla and compile tiles

Start the Valhalla container under the `routing` profile:

```bash
docker compose --profile routing up -d valhalla
```

On first startup with `noida-pilot.osm.pbf` in `data/valhalla/custom_files/`:
1. Valhalla detects the PBF extract.
2. Compiles the routing graph with `valhalla_build_tiles`.
3. Packages the routing tiles into `valhalla_tiles.tar`.
4. Starts `valhalla_service` on port 8002.

On subsequent starts, Valhalla loads `valhalla_tiles.tar` directly without re-building.

---

## Step 4 — Verify routing service health

```bash
# Check container status
docker compose --profile routing ps

# Check status endpoint from the web container
docker compose exec web python manage.py check_geo_stack --check-routing

# Or check from host
curl http://localhost:8002/status
# Expected: {"tileset_last_modified": <epoch_timestamp>}
```

---

## Step 5 — Run pedestrian routing commands

```bash
# Point-to-point pedestrian route
docker compose exec web python manage.py pedestrian_route \
  --origin-lon 77.34003 --origin-lat 28.624976 \
  --destination-lon 77.34535 --destination-lat 28.622089

# Machine-readable JSON output (includes GeoJSON LineString coordinates)
docker compose exec web python manage.py pedestrian_route \
  --origin-lon 77.34003 --origin-lat 28.624976 \
  --destination-lon 77.34535 --destination-lat 28.622089 \
  --json

# Pedestrian reachability isochrones (5, 10, 15 minutes)
docker compose exec web python manage.py pedestrian_isochrone \
  --lon 77.34003 --lat 28.624976 \
  --minutes 5 10 15
```

Isochrone GeoJSON files are saved to `data/exports/isochrones/`.

---

## Coordinate Reference & Accessibility Notes

| System | Standard |
|--------|----------|
| Coordinate order | GeoJSON standard `(longitude, latitude)` in all Python APIs and CLI args |
| Spatial Reference | WGS-84 (EPSG:4326) |
| Travel mode | `pedestrian` costing (calculates walking times along navigable paths) |
| Isochrones | Network-based reachability polygons — NOT circular radius buffers |
| Unreachable routes | Preserved strictly as `null` / `None` — never coerced to zero minutes |

---

## Stopping the routing service

```bash
docker compose --profile routing stop valhalla
```

Routing tiles persist in `data/valhalla/custom_files/valhalla_tiles.tar` across restarts.
