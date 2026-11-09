# GeoPulse — Urban Accessibility & Infrastructure Analyzer

GeoPulse is an explainable, reproducible spatial analytics platform for measuring pedestrian accessibility to essential urban facilities (parks, transit, education, healthcare, civic). It combines **population-weighted grid allocation**, **OSM facility normalization with logical transit station aggregation**, and **Valhalla network travel-time matrices** into a live, interactive analyst platform.

---

## Architecture & Data Flow

```text
                     ┌──────────────────────────────────────────────┐
                     │ Browser: Django Templates + Leaflet.js UI    │
                     │ Overview, Explore, Analyze, Results, Quality │
                     └──────────────────────┬───────────────────────┘
                                            │ JSON / GeoJSON (/api/v1/)
                     ┌──────────────────────▼───────────────────────┐
                     │ Django 6 + GeoDjango (GeoPulse Backend)      │
                     │ Analysis Engine, Profiles, Provenance Audit  │
                     └──────────────┬────────────────────────┬──────┘
                                    │                        │
                     Spatial Queries│                        │ Routing Matrices
                     (GiST Indexed) │                        │ (≤50 Bounded Batches)
                                    ▼                        ▼
                     ┌──────────────────────┐  ┌────────────────────┐
                     │ PostgreSQL 17        │  │ Valhalla (Docker)  │
                     │ + PostGIS 3.6        │  │ Pedestrian Graph   │
                     │ GridCells, Features  │  │ Costing & Matrices │
                     └──────────────────────┘  └────────────────────┘
```

---

## Stack & Services

- **Python 3.14 + Django 6.1.3 + GeoDjango**
- **PostgreSQL 17 + PostGIS 3.6**
- **Valhalla 3.4.0** pedestrian routing service
- **JRC GHS-POP R2023A** 100m native population grid (2025 modelled projection, EPSG:54009)
- **OpenStreetMap** normalized feature ingestion with logical transit aggregation
- **Leaflet 1.9.4** interactive choropleths and thematic facility layers (local offline fallback)

---

## Quick Start (Docker)

### 1. Configure Environment

```bash
cp .env.example .env
```

Ensure `VALHALLA_BASE_URL` is configured for container-to-container communication:
```env
VALHALLA_BASE_URL=http://valhalla:8002
```

### 2. Start Services (with Valhalla Routing Profile)

```bash
# Start PostGIS database, Web app, and Valhalla pedestrian routing container
docker compose --profile routing up -d --build
```

### 3. Verify Health & Stack

```bash
# Readiness check
curl http://localhost:8000/health/ready/

# Stack diagnostic
docker compose exec web python manage.py check_geo_stack
```

### 4. Run Population-Weighted Accessibility Analysis

```bash
# Run analysis on the Noida Sector 62 pilot area
docker compose exec web python manage.py run_accessibility_analysis --study-area noida-sector-62
```

---

## Web Platform Pages

Once the stack is running, access the Analyst Platform in your browser at `http://localhost:8000`:

| Page | URL | Description |
|---|---|---|
| **Overview** | [`http://localhost:8000/`](http://localhost:8000/) | Study area summary, KPI tiles, facility map preview, recent runs list. |
| **Explore** | [`http://localhost:8000/explore/`](http://localhost:8000/explore/) | Full Leaflet analyst map with toggleable categories and score choropleth. |
| **Analyze** | [`http://localhost:8000/analysis/new/`](http://localhost:8000/analysis/new/) | Setup and launch new analysis runs with custom weights and thresholds. |
| **Results** | [`http://localhost:8000/analysis/<id>/`](http://localhost:8000/analysis/1/) | KPIs, category opportunities, marginal time bands, Gini, CSV/GeoJSON exports. |
| **Compare** | [`http://localhost:8000/compare/`](http://localhost:8000/compare/) | Side-by-side run comparison with comparability validation and diffs. |
| **Quality** | [`http://localhost:8000/data/`](http://localhost:8000/data/) | Provenance audit, SHA-256 checks, transit station entrance diagnostics. |
| **Profiles** | [`http://localhost:8000/profiles/`](http://localhost:8000/profiles/) | View and create reusable analysis weighting profiles. |

---

## Versioned REST API (`/api/v1/`)

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/v1/study-areas/` | List study areas, bounding boxes, and population metadata. |
| `GET` | `/api/v1/study-areas/<slug>/summary/` | Full data quality, OSM facility counts, and latest run summary. |
| `GET` | `/api/v1/study-areas/<slug>/features/` | GeoJSON facilities with optional `?category=` and `?bbox=` filtering. |
| `GET` | `/api/v1/study-areas/<slug>/grid/` | GeoJSON population grid cells with optional `?bbox=` filtering. |
| `GET` | `/api/v1/analysis-runs/` | List completed and in-progress analysis runs. |
| `POST` | `/api/v1/analysis-runs/` | Trigger new analysis run with custom categories/weights. |
| `GET` | `/api/v1/analysis-runs/<id>/` | Run metrics, category coverage, quantiles, and source manifest. |
| `GET` | `/api/v1/analysis-runs/<id>/cells/` | GeoJSON cell accessibility results with `?metric=` and `?bbox=`. |
| `GET` | `/api/v1/analysis-runs/<id>/export.csv` | Downloadable CSV with metadata header and cell scores. |
| `GET` | `/api/v1/analysis-runs/<id>/export.geojson` | Downloadable GeoJSON file for GIS analysis (QGIS/ArcGIS). |
| `GET` | `/api/v1/compare/?run_a=<id>&run_b=<id>` | Side-by-side comparative differences and percentage-point shifts. |
| `GET` | `/api/v1/profiles/` | List saved analysis weighting profiles. |
| `POST` | `/api/v1/profiles/` | Create a new named weighting profile. |

---

## Disclosures & Methodology

1. **Pilot Boundary Caveat**:
   The Noida Sector 62 pilot study area is a rectangular query envelope (`28.61–28.63°N, 77.36–77.38°E`), **not an official municipal administrative boundary**. 100% spatial intersection verifies query bounds execution, not municipal planning adherence.

2. **Population Projection Notice**:
   Population figures are derived from **JRC GHS-POP R2023A** calibrated to UN 2025 projections. The 2025 epoch is a modelled projection, not an observed census total. Pixels partially intersecting the boundary are allocated by area weighting under a uniform-within-cell assumption.
   - *Citation:* Schiavina M., Freire S., Carioli A., MacManus K. (2023): GHS-POP R2023A - GHS population grid multitemporal (1975-2030), R2023A. European Commission, Joint Research Centre (JRC). DOI: 10.2905/2FF68A52-5B5B-4A22-8F40-C41DA8332CFE.
   - *License:* Creative Commons Attribution 4.0 International (CC BY 4.0).

3. **OpenStreetMap Attribution**:
   Data © OpenStreetMap contributors, licensed under the Open Database License (ODbL). Facility mapping varies by community contribution; mapped status does not guarantee operational hours, accessibility, or adequate capacity.

4. **Pedestrian Routing & Travel Times**:
   Travel times are calculated using the Valhalla pedestrian routing engine (costing profile `pedestrian`). They reflect road and footpath network topology, **not straight-line Euclidean distance or circular buffers**. Unroutable origins remain unrouted (never coerced to 0 minutes). Pedestrian routing models network connectivity, not real-world sidewalk quality or personal safety.

---

## Automated Tests

Run the full test suite (210 tests):

```bash
docker compose exec web python manage.py test
```

Check migrations and model integrity:

```bash
docker compose exec web python manage.py makemigrations --check --dry-run
```

GeoPulse source code should receive an explicit project license before public release. OpenStreetMap data is © OpenStreetMap contributors and is available under the Open Database License (ODbL); attribution and derivative-database obligations must be reviewed before publishing datasets or reports. Base map tile providers have separate terms from OSM data licensing.
