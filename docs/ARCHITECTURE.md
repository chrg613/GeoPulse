# GeoPulse architecture (working baseline)

## Logical components

```text
                    ┌──────────────────────────────┐
                    │ Browser: Django UI + Leaflet │
                    └──────────────┬───────────────┘
                                   │ JSON / GeoJSON
                    ┌──────────────▼───────────────┐
                    │ Django + GeoDjango           │
                    │ API, profiles, orchestration │
                    └───────┬───────────────┬──────┘
                            │               │
             spatial query  │               │ routing requests
                            │               ▼
                 ┌──────────▼──────┐  ┌──────────────────┐
                 │ PostgreSQL      │  │ Valhalla         │
                 │ + PostGIS       │  │ pedestrian graph│
                 └──────────▲──────┘  └────────▲─────────┘
                            │                  │
                   normalized OSM       regional OSM PBF
                            │                  │
                 ┌──────────┴──────────────────┴──────┐
                 │ Ingestion / preprocessing          │
                 │ Overpass for bounded pilot; PBF for │
                 │ repeatable regional processing      │
                 └─────────────────────────────────────┘
```

## Data flow

1. **Study-area definition.** A user imports or draws a polygon. Validate geometry, repair only with an auditable operation, and store the boundary in EPSG:4326.
2. **Source acquisition.** For the first bounded pilot, fetch only the OSM features required inside/near the polygon. Persist raw source payload outside Git, hash it, and record the query, endpoint, OSM timestamp, retrieval time and attribution. For larger or repeatable imports, use a dated regional OSM PBF extract.
3. **Normalization.** Preserve original OSM type/id/tags and source batch. Map tags to a controlled facility category without discarding the original source tags. Deduplicate by `(osm_type, osm_id)`.
4. **Analysis grid.** Generate a regular grid in a local projected CRS. For Noida, evaluate EPSG:32643 (WGS 84 / UTM zone 43N) against the exact pilot bounds. Keep all original source geometries in EPSG:4326 and make transformations explicit.
5. **Routing graph.** Build Valhalla tiles from the same dated PBF snapshot used for the study where practical. Record graph build metadata and PBF checksum. Do not mix graph snapshots without recording the mismatch.
6. **Travel-time calculation.** Route grid-cell origins to amenity destinations with the Valhalla pedestrian time-distance matrix. Batch origins/destinations; preserve null/unreachable results. Store route durations, route engine version/config, input IDs, and snapshot identifiers.
7. **Scoring.** Calculate per-cell category indicators and profile-weighted scores using a versioned method. If population raster data is available, intersect/aggregate it to grid cells and calculate population-weighted metrics. Otherwise use clearly labelled area-weighted metrics.
8. **Scenario analysis (advanced milestone).** Let the analyst sketch candidate facility locations and choose a facility budget (e.g. add one or two parks). Calculate cell-to-candidate pedestrian times and estimate the marginal population newly covered. Keep the baseline and scenario side by side; label this as a modelled what-if, not proof that a site is available or suitable.
9. **Presentation and export.** Return simplified GeoJSON for map display and produce PDF/CSV/GeoJSON exports. Each output identifies source dates, CRS, profile, method version and limitations.

## Coordinate reference systems

- Canonical interchange/source geometry: EPSG:4326 (longitude, latitude).
- Metric operations and grid construction: local projected CRS appropriate to the pilot (initial candidate EPSG:32643 for Noida).
- Routing service requests: latitude/longitude decimal degrees as required by Valhalla.
- Never calculate planar metres directly on EPSG:4326 coordinate values.

## Routing engine decision

Use Valhalla as the first routing-engine candidate because its documented API supports pedestrian costing, time-distance matrices and isochrone polygons. The matrix service is the primary engine for cell-to-facility accessibility; isochrones are used for interactive explanation/visualization. The matrix API documentation describes separate origin and destination lists and a row-ordered time/distance result. The isochrone API returns reachable contour polygons as GeoJSON.

Important: Valhalla matrix documentation says multimodal costing is not supported by that service. Public-transit multimodal accessibility is therefore a later, separate design problem (likely requiring GTFS and a different routing workflow), not a checkbox on the pedestrian matrix feature. A further standout extension is a **facility-placement scenario simulator**: use candidate points drawn by the analyst, a fixed pedestrian travel-time matrix, and a maximum-coverage objective to estimate how much previously underserved population could gain access from one or more proposed facilities. This is an explicit what-if optimization, not a claim that candidate parcels are legally/buildably available.

## Data model baseline

Implemented in the starter schema:

- `ImportBatch`: source, query/extract fingerprint, timestamps, status, payload hash/path, attribution and metadata.
- `StudyArea`: named polygon boundary and source batch.
- `OSMFeature`: original OSM type/id, controlled category, raw tags, geometry and source batch.

Planned after the analysis model is settled:

- `AnalysisProfile`: weights, category targets and walking-time thresholds; versioned JSON schema.
- `AnalysisRun`: study area(s), source snapshot(s), grid spec, route engine build, profile version, method version and run status.
- `GridCell`: polygon, stable grid key and optional aggregated population count/source year.
- `TravelTime`: origin cell, facility, travel time/distance or explicit unreachable status, mode and routing build.
- `CellMetric`: per-cell category counts/scores and composite score.
- `AnalysisArtifact`: generated maps, tables, PDF and export metadata.
- `Scenario` / `CandidateFacility`: analyst-created what-if sites, budget/constraints and incremental coverage outputs.

Do not add all planned models preemptively; add them with migrations when their contracts are understood.

## Performance and reliability

- Use GiST indexes for geometry and B-tree indexes for category and source identifiers.
- Use PostGIS for spatial filtering and geometry operations, not Python loops over the whole city.
- Use Valhalla matrices in bounded batches and store/cache results by deterministic input and graph snapshot keys.
- Enforce response-size limits, timeouts, retries with backoff and a clear rate limit for public data services.
- Never request external APIs as part of a normal page render.
- Keep raw imports immutable; derived/normalized tables can be reprocessed from a raw snapshot.
- Add observability for import status, failed batches, routing null rates, and analysis durations.
