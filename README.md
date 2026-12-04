# GeoPulse — Urban Accessibility & Infrastructure Analyzer

[![GeoPulse CI](https://github.com/chrg613/GeoPulse/actions/workflows/ci.yml/badge.svg)](https://github.com/chrg613/GeoPulse/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-6.1%20%2B%20GeoDjango-092E20?logo=django&logoColor=white)
![PostGIS](https://img.shields.io/badge/PostgreSQL%2017-PostGIS%203.6-336791?logo=postgresql&logoColor=white)
![Valhalla](https://img.shields.io/badge/Routing-Valhalla%20Pedestrian-1F6FEB)
![Celery](https://img.shields.io/badge/Async-Celery%20%2B%20Redis-37814A?logo=celery&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**GeoPulse** is an explainable, reproducible spatial analytics platform for measuring pedestrian accessibility to essential urban facilities (**parks, transit, education, healthcare, civic**). It combines **100 m population-weighted grid allocation**, **OpenStreetMap normalization with logical transit-station aggregation**, **Valhalla street-network travel-time matrices**, **infrastructure gap & greedy facility-placement simulation**, and **automated PDF audit reporting** in an interactive analyst workspace.

---

## Key Capabilities

- **Population-Weighted Spatial Grid (JRC GHS-POP R2023A):** Windowed ingestion of 100 m equal-area Mollweide (`EPSG:54009`) rasters with planar UTM area-weighted boundary clipping (`EPSG:32643`), SHA-256 provenance, true-zero retention, and strict `NoData` exclusion.
- **Normalized OSM & Transit Stop-Area Aggregation:** Idempotent Overpass ingestion preserving raw OSM tags, `OSMRelationMember` sequences/roles, and logical metro/transit station reconciliation without inventing synthetic station polygons.
- **Street-Network Pedestrian Routing (Valhalla):** Bounded batch origin-destination travel-time matrices and real network isochrones (5 / 10 / 15 min) — unreachable routes remain `null` rather than being coerced to `0`.
- **Gap & Deprivation Analysis + What-If Facility Placement:** Identifies underserved grid cells by category and evaluates candidate facility locations using greedy maximum-coverage optimization with marginal population gains.
- **Multi-Region Discovery & Async Provisioning:** Photon geocoding autocomplete, Overpass polygon boundary assembly (`linemerge` / `polygonize`), interactive drawing or GeoJSON upload, regional artifact deduplication (`RegionalDataArtifact`), and Celery/Redis background preparation.
- **Analyst Workspace & Deterministic PDF Reports:** Authenticated user workspaces, run comparison, CSV/GeoJSON exports, and server-side WeasyPrint PDF audits containing full dataset citations, config fingerprints, and scientific disclosures.

---

## System Architecture & Data Flow

```mermaid
flowchart TB
    Browser["Browser UI<br/>Django Templates + Leaflet.js<br/>Explore, Compare, Gaps, Placement, Workspace"]
    Web["Django 6 + GeoDjango<br/>REST API (/api/v1/), Analysis Engine, Auth"]
    Worker["Celery Worker<br/>StudyArea Provisioning & WeasyPrint PDF Reports"]
    DB[("PostgreSQL 17 + PostGIS 3.6<br/>StudyAreas, GridCells, OSMFeatures, Runs, Reports")]
    Redis[("Redis 7<br/>Broker & Result Backend")]
    Valhalla["Valhalla Routing Engine<br/>Pedestrian Graph & Travel-Time Matrices"]
    External["External Data Sources (Ingest Time)<br/>Overpass API / Photon Geocoder / JRC GHS-POP"]

    Browser -->|"HTML / JSON / GeoJSON"| Web
    Web -->|"GiST Spatial Queries"| DB
    Web -->|"Bounded Batches (<= 50)"| Valhalla
    Web -->|"Enqueue Jobs"| Redis
    Redis --> Worker
    Worker --> DB
    Worker -->|"Provisioning / Verification"| Valhalla
    Web -.->|"Location Discovery & Boundaries"| External
    Worker -.->|"OSM / Population Tiles"| External
```

### Multi-Region Provisioning & Analysis Pipeline

```mermaid
flowchart LR
    A["1. Select / Draw Boundary<br/>(Photon + Overpass / GeoJSON)"] --> B["2. Validate Geometry<br/>(Topology, 0.001–2500 km², ≤50k vertices)"]
    B --> C["3. Async Provisioning (Celery)<br/>Share Regional Artifacts via SHA-256"]
    C --> D["4. Accessibility Engine<br/>Valhalla Pedestrian Matrices + 100m Grid"]
    D --> E["5. Downstream Outputs<br/>Gaps, Greedy Placement, CSV/GeoJSON, PDF Audit"]
```

---

## Sample Output: Deterministic PDF Audit Reports

GeoPulse generates reproducible PDF audit reports (`apps/reports`) backed by immutable run config fingerprints, category coverage tables, dataset provenance, and mandatory scientific disclosures. Below are pages rendered directly from pilot runs on **Noida Sector 62** and **Sector 62 Extension**:

<table>
  <tr>
    <td align="center" width="33%">
      <img src="docs/images/report_noida_sector62_audit_p1.png" alt="Noida Sector 62 Accessibility Audit Report Page 1" />
      <br /><sub><b>Noida Sector 62 Pilot Audit (Page 1)</b> — 76,204 residents, 66.170 15-min composite score, category coverage &amp; provenance</sub>
    </td>
    <td align="center" width="33%">
      <img src="docs/images/report_noida_sector62_audit_p2.png" alt="Noida Sector 62 Accessibility Audit Report Page 2" />
      <br /><sub><b>Audit Disclosures (Page 2)</b> — Modelled population caveat, pilot boundary scope &amp; null-route preservation</sub>
    </td>
    <td align="center" width="33%">
      <img src="docs/images/report_sector62_extension_audit_p1.png" alt="Live Verified Sector 62 Extension Audit Report" />
      <br /><sub><b>Sector 62 Extension Audit</b> — Multi-region run comparison (44,716 residents, 75.430 15-min score)</sub>
    </td>
  </tr>
</table>

---

## Tech Stack

- **Backend & GIS:** Python 3.14, Django 6.1, GeoDjango, `rasterio`, `shapely`, `pyproj`, `affine`
- **Database:** PostgreSQL 17 + PostGIS 3.6 (with GiST spatial indexes)
- **Routing:** Valhalla pedestrian costing & matrix engine (via Docker `--profile routing`)
- **Async & Reporting:** Celery 5.4+, Redis 7, WeasyPrint 62+
- **Frontend:** Django Templates + Leaflet 1.9.4 interactive choropleths and thematic layers
- **Data Sources:** JRC GHS-POP R2023A (2025 epoch, 100 m Mollweide `EPSG:54009`), OpenStreetMap, Photon Geocoder

---

## Quick Start (Docker)

### 1. Configure Environment

```bash
cp .env.example .env
```

Key environment variables in `.env`:

```env
VALHALLA_BASE_URL=http://valhalla:8002
CELERY_BROKER_URL=redis://redis:6379/0
CELERY_RESULT_BACKEND=redis://redis:6379/0
```

### 2. Start Services (`db`, `redis`, `web`, `worker`, `valhalla`)

```bash
# Start PostgreSQL/PostGIS, Redis, Django web app, Celery worker, and Valhalla routing
docker compose --profile routing up -d --build
```

### 3. Verify Health & Spatial Stack

```bash
# Readiness check
curl http://localhost:8000/health/ready/

# Spatial stack diagnostic (GDAL, GEOS, PROJ, PostGIS)
docker compose exec web python manage.py check_geo_stack
```

### 4. Run Population-Weighted Accessibility Analysis

```bash
# Run analysis on the Noida Sector 62 pilot area
docker compose exec web python manage.py run_accessibility_analysis --study-area noida-sector-62

# Inventory stored regional artifacts (dry-run audit mode by default)
docker compose exec web python manage.py cleanup_artifacts
```

---

## Web Platform Pages

Once running, open `http://localhost:8000`:

| Page | Path | Description |
|---|---|---|
| **Overview** | `/` | Study area summary, KPI tiles, facility map preview, recent runs list. |
| **Explore** | `/explore/` | Interactive Leaflet GIS map with toggleable categories, transit entrances, and cell choropleth. |
| **Add Study Area** | `/study-areas/add/` | Location autocomplete, real OSM boundary preview, manual drawing, GeoJSON upload, and async provisioning. |
| **Analyze** | `/analysis/new/` | Launch new analysis runs with custom category weights and time thresholds. |
| **Results** | `/analysis/<id>/` | KPIs, category coverage, marginal time bands, Gini inequality, and CSV/GeoJSON exports. |
| **Gap Analysis** | `/analysis/<id>/gaps/` | Multi-category deprivation scoring and highest-priority underserved grid cells. |
| **Facility Planning** | `/analysis/<id>/plan-facilities/` | Interactive candidate-site selection and greedy coverage optimization scenarios. |
| **Scenario Detail** | `/scenarios/<id>/` | Marginal population gain, cumulative coverage, and routing diagnostics for candidate sites. |
| **Compare** | `/compare/` | Side-by-side run comparison with comparability checks and metric diffs. |
| **Data Quality** | `/data/` | Dataset provenance audit, SHA-256 verification, and regional artifact inventory. |
| **Profiles** | `/profiles/` | Manage reusable category weighting profiles. |
| **Workspace & Reports** | `/workspace/`, `/reports/` | Authenticated analyst dashboard and generated PDF report centre (`/login/`, `/register/`). |

---

## Versioned REST API (`/api/v1/`)

<details>
<summary>Expand full API endpoint reference</summary>

### Locations & Study Areas
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/v1/locations/autocomplete/?q=` | Geocoder autocomplete with hierarchy and polygon classification. |
| `GET` | `/api/v1/locations/boundary/?osm_type=&osm_id=` | Retrieve and assemble exact OSM polygon/multipolygon boundary. |
| `POST` | `/api/v1/locations/validate-geometry/` | Validate GeoJSON geometry (topology, area bounds, vertex cap). |
| `GET`, `POST` | `/api/v1/study-areas/` | List accessible study areas or create a new StudyArea. |
| `GET` | `/api/v1/study-areas/<slug>/` | StudyArea details, GeoJSON boundary, dataset links, and status. |
| `POST` | `/api/v1/study-areas/<slug>/prepare/` | Enqueue asynchronous Celery preparation job. |
| `GET` | `/api/v1/study-areas/<slug>/preparation/` | Poll preparation progress, stage, and per-component readiness. |
| `POST` | `/api/v1/study-areas/<slug>/preparation/retry/` | Retry eligible failed/partial preparation jobs. |
| `POST` | `/api/v1/study-areas/<slug>/preparation/cancel/` | Cancel in-flight preparation jobs. |
| `GET` | `/api/v1/study-areas/<slug>/summary/` | Data quality, OSM facility counts, and latest run summary. |
| `GET` | `/api/v1/study-areas/<slug>/features/` | GeoJSON facilities with optional `?category=` and `?bbox=` filtering. |
| `GET` | `/api/v1/study-areas/<slug>/transit-entrances/` | GeoJSON transit entrance access points. |
| `GET` | `/api/v1/study-areas/<slug>/grid/` | GeoJSON population grid cells with optional `?bbox=` filtering. |
| `GET` | `/api/v1/study-areas/<slug>/isochrone/` | Pedestrian network isochrone polygons from Valhalla. |

### Analysis, Gaps, Scenarios, Comparison & Reports
| Method | Endpoint | Description |
|---|---|---|
| `GET`, `POST` | `/api/v1/analysis-runs/` | List or launch population-weighted accessibility analysis runs. |
| `GET` | `/api/v1/analysis-runs/<id>/` | Run metrics, category coverage, quantiles, and source manifest. |
| `GET` | `/api/v1/analysis-runs/<id>/cells/` | GeoJSON cell accessibility results (`?metric=`, `?bbox=`). |
| `GET` | `/api/v1/analysis-runs/<id>/export.csv` | Downloadable CSV with metadata header and per-cell scores. |
| `GET` | `/api/v1/analysis-runs/<id>/export.geojson` | Downloadable GeoJSON for desktop GIS (QGIS/ArcGIS). |
| `GET` | `/api/v1/analysis-runs/<id>/gaps/` | Category deficit breakdown and deprivation summary. |
| `GET` | `/api/v1/analysis-runs/<id>/gaps/cells/` | GeoJSON underserved grid cells and gap counts. |
| `GET` | `/api/v1/analysis-runs/<id>/gaps/export/` | Exportable gap analysis dataset. |
| `POST` | `/api/v1/analysis-runs/<id>/placement-scenarios/` | Run greedy maximum-coverage placement simulation. |
| `GET` | `/api/v1/placement-scenarios/<id>/` | Placement scenario metrics and selected candidate sites. |
| `GET` | `/api/v1/placement-scenarios/<id>/cells/` | GeoJSON cell coverage improvements under scenario. |
| `GET` | `/api/v1/placement-scenarios/<id>/export/` | Export scenario results. |
| `GET` | `/api/v1/compare/?run_a=<id>&run_b=<id>` | Side-by-side comparative differences and percentage-point shifts. |
| `GET`, `POST` | `/api/v1/profiles/` | List or create named weighting profiles. |
| `GET` | `/api/v1/workspace/summary/` | Authenticated user's workspace metrics and recent runs/reports. |
| `GET`, `POST` | `/api/v1/reports/` | List or enqueue asynchronous PDF report generation. |
| `GET` | `/api/v1/reports/<id>/download/` | Download rendered PDF report artifact. |

</details>

---

## Documentation Index

- [Project Charter](docs/PROJECT_CHARTER.md) — mission, pilot scope, and integrity rules
- [System Architecture](docs/ARCHITECTURE.md) — spatial stack, CRS policy, and modeling boundaries
- [Data Pipeline](docs/DATA_PIPELINE.md) — ingestion contracts and provenance tracking
- [Scoring Method](docs/SCORING_METHOD.md) — cumulative-opportunity weights and equality metrics
- [Scenario Optimization](docs/SCENARIO_OPTIMIZATION.md) — greedy maximum-coverage formulation
- [Routing Setup](docs/ROUTING_SETUP.md) — Valhalla pedestrian graph setup
- [Course Evaluation Guide](docs/COURSE_EVALUATION_GUIDE.md) — walkthrough & evaluation guide

---

## Disclosures & Methodology

1. **Pilot Boundary Caveat:**
   The Noida Sector 62 pilot study area is a rectangular query envelope (`28.61–28.63°N, 77.36–77.38°E`), **not an official municipal administrative boundary**.

2. **Population Projection Notice:**
   Population figures are derived from **JRC GHS-POP R2023A** calibrated to UN 2025 projections. The 2025 epoch is a **modelled projection**, not an observed census total. Boundary-intersecting pixels are allocated by area weighting under a uniform-within-cell assumption.
   - *Citation:* Schiavina M., Freire S., Carioli A., MacManus K. (2023): *GHS-POP R2023A - GHS population grid multitemporal (1975-2030), R2023A*. European Commission, Joint Research Centre (JRC). DOI: `10.2905/2FF68A52-5B5B-4A22-8F40-C41DA8332CFE`.
   - *Data License:* Creative Commons Attribution 4.0 International (CC BY 4.0).

3. **OpenStreetMap Attribution:**
   Data © OpenStreetMap contributors, licensed under the Open Database License (ODbL). Mapped status does not guarantee operational hours, accessibility, or capacity.

4. **Pedestrian Routing & Travel Times:**
   Travel times use Valhalla's `pedestrian` costing profile and reflect road/footpath network topology (**never Euclidean buffers**). Unroutable origins remain `null` and are never coerced to zero minutes.

---

## Automated Tests

Tests run automatically via [GitHub Actions CI](.github/workflows/ci.yml) using PostGIS and Redis containers, or locally via Docker Compose:

```bash
docker compose exec web python manage.py test
docker compose exec web python manage.py makemigrations --check --dry-run
```

---

## License

GeoPulse source code is licensed under the [MIT License](LICENSE). Third-party spatial datasets retain their upstream licenses (OpenStreetMap under ODbL; JRC GHS-POP R2023A under CC BY 4.0).
