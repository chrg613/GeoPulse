# Geographic data pipeline

## Initial pilot pipeline

### A. Define the study boundary

Use a reviewed polygon for a bounded Noida neighbourhood or group of adjacent sectors. Store source, name, date, CRS, and a content hash. Reject empty, invalid, self-intersecting, or implausibly large geometries; if a repair is needed, preserve the original and record the repair operation.

### B. Acquire OpenStreetMap features

For a small pilot, use a bounded Overpass query for required facility/land-use/public-transport tags. Do not fetch an entire city or a country via an unbounded public Overpass query. Add a descriptive User-Agent, finite timeout, retry/backoff for transient errors, and a concurrency limit. Respect endpoint status and policies.

Store the raw response as an immutable snapshot outside Git, compute SHA-256, and write an `ImportBatch` row before normalization. Record the Overpass endpoint, exact query text/hash, OSM `osm3s.timestamp_osm_base` when available, retrieval timestamp, feature count, and OSM attribution.

### C. Normalize OSM elements

- Retain OSM identity: `(osm_type, osm_id)`.
- Preserve all original tags in JSON.
- Map source tags to a controlled `category` and retain the tag used for classification in metadata.
- Preserve geometry type and convert to valid WGS84 geometry.
- Handle ways/relations with incomplete geometry explicitly; do not silently drop them without recording a reason.
- Upsert in bounded batches inside database transactions.
- Re-running the exact same snapshot should be idempotent.

### D. Build the pedestrian routing graph

Valhalla needs a routable OSM graph built from PBF input. For reproducible runs, use a dated regional PBF extract and, if needed, cut a small local extract with an OSM-aware tool. Save the extract checksum and Valhalla build config/version. The amenity import and routing graph should represent compatible OSM snapshots; disclose any mismatch.

Do not attempt to build a full-country graph as the first milestone. A small local extract is more appropriate for development and reproducible tests.

### E. Run matrix calculations

- Generate grid origins and facility destination points in a stable order.
- Transform coordinates to longitude/latitude for Valhalla requests.
- Chunk origins and targets to bounded request sizes (make limits configurable and test them).
- Request pedestrian costs only in the initial release.
- Persist null/unreachable pairs explicitly.
- Cache by graph snapshot + ordered origin IDs + ordered destination IDs + costing options + engine config version.
- Track request timings, failures, partial results and retry counts.

### F. Population layer (later milestone)

Evaluate GHSL and WorldPop products for the pilot. Before choosing one, confirm India coverage, release year, cell resolution, population-count vs density semantics, coordinate reference system, license, download method and nodata encoding. Preserve source raster and checksum. Aggregate to grid cells with a documented area-weighted or dasymetric method; never treat raster cell density as a population count without multiplying by the appropriate area.

## Data quality gates

- Geometry validity and SRID checks.
- Duplicate OSM identity checks.
- Category distribution and unmapped-tag counts.
- Features outside the study boundary plus a documented edge buffer.
- Count of empty/missing names (not a failure by itself).
- Null/unreachable route rate by category.
- OSM timestamp and retrieval timestamp present.
- Population raster year/resolution/licence metadata present before population weighting is enabled.
