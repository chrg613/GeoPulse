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


---

## Phase 2C: Infrastructure Gap Analysis

### New Django Concepts Demonstrated

#### Domain Service Pattern (`apps/accessibility/analysis/gaps.py`)
Gap analysis metrics are derived purely from persisted `CellAccessibilityResult` records — no new Valhalla routing calls and no new DB tables. The service exposes four pure functions:

| Function | Purpose |
|---|---|
| `compute_coverage_summary(run_id, threshold, categories)` | Per-category covered/underserved/unknown population and cell counts |
| `compute_marginal_bands(run_id, categories)` | Mutually exclusive time-band shares (0–5, 5–10, 10–15, >15 min) |
| `compute_cell_deprivation(run_id, threshold, categories, weights)` | Per-cell gap count + weighted deprivation score, sorted descending |
| `compute_study_area_summary(run_id, threshold, categories)` | Multi-category gap distribution, worst category, pop-weighted medians |
| `validate_gap_request(run, threshold, categories)` | Input validation with structured error messages |

**Coverage definition:** A cell is covered for a category when `min_duration_minutes ≤ T` **and** status is not `beyond_threshold`. Missing keys are classified as `unknown` — never coerced to covered.

**Population denominator:** Eligible population = sum of cells with `GridCell.population_count > 0`. NoData cells are excluded at ingestion and never appear in results. Zero-pop cells contribute 0 to population totals but are counted in cell tallies for spatial completeness.

**Deprivation score:** Weighted sum of underserved category flags, normalized to [0, 1]. With equal weights (1.0 each across 5 categories), `weighted_score = gap_count / 5`. Zero-weight categories contribute 0 regardless of underserved status. Semantically distinct from the existing composite opportunity score.

#### Paginated API Responses
Three new REST endpoints added to `apps/accessibility/api_views.py`:

```
GET /api/v1/analysis-runs/<id>/gaps/
GET /api/v1/analysis-runs/<id>/gaps/cells/
GET /api/v1/analysis-runs/<id>/gaps/export/
```

Pagination on the cells endpoint uses Django's built-in `Paginator` with stable ordering (`gap_count DESC`, `grid_key ASC`). The export endpoint is **unpaginated** — it returns all rows as CSV or GeoJSON for download. Validation rejects: non-SUCCEEDED runs (409), unknown threshold values (400), unknown or run-absent categories (400).

#### Gap Analysis View Handler (`apps/accessibility/views.py`)
`gap_analysis_view` at `/analysis/<run_id>/gaps/` uses `get_object_or_404(AnalysisRun, pk=run_id, status=SUCCEEDED)` to enforce run-state precondition. The view passes available/selected categories and threshold to the template without pre-computing metrics — all data loads asynchronously via JavaScript fetch calls to the API endpoints.

#### URL Routing
- `apps/accessibility/urls.py` → `path("analysis/<int:run_id>/gaps/", ...)` → `gap_analysis` name
- `apps/accessibility/api_urls.py` → three new `analysis-runs/<int:run_id>/gaps/...` paths

---

### Step 9: Infrastructure Gap Analysis (`http://localhost:8000/analysis/4/gaps/`)

1. Navigate to `http://localhost:8000/analysis/4/` (Run #4).
2. Click **Gap Analysis** button in the top-right action bar.
3. **Verify Threshold Tabs** — click 5 min / 10 min / 15 min tabs and confirm coverage cards update accordingly.
4. **Coverage Cards** — verify at T=15:
   - Parks: 100.0% covered
   - Transit: 83.52% covered (63,645 residents)
   - Education: 58.3% covered (44,429 residents)
   - Healthcare: 53.85% covered (41,035 residents)
   - Civic: 79.08% covered (60,265 residents)
5. **Marginal Band Chart** — verify bands are mutually exclusive (cells classified into exactly one band per category). Parks has no >15min band; Healthcare has the largest >15min share.
6. **Choropleth Map** — verify 476 coloured cell centroids appear. Green = 0 gaps; Yellow = 1 gap; Orange = 2 gaps; Red = 3+ gaps.
7. **Cell Inspector** — click any red cell and verify the inspector panel shows grid key, population, gap count, weighted score, and per-category travel times with correct status pills.
8. **Top Underserved Cells Table** — verify top 20 cells sorted by gap count descending. The first 14 rows should show gap_count=4.
9. **Category Filter** — uncheck a category (e.g. Parks) and verify the threshold link reloads with the reduced category set.
10. **Exports**:
    - Click **↓ CSV** → verify download with 477 lines (1 header + 476 data rows)
    - Click **↓ GeoJSON** → verify FeatureCollection with 476 features
11. **API validation** — confirm:
    - `GET /api/v1/analysis-runs/4/gaps/?threshold=7` → 400
    - `GET /api/v1/analysis-runs/4/gaps/?categories=cafes` → 400
    - `GET /api/v1/analysis-runs/999/gaps/` → 404
12. **Methodology Box** — confirm disclosures are present: GHS-POP attribution, ODbL routing attribution, uniform-within-cell population disclosure, and pilot-area caveat.

---

### New Tests (Phase 2C — `test_phase2c_gaps.py`)

58 new tests across 7 test classes:

| Class | Tests | What is verified |
|---|---|---|
| `TestCoverageSummary` | 5 | Monotone nesting, eligible-pop denominator, zero-pop handling, beyond_threshold semantics, exact boundary |
| `TestMarginalBands` | 3 | Mutual exclusivity, beyond_threshold → gt_15, population-weighted pct |
| `TestCellDeprivation` | 6 | Gap counts, stable sort, equal/custom/zero weights, category_statuses completeness, [0,1] bounds |
| `TestStudyAreaSummary` | 5 | Multi-gap distribution, eligible pop, worst category, cell count sum |
| `TestValidateGapRequest` | 5 | Valid/invalid thresholds, unknown categories, valid subsets |
| `TestGapsAPI` | 8 | 200/400/404/409 codes, coverage keys, run scoping |
| `TestGapsCellsAPI` | 5 | GeoJSON structure, pagination, sorting, bad input |
| `TestGapsExportAPI` | 6 | CSV/GeoJSON format, row counts, bad format rejection |
| `TestGapAnalysisView` | 9 | 200/404, template used, context values, threshold validation, category filter, results page link |
| `TestNoidaPilotApproximations` | 6 | Monotone coverage, eligible pop, transit/healthcare coverage, null→unknown preservation |

---

## Phase 2D: Facility Placement Scenarios

### New Files

| File | Purpose |
|---|---|
| `apps/accessibility/analysis/placement.py` | Pure optimisation functions (no ORM/routing): `build_cell_baselines`, `build_coverage_sets`, `greedy_maximum_coverage`, `compute_cell_outcomes`, `assemble_result`; dataclasses `CellBaseline`, `CandidateSite`, `SelectionResult`, `CellScenarioOutcome`, `PlacementResult` |
| `apps/accessibility/analysis/placement_service.py` | ORM + Valhalla integration: `run_placement_scenario`, `_chunked_matrix`, `_validate_candidate_coords`; exceptions `PlacementError`, `PlacementValidationError`, `PlacementTooLargeError`, `PlacementRoutingError` |
| `apps/accessibility/migrations/0003_phase2d_placement_scenarios.py` | Migration: creates `FacilityPlacementScenario`, `FacilityPlacementCandidate`, `FacilityPlacementSelection` |
| `apps/accessibility/tests/test_phase2d_placement.py` | 46 tests across 18 test categories |
| `templates/facility_planning.html` | Leaflet map page — click-to-add candidates, form submission, results panel |
| `templates/facility_scenario_detail.html` | Persisted scenario detail view |

### Modified Files (Phase 2D additions)

| File | What changed |
|---|---|
| `apps/accessibility/models.py` | Added `FacilityPlacementScenario`, `FacilityPlacementCandidate`, `FacilityPlacementSelection` models |
| `apps/accessibility/admin.py` | Admin registration + inlines for all three new models |
| `apps/accessibility/forms.py` | Added `FacilityPlacementForm` with coordinate JSON validation |
| `apps/accessibility/api_views.py` | Added `placement_scenarios_create`, `placement_scenario_detail`, `placement_scenario_cells`, `placement_scenario_export` |
| `apps/accessibility/api_urls.py` | 4 new placement URL patterns under `/api/v1/` |
| `apps/accessibility/urls.py` | `facility_planning` and `facility_scenario_detail` page routes |
| `apps/accessibility/views.py` | Added `facility_planning_view` and `facility_scenario_detail_view` |
| `templates/results.html` | Added "Plan Facilities" button linking to `facility_planning` view |

### Key Architecture Decisions

| Decision | Rationale |
|---|---|
| Three-valued baseline (covered/underserved/unknown) | Prevents unknown routing status from inflating coverage claims; only confirmed underserved cells contribute to marginal benefit |
| Greedy max-coverage (not LP/ILP) | Deterministic, O(K*C*N), no external solver dependency; globally optimal only for submodular functions — disclosed in UI |
| Synchronous execution <= 2000 cells | Keeps UX simple; async task queues (Celery) are a 2E+ concern |
| Valhalla batch limit 50x50 | Respects Valhalla matrix API constraints; _chunked_matrix stitches sub-results transparently |
| Transit excluded from placement | Physical access points are meaningful placement targets; transit stop placement requires different domain logic |

### New API Endpoints

| Method | URL | Description |
|---|---|---|
| POST | /api/v1/analysis-runs/<run_id>/placement-scenarios/ | Create and run a placement scenario |
| GET | /api/v1/placement-scenarios/<scenario_id>/ | Retrieve scenario summary + selected sites |
| GET | /api/v1/placement-scenarios/<scenario_id>/cells/ | Paginated per-cell outcomes (GeoJSON) |
| GET | /api/v1/placement-scenarios/<scenario_id>/export/ | CSV / GeoJSON export (?format=csv or ?format=geojson) |

### New Tests (Phase 2D -- test_phase2d_placement.py)

46 tests across 18 test classes. All 347 tests pass (301 Phase 2A/2B/2C + 46 Phase 2D).

### Methodology Disclosures

Greedy heuristic -- not globally optimal. Selected sites are hypothetical pedestrian access points only. No implication of land availability, zoning, planning permission, or cost. Population: GHS-POP R2023A modelled estimates. Routing: Valhalla pedestrian via OpenStreetMap (ODbL).

---

## Phase 2E: Reports, Workspaces & Reliable Background Jobs

### New Files

| File | Purpose |
|---|---|
| `apps/reports/models.py` | `Report` model with PDF metadata (file path, checksum, file size, status, fingerprint, Celery task ID, owner). |
| `apps/reports/renderers.py` | Pure server-side PDF renderers using WeasyPrint for Accessibility Audit, Gap Analysis, and Facility Placement Scenario reports. |
| `apps/reports/tasks.py` | Celery asynchronous task `render_report` with retry logic, idempotent status guards, and graceful synchronous fallback. |
| `apps/reports/views.py` | Web views for login, logout, registration, personal workspace dashboard, and report centre. |
| `apps/reports/api_views.py` | Versioned REST API endpoints for workspace summary, report creation, retrieval, streaming PDF download, retry, and deletion. |
| `apps/reports/urls.py` | Page route configuration for `/login/`, `/logout/`, `/register/`, `/workspace/`, `/reports/`. |
| `apps/reports/api_urls.py` | API route configuration under `/api/v1/` for workspace summary and report operations. |
| `apps/reports/admin.py` | Django admin registration for `Report` model with search, filters, and raw ID lookups. |
| `apps/reports/migrations/0001_initial.py` | Initial migration creating the `Report` table with explicit indexes and foreign keys. |
| `apps/accessibility/migrations/0004_phase2e_owner_fields.py` | Schema migration adding nullable `owner` foreign keys to `AnalysisRun`, `AnalysisProfile`, and `FacilityPlacementScenario`. |
| `apps/reports/templates/reports/accessibility_audit.html` | High-quality printable HTML/CSS report template for Infrastructure Accessibility Audits. |
| `apps/reports/templates/reports/gap_analysis.html` | Printable HTML/CSS report template for Infrastructure Gap Analysis with deprivation breakdown. |
| `apps/reports/templates/reports/placement_scenario.html` | Printable HTML/CSS report template for Facility Placement Scenarios with greedy selections and diagnostics. |
| `templates/auth/login.html` | Authentication sign-in template adhering to GeoPulse dark theme with demo bypass notes. |
| `templates/auth/register.html` | Public user registration template using Django's standard UserCreationForm. |
| `templates/workspace/dashboard.html` | Personal analyst workspace dashboard showing owned runs, shared demo runs, custom profiles, scenarios, and recent reports. |
| `templates/workspace/report_centre.html` | Report management interface with status badges, live auto-polling, download links, regeneration, and deletion. |
| `apps/reports/tests/test_phase2e_reports.py` | Comprehensive test suite covering authentication, ownership access controls, PDF rendering, Celery tasks, and file cleanup. |
| `config/celery_app.py` | Celery application configuration with Redis broker/backend and task autodiscovery. |

### Core Django Concepts Demonstrated

1. **Authentication & User System**:
   - Built on `django.contrib.auth` with standard `User` model, `AuthenticationForm`, and `UserCreationForm`.
   - CSRF protection on all mutating endpoints (`@require_POST` / session CSRF headers).
   - Clean login/logout flows and `@login_required` decorators for protected workspace views.
2. **Resource Ownership & Fine-Grained Permissions**:
   - `owner` Foreign Key (`null=True, blank=True, on_delete=SET_NULL`) on domain models.
   - Dual-mode access policy: shared demo records (`owner=None`) are globally readable, while user-created records are private to their creator.
   - Cross-user data isolation: attempting to inspect, export, or compare another user's private run/scenario returns `404 Not Found` (never leaking existence).
   - System default profiles are protected from deletion or modification by non-staff users.
3. **Background Job Queue & Asynchronous Processing**:
   - Celery worker integrated with Redis message broker and result backend.
   - Lightweight task parameters: only model primary keys are passed over Redis; heavy geospatial geometries remain in PostGIS.
   - Idempotency guards prevent duplicate rendering if tasks are redelivered.
   - Automatic fallback to synchronous execution when Celery or Redis is unreachable in constrained test environments.
4. **Server-Side PDF Artifact Generation**:
   - Deterministic PDF generation powered by WeasyPrint and Jinja/Django templates.
   - Generated PDF files stored safely in `data/reports/` outside the Git repository and excluded via `.gitignore`.
   - SHA-256 integrity checksums and file sizes persisted in the database.
   - Secure file streaming via Django's `FileResponse`.

### Evaluator Demo Walkthrough

1. **Sign In & Workspace**:
   - Open `http://localhost:8000/login/` and sign in (or click "Register" to create an account).
   - Navigate to `/workspace/` to view your personal dashboard. Notice the summary count of owned vs. shared demo runs.
2. **Generate Accessibility Audit PDF**:
   - Visit an existing completed run at `/analysis/1/`.
   - Click the purple **Audit PDF** button in the top action bar.
   - The browser redirects to `/reports/` (Report Centre). The status transitions from `queued` -> `running` -> `succeeded`.
   - Click **↓ Download** to inspect the rendered PDF, complete with executive summaries, source dataset citations, and methodology disclosures.
3. **Generate Gap & Placement PDFs**:
   - Visit `/analysis/1/gaps/` and click **Gap PDF**.
   - Visit any completed placement scenario at `/scenarios/1/` and click **Scenario PDF**.
   - Download both reports from `/reports/` and verify formatting and page numbering.
4. **Ownership Verification**:
   - Log in as another user (e.g. `test_user_2`).
   - Try accessing `/analysis/<id>/` or `/scenarios/<id>/` belonging to the first user.
   - Confirm the server returns `404 Not Found`.

---

## 8. Phase 2F — Multi-Region Location Platform & Dynamic Data Provisioning

### What Phase 2F Adds

Phase 2F removes the initial Noida-only pilot boundary constraint and establishes a controlled, multi-region analytical platform. It introduces:
1. **Location Autocomplete & Place Discovery**: Integrates external geocoding providers (Photon by default) via a clean Django adapter with geographic hierarchy and place classification (identifying polygon-capable boundaries vs. point-only POIs).
2. **Exact OSM Boundary Acquisition**: Retrieves exact OSM objects via Overpass, stitches way and relation members into outer/inner rings using Shapely `linemerge` and `polygonize`, and handles holes and multipolygon components.
3. **Geometry Validation & Fallbacks**: Enforces strict topological validity, planar ground area limits (0.001 to 2,500 km²), vertex caps (max 50,000), and antimeridian rejection. Supports manual Leaflet polygon drawing and GeoJSON file uploads.
4. **Dynamic StudyArea Creation & Duplicate Detection**: Persists analytical boundaries into Django `StudyArea` with boundary classification, provenance tracking, owner semantics, and duplicate prevention via canonical source IDs and spatial Jaccard overlap (IoU ≥ 0.98).
5. **Asynchronous Data Preparation Lifecycle**: Tracks preparation states (`created` $\rightarrow$ `preparation_queued` $\rightarrow$ `preparing` $\rightarrow$ `ready` / `partially_ready` / `failed`) via `StudyAreaPreparation` (Celery/Redis) with live polling, component status tracking, retries, and cancellation.
6. **Regional Data Provisioning & Multi-Tile Raster Reading**: Catalogs reusable data assets in `RegionalDataArtifact` (OSM PBF extracts, GHS-POP GeoTIFFs, Valhalla routing graphs). Multi-tile windowed raster reader ingests intersecting GHS-POP tiles without bilinear resampling. Reuses existing regional assets across multiple StudyAreas.
7. **Storage Lifecycle & Safe Cleanup**: Includes `cleanup_artifacts` management command (defaulting to DRY-RUN) with active reference protection ensuring no artifact linked to active StudyAreas or AnalysisRuns is ever deleted.

### Key Files Created / Modified

| File | Purpose / Role in Architecture |
|---|---|
| `apps/geography/models.py` | Extended `StudyArea` (owner, status, boundary_kind, boundary_source_ref, area_km2). Added `RegionalDataArtifact`, `StudyAreaDatasetLink`, `StudyAreaPreparation`. |
| `apps/geography/locations/geocoder.py` | `LocationSuggestion` DTO, `GeocoderProvider` protocol, and `PhotonGeocoderProvider` with suggestion classification and caching. |
| `apps/geography/locations/boundary.py` | `OSMBoundaryService` querying Overpass by exact OSM ID and assembling MultiPolygons with holes. |
| `apps/geography/locations/validators.py` | `validate_boundary_geometry` checking MultiPolygon/Polygon, topology validity, ring closure, planar area, vertex limits, and antimeridian. |
| `apps/geography/locations/upload.py` | `validate_uploaded_geojson` supporting FeatureCollection, Feature, or Geometry payloads with 5 MB ceiling. |
| `apps/geography/locations/study_area_service.py` | `create_study_area` and `check_for_duplicates` with canonical source ref and spatial IoU matching. |
| `apps/geography/locations/study_area_views.py` | REST API endpoints for StudyArea collection, creation, details, prepare, status, retry, and cancellation. |
| `apps/geography/preparation/service.py` | `run_preparation_pipeline` orchestrating artifact discovery, OSM reuse, multi-tile population ingestion, and Valhalla graph verification. |
| `apps/geography/preparation/artifacts.py` | `discover_and_register_local_artifacts`, `find_covering_artifacts`, and `link_artifacts_to_study_area`. |
| `apps/geography/preparation/population.py` | `MultiTilePopulationService` for windowed reading across intersecting GHS-POP raster tiles without bilinear resampling. |
| `apps/geography/preparation/routing_verifier.py` | `verify_routing_coverage` verifying active Valhalla graph extent and route snapping before routing execution. |
| `apps/geography/tasks.py` | Celery asynchronous task `prepare_study_area_task` with bounded retries and idempotent execution. |
| `apps/geography/management/commands/cleanup_artifacts.py` | Management command auditing regional artifact storage with dry-run default and reference protection. |
| `templates/add_study_area.html` | Location search, Leaflet boundary preview, drawing/upload tools, and preparation dashboard. |
| `templates/data_quality.html` | Updated to display Section 4: Regional Data Artifacts & Storage Inventory. |
| `templates/base.html` | Added "+ Add Area" navigation button and dynamic boundary status badges in the top command bar. |
| `apps/geography/tests/test_phase2f_locations.py` | 16 unit tests covering autocomplete, boundary assembly, geometry validation, and upload parsing. |
| `apps/geography/tests/test_phase2f_studyarea_lifecycle.py` | 13 unit tests covering StudyArea creation, duplicate detection, permissions, detail API, and Celery lifecycle. |
| `apps/geography/tests/test_phase2f_artifact_reuse.py` | 7 unit tests covering artifact registration, multi-area reuse, out-of-bounds rejection, and idempotency. |
| `apps/geography/tests/test_phase2f_cleanup.py` | 2 unit tests covering dry-run default and active reference protection in `cleanup_artifacts`. |
| `apps/geography/tests/test_phase2f_ui.py` | 3 integration tests covering Add Study Area UI, Data Quality inventory table, and private study area isolation. |

### Core Django / Spatial Concepts Demonstrated

1. **GeoDjango MultiPolygon & Geometry Topology Operations**:
   - Advanced spatial predicates (`covers`, `intersects`, `intersection`, `union`, `area`).
   - Coordinate reference system transformations (source EPSG:4326 to native EPSG:54009 Mollweide and projected UTM EPSG:32643).
   - Spatial indexing via PostgreSQL GiST indexes on `boundary` and `coverage_extent`.
2. **Third-Party Service Decoupling & Provider Pattern**:
   - Pluggable `GeocoderProvider` interface isolating external geocoders behind a stable DTO contract.
   - Resilient HTTP requests with bounded timeouts, retries, and caching via Django cache.
3. **Multi-Step Asynchronous Pipeline (Celery + Redis)**:
   - Discrete preparation stages with deterministic fingerprints preventing duplicate in-flight processing.
   - Comprehensive component status breakdown (`osm_status`, `population_status`, `routing_status`).
   - Structured JSON logging stored directly on the preparation model for real-time frontend terminal updates.
4. **Storage Lifecycle & Safe Maintenance Pattern**:
   - Heavy geospatial datasets (PBF, GeoTIFF, routing graph bundles) stored in the filesystem/volume, while lightweight metadata and coverage geometries reside in PostgreSQL.
   - Strict Dry-Run default for administrative maintenance commands with active relational protection (`StudyAreaDatasetLink.is_active`).

### Evaluator Demo Walkthrough

1. **Open Location Discovery UI**:
   - Navigate to [`http://localhost:8000/study-areas/add/`](http://localhost:8000/study-areas/add/) (or click **+ Add Area** in the top navigation bar).
2. **Search Location**:
   - Type `Indirapuram` or `Noida Sector 18` into the location search input.
   - Observe the debounced autocomplete suggestions showing the place name, hierarchy (`Noida, Uttar Pradesh, India`), and the green **Boundary Available** badge.
3. **Preview Real Boundary**:
   - Click a suggestion. The system fetches the exact boundary from Overpass and displays the verified MultiPolygon on Leaflet.
   - Inspect the metadata card showing computed planar area in km², vertex count, polygon components, holes, and classification.
4. **Create StudyArea**:
   - Click **Confirm & Create StudyArea**.
   - The boundary is validated on the server, duplicate checks run, and the StudyArea is created with status `CREATED`.
5. **Prepare Regional Data**:
   - Click **Prepare Regional Data**.
   - The asynchronous preparation pipeline launches. The UI polls the Celery task progress every 2 seconds.
   - Watch the component badges update:
     - OpenStreetMap Features: `REUSED` / `READY`
     - Population Raster Grid: `REUSED` / `READY`
     - Pedestrian Routing Graph: `READY`
   - Review the live diagnostic log terminal. Once completed, the status badge turns green (`READY`) and the **Open in Explore** button appears.
6. **Open in Explore**:
   - Click **Open in Explore**.
   - Notice the Leaflet map automatically centers and fits bounds to the newly created StudyArea boundary.
7. **Storage Lifecycle Audit**:
   - In a terminal, run:
     ```bash
     docker compose exec web python manage.py cleanup_artifacts
     ```
   - Observe the tabular output listing all regional PBF extracts, GHS-POP tiles, and Valhalla graph bundles with their sizes, active references, and dry-run protection status.
8. **Verify Non-Regression of Seeded Noida Pilot**:
   - Switch back to `Noida Sector 62 Pilot` using the Study Area selector in the command bar.
   - Confirm all previous Phase 1–2E features (Explore, Analyze, Gap Analysis, Facility Placement, Report Centre) remain 100% operational.
