# GeoPulse project charter

## Mission

Build an explainable, reproducible urban accessibility analysis system that measures how reachable essential facilities are from residential parts of a neighbourhood using a pedestrian street network and, where defensible data exists, population weighting.

## Target users

- Urban-planning students and researchers
- Civic researchers and local advocacy groups
- Home-buyers or residents comparing everyday access
- Developers/analysts who need a repeatable spatial audit

## Pilot geography

Noida, Uttar Pradesh, India. The initial pilot must be a **bounded, named study area** (for example, a few adjacent sectors or a defined neighbourhood polygon), not the whole city. The exact pilot polygon and comparator areas are a project decision to record before real data ingestion.

## Core research question

For a defined neighbourhood, what proportion of its population and spatial grid has practical pedestrian access to selected categories of essential facilities within user-defined travel-time thresholds, and how evenly is that access distributed?

## Primary deliverable

A web application that can run a repeatable study and produce:

- map layers for selected facilities, grid cells, and pedestrian reachability;
- per-category 5/10/15-minute cumulative-opportunity metrics;
- a transparent composite score with per-cell and neighbourhood breakdowns;
- population coverage and spatial inequality indicators when a suitable population layer is loaded;
- side-by-side comparisons using the same profile and compatible data snapshots;
- downloadable PDF and machine-readable exports containing methodology and provenance.

## What makes it technically substantial

1. GIS data ingestion, normalization, geometry validation, provenance and idempotent upserts.
2. Spatial database design and indexed spatial queries in PostGIS.
3. Pedestrian network routing, time-distance matrices and network isochrones.
4. Grid-based analysis, cumulative-opportunity scoring and population-weighted aggregation.
5. Distribution/equity metrics, uncertainty disclosure and reproducible reporting.
6. A what-if infrastructure gap simulator: let an analyst propose candidate facility sites and quantify marginal population coverage gained (with clear assumptions and no claim of real-world site suitability).
7. Automated tests using fixed data fixtures and local services.

## Out of scope for the first release

- Real-time traffic prediction or live transit arrival estimates.
- Claims about facility quality, capacity, safety, or opening status unless a reliable dataset is integrated.
- City-wide national coverage in the first iteration.
- Automatic urban-planning recommendations presented as causal proof.
- Automated site suitability/legal feasibility claims; scenario simulation is not a planning approval.
- A black-box machine-learning score. The core score must remain explainable and testable.

## Product integrity rules

- A mapped facility is not proof that it is open, staffed, accessible to everyone, or of adequate capacity.
- OSM completeness varies by location and category. Missing features must not silently become zero availability without a data-quality caveat.
- Population grids are estimates with a reference year, resolution and methodology; report these explicitly.
- A pedestrian route engine models a network and costing profile; it does not guarantee real-world sidewalk quality or safety.
- Score targets and category weights are policy choices, not universal scientific constants. Expose them and version them.
