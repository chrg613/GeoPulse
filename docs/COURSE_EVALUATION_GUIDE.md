# GeoPulse — Django Course Evaluation & Architecture Guide

This document maps core Django full-stack concepts to exact code files, models, views, templates, forms, and URLs in the GeoPulse repository, followed by an evaluator click-through walkthrough script.

---

## 1. Architectural Mapping of Django Concepts

### A. Project & App Structure
- **Root Configuration**: [`config/settings.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/config/settings.py), [`config/urls.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/config/urls.py), [`config/wsgi.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/config/wsgi.py)
- **Modular Django Applications**:
  1. `apps.core`: Infrastructure health checks and system baseline verification ([`apps/core/urls.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/core/urls.py)).
  2. `apps.geography`: Spatial modeling, OSM ingestion, Valhalla pedestrian routing client, topological relationship tracking, and cryptographic audit ([`apps/geography/models.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/geography/models.py)).
  3. `apps.accessibility`: GHS-POP raster downscaling, multi-criteria accessibility engine, versioned REST API v1, and Urban Observatory template UI ([`apps/accessibility/models.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/models.py)).

---

### B. Relational Models, GeoDjango & Migrations
- **Relational Models & Fields**:
  - `StudyArea`: Geographic boundary envelope (`PolygonField`), projected SRID, and metadata ([`apps/geography/models.py#L12`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/geography/models.py#L12)).
  - `ImportBatch`: Cryptographic provenance audit tracking with raw payload SHA-256 and Overpass query hash ([`apps/geography/models.py#L38`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/geography/models.py#L38)).
  - `OSMFeature`: Raw OSM tags (`JSONField`), geometry (`GeometryField`), and category taxonomy (`parks`, `transit`, `education`, `healthcare`, `civic`) ([`apps/geography/models.py#L90`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/geography/models.py#L90)).
  - `OSMRelationMember`: Explicit modeling of OSM relation members, roles, and sequences for multi-entrance metro stations ([`apps/geography/models.py#L160`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/geography/models.py#L160)).
  - `PopulationDataset`: JRC GHS-POP provenance, native CRS (`EPSG:54009`), reference epoch, and raw GeoTIFF SHA-256 ([`apps/accessibility/models.py#L12`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/models.py#L12)).
  - `GridCell`: 100m raster grid cells with foreign keys to `StudyArea` and `PopulationDataset` ([`apps/accessibility/models.py#L51`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/models.py#L51)).
  - `AnalysisProfile`: Analytical configurations (weighting schemes, walking thresholds, walking speed) ([`apps/accessibility/models.py#L93`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/models.py#L93)).
  - `AnalysisRun`: Execution log, deterministic SHA-256 parameter hash, configuration snapshot, and summary metrics ([`apps/accessibility/models.py#L131`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/models.py#L131)).
  - `CellAccessibilityResult`: Per-cell scored results with composite scores, category travel times, snapped candidate coordinates, and routing status ([`apps/accessibility/models.py#L225`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/models.py#L225)).
- **Migrations**:
  - `apps/geography/migrations/0001_initial.py`
  - `apps/geography/migrations/0002_alter_osmfeature_geometry_osmrelationmember.py`
  - `apps/accessibility/migrations/0001_initial.py`
  - `apps/accessibility/migrations/0002_analysisprofile_analysisrun_cellaccessibilityresult.py`

---

### C. URL Routing & Dispatch
- **Root Dispatcher**: [`config/urls.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/config/urls.py)
  - `/admin/` $\rightarrow$ Django Admin site
  - `/health/` $\rightarrow$ System health endpoints
  - `/api/v1/` $\rightarrow$ GeoPulse REST API v1
  - `/` $\rightarrow$ Urban Observatory Web Platform views
- **Application URL Conf**: [`apps/accessibility/urls.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/urls.py) and [`apps/accessibility/api_urls.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/api_urls.py)

---

### D. Views, Request Handling & Context Processors
- **Template-Serving Views**: [`apps/accessibility/views.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/views.py)
  - `overview_view` (`/`): Summary KPIs, facility categorization, population totals, and recent runs.
  - `explore_view` (`/explore/`): Interactive GIS map workbench.
  - `analyze_new_view` (`/analysis/new/`): Form-driven analysis launcher.
  - `analysis_results_view` (`/analysis/<id>/`): Choropleth viewer, category coverage, marginal travel-time bands.
  - `compare_view` (`/compare/`): Side-by-side run delta analysis with comparability checks and self-comparison rejection.
  - `data_quality_view` (`/data/`): Provenance logs, SHA-256 verification, and transit relation diagnostics.
  - `profiles_view` (`/profiles/`), `profile_edit_view` (`/profiles/<id>/edit/`), `profile_delete_view` (`/profiles/<id>/delete/`): Database CRUD for analysis profiles.
- **Global Context Processor**: [`apps/accessibility/context_processors.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/context_processors.py)
  - `study_area_context`: Injects active and available `StudyArea` objects into every template request across the platform.

---

### E. Forms, Validation & CRUD Workflows
- **Django Forms & ModelForms**: [`apps/accessibility/forms.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/forms.py)
  - `AnalysisProfileForm`: `ModelForm` validating category weights ($\ge 0$, at least one positive), travel-time thresholds (positive, strictly ascending integers), and walking speeds.
  - `AnalysisRunLaunchForm`: Server-side validated form for initiating analysis runs with study area and parameter bounds.
- **Database-Backed CRUD**:
  - **Create**: Add custom profile via `/profiles/` with `AnalysisProfileForm`.
  - **Read**: List profiles at `/profiles/` with badge indicators.
  - **Update**: Edit existing profile at `/profiles/<id>/edit/` with validation and error alerts.
  - **Delete**: POST-only endpoint at `/profiles/<id>/delete/` with confirmation prompt and protection preventing deletion of default system profiles (`is_default=True`).

---

### F. Django Admin
- **Geography Admin**: [`apps/geography/admin.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/geography/admin.py)
  - `StudyAreaAdmin`: `list_display`, `search_fields`, `readonly_fields`.
  - `ImportBatchAdmin`: Audit status, SHA-256 hashes, read-only timestamps and metadata.
  - `OSMFeatureAdmin`: Category filters, OSM ID search, source batch tracking.
  - `OSMRelationMemberAdmin`: Member type, role, sequence display.
- **Accessibility Admin**: [`apps/accessibility/admin.py`](file:///Users/chiragsingh/Desktop/geopulse-starter/apps/accessibility/admin.py)
  - `PopulationDatasetAdmin`: Epoch kind, reference year, cell count, checksum.
  - `GridCellAdmin`: Population count, grid key search, study area filters.
  - `AnalysisProfileAdmin`: Category weights, matrix batch size, walk speed.
  - `AnalysisRunAdmin`: Status, runtime duration, parameter hashes, JSON summary metrics.
  - `CellAccessibilityResultAdmin`: Per-cell composite scores and snap distances.

---

### G. Security, CSRF & HTTP Standards
- **CSRF Protection**: Enabled globally via `django.middleware.csrf.CsrfViewMiddleware`. All HTML forms use `{% csrf_token %}`.
- **Safe HTTP Methods**: Mutating operations (profile creation, deletion, analysis execution) enforce `POST` (`@require_POST`). Safe retrieval views enforce `GET` (`@require_GET`).
- **SQL Injection Prevention**: All queries use the Django ORM parameterized interface or PostGIS spatial functions (`ST_Intersects`, `ST_Centroid`). No raw string-concatenated SQL is used.
- **Protected Actions**: System default profiles (`balanced_walk_15m`, `transit_focused_15m`) cannot be deleted.

---

## 2. Step-by-Step Evaluator Walkthrough

Follow this 5-minute click-through sequence to verify the complete full-stack implementation:

### Step 1: Overview Dashboard (`http://localhost:8000/`)
1. Open `http://localhost:8000/` in your browser.
2. Verify the Study Area selector in the header shows **Noida Sector 62 Pilot** (populated globally via `study_area_context`).
3. Check the KPI cards:
   - **Eligible Population**: `76,204` across 468 populated cells (`476 total 100m grid cells, 8 zero-population cells`).
   - **Essential Facilities**: `61 routing destinations` (`69 raw OSM features`).
   - **Reconciliation Notice**: Explains how 2 multi-entrance metro stations aggregate 10 member entrance nodes into 2 logical transit destinations.
4. Click **Batch #5** badge to see data quality verdict: `PASS_WITH_ADVISORIES`.

### Step 2: Interactive Spatial Explorer (`http://localhost:8000/explore/`)
1. Click **Explore** in the left rail.
2. Verify Leaflet loads offline from `static/vendor/leaflet/`.
3. Toggle facility categories (`Parks`, `Transit`, `Education`, `Healthcare`, `Civic`).
4. Click any facility point or polygon to view the popup showing its OSM tags, coordinates, and classification.
5. Click **Toggle Population Grid** to visualize 100m raster cells.

### Step 3: Analysis Setup & Server-Side Form Validation (`http://localhost:8000/analysis/new/`)
1. Click **Analyze** in the left rail.
2. Verify the form loads the study area, population dataset, and weighting profiles.
3. Test server-side validation:
   - Set category weights to 0.0 or enter invalid threshold syntax (e.g. `abc`).
   - Submit and verify server-side error messages prevent execution.
4. Reset to defaults (or select `Balanced 15-Minute Walk`) and click **Run Accessibility Analysis**.
5. The view redirects to the generated `AnalysisRun` results page upon completion.

### Step 4: Results Viewer & Dynamic Choropleth (`http://localhost:8000/analysis/1/`)
1. View the result dashboard for Analysis Run #1.
2. Change the **Metric Selector** dropdown in the map header:
   - Select **15-Minute Composite Score**: Map renders 0–100 opportunity score (teal = high opportunity).
   - Select **Parks Walking Time (minutes)**: Dynamic legend shifts to minute scale (teal = $\le 5$ min walkable, red = $> 15$ min).
   - Select **Education Walking Time (minutes)** or **Transit Walking Time (minutes)**: Verify all 5 categories are selectable.
3. Click a grid cell on the map to inspect its popup displaying population, composite score, and exact walking times.
4. Click **Download Results CSV** or **Export GeoJSON** to verify data export endpoints.

### Step 5: Side-by-Side Run Comparison (`http://localhost:8000/compare/`)
1. Click **Compare** in the left rail.
2. **Test Self-Comparison Rejection**:
   - Select Run #1 as both Run A and Run B.
   - Click **Compare Runs**.
   - Verify the error alert appears: *"Self-comparison rejected: Analysis Run #1 cannot be compared with itself. Please select two distinct runs."*
3. Compare two distinct runs (or run a scenario with altered weights from `/analysis/new/`).
4. If weights differ on the same study area, verify the **Scenario Comparison** badge is displayed.

### Step 6: Data Quality & Cryptographic Provenance (`http://localhost:8000/data/`)
1. Click **Quality** in the left rail.
2. Inspect **Population Dataset Provenance**:
   - Verify each distinct `PopulationDataset` record is displayed in its own card with its Database ID (`#1`, `#2`), cell count (`3 cells` vs `476 cells`), reference epoch (2025), and SHA-256 checksum.
3. Inspect **Logical Transit Station Diagnostics**:
   - View members of Noida Sector 62 and Noida Electronic City stations, showing entrance routing candidates vs excluded platform tracks.
4. Inspect **Ingestion Batches Table**:
   - Differentiates `OSM Overpass` vs `GHSL Raster` batches.
   - Identifies idempotent runs (`Idempotent / No Change`) and cryptographic SHA-256 payload matches.

### Step 7: Database-Backed CRUD for Analysis Profiles (`http://localhost:8000/profiles/`)
1. Click **Profiles** in the left rail.
2. View existing profiles (`balanced_walk_15m`, `transit_focused_15m`).
3. Fill out **Create New Analysis Profile**:
   - Name: `Student Transit Priority`
   - Description: `Prioritizes schools and metro access`
   - Transit Weight: `3.0`, Education Weight: `2.0`, Parks: `1.0`, Healthcare: `1.0`, Civic: `0.5`
   - Thresholds: `5, 10, 15`
   - Click **Save Profile**.
4. Verify the new profile appears in the table with an **Edit** and **Delete** action.
5. Click **Edit**: change a weight or description and save. Verify the update succeeds.
6. Click **Delete**: confirm deletion and verify the profile is removed.
7. Note that default system profiles display `(protected)` and refuse deletion.

### Step 8: Django Admin Site (`http://localhost:8000/admin/`)
1. Navigate to `http://localhost:8000/admin/`.
2. Inspect registered models under `Geography` (`Study areas`, `Import batches`, `OSM features`, `OSM relation members`) and `Accessibility` (`Population datasets`, `Grid cells`, `Analysis profiles`, `Analysis runs`, `Cell accessibility results`).
3. Check search, list filters, and read-only provenance fields.
