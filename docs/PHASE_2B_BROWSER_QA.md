# GeoPulse Phase 2B — Browser QA & Live Verification Report

**Environment**:
- Django 6.1.3 on Python 3.14 (Alpine Linux container `web-1`)
- PostGIS 17-3.6 on PostgreSQL 17 (`db-1`)
- Valhalla 3.4.0 Pedestrian Routing Service (`valhalla-1`, port 8002)
- Leaflet 1.9.4 (local vendored static assets in `/static/vendor/leaflet/`)
- Baseline Commit: `0cacd7b: feat: complete GeoPulse accessibility platform and Phase 2A`
- Verification Date: November 10, 2026

---

## 1. Acceptance Criteria Checklist & Observed Results

| # | Test Scenario / Acceptance Criterion | Verification Action | Observed Result | Status |
|---|---------------------------------------|---------------------|-----------------|:------:|
| **1** | **Initial Workspace Load & Bounds** | Navigate to `http://localhost:8000/explore/` | Page loads with HTTP 200. OpenStreetMap basemap initializes with Leaflet 1.9.4. Map automatically fits exact bounds of `StudyArea.boundary` (Noida Sector 62, `[77.355, 28.608, 77.388, 28.636]`). No hardcoded coordinates in client code. Scale bar renders in bottom-left. | **PASS** |
| **2** | **Independent Layer Toggles** | In the Layer Manager panel, toggle each checkbox independently: <br>• Study Area Boundary<br>• Facilities<br>• Transit: Metro Stations<br>• Transit: Station Entrances<br>• Population Grid (100m)<br>• Analysis Results Grid<br>• Pedestrian Isochrones | Every layer can be shown or hidden dynamically without page reload. Panes enforce strict vertical stacking order: Basemap (0) &rarr; Grids (350) &rarr; Isochrones (400) &rarr; Boundary (450) &rarr; Entrances (500) &rarr; Facilities (550) &rarr; Highlight (600). Polygons never obscure point markers. | **PASS** |
| **3** | **Category & Access Filters** | Uncheck **Parks & Recreation**; change Access Classification from "All" to "Public & Permissive only" | Parks circle markers immediately disappear from map. Total visible facilities counter updates instantly. Category counts accurately display visible features per category (34 Parks, 5 Education, 4 Civic, 1 Healthcare, 13 Transit). Access filter restricts returned features without inferring public access when unspecified. | **PASS** |
| **4** | **Logical Metro Station De-duplication** | Click the **Noida Sector 62** metro station marker (`relation/9679125`) | Station appears as **one logical station destination** in the main Transit layer. Subsumed member nodes (Gate 1, Gate 2, Lift 3, Lift 4, track stops) are NOT duplicated as independent stations. Total transit destinations = 13 (2 metro stations + 11 bus stops), whereas raw OSM features = 25. Inspector drawer displays: <br>• Relation ID: `9679125`<br>• 7 Members (4 Entrances, 3 Excluded)<br>• List of 4 gates/lifts with individual coordinates and "Route ▶" buttons<br>• Excluded track members explicitly labeled (`stop_position`, `station_centroid`). | **PASS** |
| **5** | **Population Grid & Zero/NoData Semantics** | Enable Population Grid and select cell `noida-sector-62_pop2_c1928_r5169` | Inspector drawer opens displaying: <br>• Grid key: `noida-sector-62_pop2_c1928_r5169`<br>• Modelled Population: `0.0 residents`<br>• Raw Source Pixel: `0.0`<br>• Area Fraction: `100.0%`<br>• Cell Area: `10,000 m² (1.0 ha)`<br>• Status: `True Zero Population Cell`<br>• Dataset citation: `GHS-POP R2023A 2025 (JRC, CC BY 4.0)`<br>• Explicit explanation that NoData pixels were skipped during ingestion and this cell represents valid zero-density land area. | **PASS** |
| **6** | **Accessibility Result Cell Inspection** | Select "15-Min Composite Access Score (Run #1)" from Thematic Analysis dropdown and click cell `cell_0` | Choropleth renders smoothly with 5-class color ramp (rose to emerald). Inspector drawer shows: <br>• 15-Min Composite Score: `40.0 / 100`<br>• Category walking times table: Parks (4.5 min, reachable), Transit (7.0 min, reachable)<br>• Healthcare: `Unreachable (null)` — null status preserved, never coerced to 0. | **PASS** |
| **7** | **On-Demand Pedestrian Isochrone** | Select facility, pick **15 min**, click "Generate 15-Min Isochrone"; also test "Click Map to Route" mode at `[77.3735, 28.6170]` | Loading spinner displays: "Routing pedestrian paths via Valhalla...". Real Valhalla pedestrian isochrone polygon returns in ~0.5s. Multi-vertex polygon contour renders on `isochronePane` with distinct stroke, fill (`#bf4040`), and duration popup. Map automatically fits isochrone extent. Legend updates to show Reachable Pedestrian Area. "Clear Active Isochrone" button removes layer cleanly. | **PASS** |
| **8** | **Feature Search with Instant Zoom** | Type `Gate Number 1` in the Find Feature search box; then type `nonexistent123` | Search dynamically filters loaded features. First match (`Noida Sector 62 Metro Station Gate Number 1`) flies the map smoothly (`map.flyTo`, zoom 17), highlights the marker with amber selection ring, and opens the inspector. For `nonexistent123`, a clear red alert appears: `No features match "nonexistent123" in loaded data` without throwing errors. | **PASS** |
| **9** | **StudyArea Switching & Stale Overlay Cleanup** | Switch StudyArea in top command bar dropdown | Page reloads cleanly with requested study area; clears previous markers, resets bounds to new study area boundary, and prevents stale overlays from previous study areas. | **PASS** |
| **10** | **Routing Error Handling & CSRF Protection** | Submit an isochrone request with out-of-bounds coordinates `[77.5946, 12.9716]` (Bangalore); also test CSRF enforcement | Backend intercepts request, checks boundary tolerance, and returns HTTP 400 Bad Request with `code: "out_of_bounds"`: `"Origin coordinates (77.59460, 12.97160) are outside the study area boundary."` Client UI displays red alert banner without crashing. Session request without CSRF token is blocked with HTTP 403 Forbidden. | **PASS** |

---

## 2. API Endpoint Verification Summary

### A. Isochrone Endpoint
- **URL**: `POST /api/v1/study-areas/<slug>/isochrone/`
- **Payload**:
  ```json
  {
    "origin": [77.3735, 28.6170],
    "contours_minutes": [5, 10, 15]
  }
  ```
- **Response**: `200 OK` (GeoJSON FeatureCollection with Valhalla polygon geometry and metadata disclaimer).
- **Validation Rules**:
  - Rejects non-POST requests with `405 Method Not Allowed`.
  - Enforces Django CSRF protection for session requests.
  - Rejects invalid/malformed JSON with `400 Bad Request` (`bad_json`).
  - Rejects missing/non-numeric origin with `400 Bad Request` (`invalid_origin`).
  - Rejects out-of-bounds coordinates with `400 Bad Request` (`out_of_bounds`).
  - Rejects durations outside `{5, 10, 15}` with `400 Bad Request` (`invalid_contours`).
  - Gracefully converts Valhalla connection/timeout failures to `503 Service Unavailable` (`service_unavailable`).

### B. Transit Entrances Sublayer Endpoint
- **URL**: `GET /api/v1/study-areas/<slug>/transit-entrances/`
- **Response**: `200 OK` (GeoJSON FeatureCollection of 6 subway entrance nodes in Noida Sector 62, linked to their parent station relations).

### C. Feature Detail Endpoint
- **URL**: `GET /api/v1/study-areas/<slug>/features/<id>/`
- **Response**: `200 OK` with full raw tags, geometry type, access rating, source access tag, and logical station structure (eligible entrances vs excluded track members).

### D. Grid Cell Detail Endpoint
- **URL**: `GET /api/v1/study-areas/<slug>/grid/<id>/?run_id=<run_id>`
- **Response**: `200 OK` with model population, raw population, area fraction, cell area, dataset provenance, zero-population vs NoData status, and optional accessibility run scores.

---

## 3. Automated Test Execution

Run command:
```bash
docker compose exec web python manage.py test apps.accessibility.tests.test_explorer_phase2b
```

Output:
```text
Found 21 test(s).
Creating test database for alias 'default'...
System check identified no issues (0 silenced).
.....................
----------------------------------------------------------------------
Ran 21 tests in 0.532s

OK
Destroying test database for alias 'default'...
```

Full platform test suite:
```bash
docker compose exec web python manage.py test
```
Result: **243 passed, 0 failures, 0 errors**.
