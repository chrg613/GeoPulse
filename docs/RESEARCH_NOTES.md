# Research notes and source links

This file records the external technical references used when setting the starter architecture. Re-check versions and service policies before a public deployment.

## Framework and spatial stack

- Django 6.1 release notes: https://docs.djangoproject.com/en/6.1/releases/6.1/
- Django installation FAQ / Python compatibility: https://docs.djangoproject.com/en/6.1/faq/install/
- GeoDjango installation: https://docs.djangoproject.com/en/6.1/ref/contrib/gis/install/
- GeoDjango geospatial libraries: https://docs.djangoproject.com/en/6.1/ref/contrib/gis/install/geolibs/
- PostGIS Docker image tags: https://hub.docker.com/r/postgis/postgis/

Baseline chosen: Django 6.1.3 + Python 3.14 + PostgreSQL 17 + PostGIS 3.6. Django 6.1.3 is a security/bugfix release dated 2026-11-03. GeoDjango 6.1 documentation lists PostgreSQL 15+ and PostGIS 3.6 among supported combinations. The official PostGIS image currently recommends `postgis/postgis:18-3.6` for new users but documents a changed data-volume path for PostgreSQL 18; this starter uses PostgreSQL 17 + PostGIS 3.6 for a simpler volume path. The upstream image currently publishes amd64 only, so Compose pins `linux/amd64` (including Docker Desktop emulation on Apple Silicon). Multi-architecture community builds exist, but some are explicitly experimental; do not switch to one without reviewing its provenance and release process.

## Routing

- Valhalla documentation: https://valhalla.github.io/valhalla/
- Isochrone API: https://valhalla.github.io/valhalla/api/isochrone/api-reference/
- Matrix API: https://valhalla.github.io/valhalla/api/matrix/api-reference/

Valhalla documents pedestrian costing for its isochrone and matrix services. The isochrone endpoint can return GeoJSON contours. The matrix endpoint returns time/distance relationships for separate source and target sets. Its matrix service does not support multimodal costing; transit integration needs a later design.

## OpenStreetMap data

- Overpass API overview and public-instance information: https://wiki.openstreetmap.org/wiki/Overpass_API
- OSM copyright and license: https://www.openstreetmap.org/copyright
- Geofabrik downloads: https://download.geofabrik.de/

Public Overpass servers are shared infrastructure and can be overloaded. Use small bounded queries for the pilot, cache raw responses, and move repeatable/larger imports to extracts.

## Population data candidates

- GHSL data portal: https://ghsl.jrc.ec.europa.eu/
- WorldPop data portal: https://www.worldpop.org/

These are candidate sources, not an approved dataset selection. Before using either, verify the exact India product, year, resolution, population-count/density semantics, license and nodata handling.
