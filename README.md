# GeoPulse — Urban Accessibility & Infrastructure Analyzer

GeoPulse is a research-oriented GIS application for measuring how well urban neighbourhoods are served by essential facilities. The intended differentiator is **network-based, population-aware, explainable accessibility analysis**, not a map that merely counts nearby points.

> Current state: foundation scaffold. The database, Django project, health checks, initial spatial schema, methodology notes, and parallel agent task briefs are included. The OSM ingestion, routing adapter, scoring engine, UI, and reports are intentionally not represented as implemented yet.

## Product direction

For a bounded study area, GeoPulse will:

1. ingest and preserve a versioned snapshot of OpenStreetMap features;
2. create a regular analysis grid in a suitable local projected CRS;
3. calculate pedestrian travel times from grid origins to mapped facilities using a routing engine;
4. compute cumulative-opportunity, population-coverage, and distribution/equity indicators;
5. explain each score and its data coverage/limitations;
6. compare neighbourhoods using the same analysis profile and compatible data snapshots; and
7. export a reproducible spatial audit (PDF plus CSV/GeoJSON).

Read `docs/PROJECT_CHARTER.md`, `docs/ARCHITECTURE.md`, `docs/SCORING_METHOD.md`, and `docs/SCENARIO_OPTIMIZATION.md` before implementing features.

## Stack baseline

- Python 3.14
- Django 6.1.3 + GeoDjango
- PostgreSQL 17 + PostGIS 3.6
- Docker Compose for reproducible local services
- Valhalla as the planned pedestrian routing engine (introduced after OSM graph-tile preparation)
- OpenStreetMap via bounded Overpass queries for the first pilot; regional PBF extracts for reproducible routing builds
- Leaflet.js for map presentation (later milestone)

The app container installs the native GEOS/GDAL/PROJ libraries needed by GeoDjango. This avoids requiring those libraries to be compiled or linked against Homebrew Python on the host Mac. The upstream `postgis/postgis:17-3.6` image currently publishes `amd64`; the supplied Compose configuration explicitly uses `linux/amd64` so it also runs on Apple Silicon through Docker Desktop emulation. That database container may be slower under emulation. The `POSTGIS_IMAGE` and `POSTGIS_PLATFORM` variables can be overridden after verifying an alternative multi-architecture image.

## Quick start (Docker required)

1. Install Docker Desktop and start it.
2. In this directory, create the local environment file:

   ```bash
   cp .env.example .env
   ```

3. Build and start the database and Django app:

   ```bash
   docker compose up --build
   ```

4. Check the endpoints:

   - Liveness: <http://localhost:8000/health/live/>
   - Readiness (includes a PostGIS query): <http://localhost:8000/health/ready/>

5. Run the initial stack diagnostic and tests:

   ```bash
   docker compose exec web python manage.py check_geo_stack
   docker compose exec web python manage.py test
   ```

The web container runs migrations on startup for local development. Do not copy that startup pattern unchanged into a production deployment.

## Without Docker

Native GeoDjango installation on macOS requires compatible GEOS, GDAL, PROJ, and PostGIS libraries. Use the official GeoDjango macOS instructions and verify their library paths before trying a host-native install. The Docker route above is the supported project path for the first milestone.

## Commands

```bash
docker compose up --build                  # start local development stack
docker compose down                       # stop stack; keep database volume
docker compose down -v                    # destructive: remove database volume
docker compose exec web python manage.py check_geo_stack
docker compose exec web python manage.py test
docker compose exec web python manage.py makemigrations
docker compose exec web python manage.py migrate
```

## Repository rules

- Never commit `.env`, credentials, downloaded OSM extracts, raw OSM payloads, generated tiles, or exports containing user data.
- Do not run large or repeated queries against public Overpass instances. Cache source responses and use extracts for repeatable/large studies.
- Never label a Euclidean buffer as a walking catchment or isochrone.
- Every derived metric must record the input snapshot, profile/method version, CRS, route mode, time threshold, and data date.
- A score must be accompanied by its components and known limitations.
- Tests must not depend on live Overpass, Valhalla, GHSL, or WorldPop services.

## Parallel CLI-agent work

See `AGENTS.md` and the three independent prompts in `docs/agent-tasks/`. Run them in separate worktrees/branches. Agent tasks are deliberately separated by file ownership; do not let two agents edit the same files concurrently.

## First milestone acceptance

- [ ] `docker compose up --build` starts the database and app without manual library-path edits.
- [ ] `/health/live/` returns HTTP 200.
- [ ] `/health/ready/` returns HTTP 200 and includes a PostGIS version string.
- [ ] `check_geo_stack` reports PostgreSQL, PostGIS, GEOS, GDAL, and PROJ versions.
- [ ] `python manage.py test` passes.
- [ ] No external API calls are made during tests.

## License and attribution

GeoPulse source code should receive an explicit project license before public release. OpenStreetMap data is © OpenStreetMap contributors and is available under the Open Database License (ODbL); attribution and derivative-database obligations must be reviewed before publishing datasets or reports. Base map tile providers have separate terms from OSM data licensing.
