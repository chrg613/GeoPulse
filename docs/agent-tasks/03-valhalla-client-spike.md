# Agent 3 — Valhalla pedestrian routing adapter spike

Read `AGENTS.md`, `docs/ARCHITECTURE.md`, and `docs/DATA_PIPELINE.md` first. Verify API details against official Valhalla docs before coding.

## Ownership boundary

You may create/modify only:

- `apps/accessibility/routing/**`
- `apps/accessibility/tests/test_routing*.py`
- `docs/VALHALLA_SPIKE.md`
- `requirements.txt` only if an HTTP dependency is essential (justify it)

Do not edit geography models/import, migrations, settings, compose, scoring or frontend files.

## Task

Build a small HTTP adapter for a locally hosted Valhalla instance and document how a **small local OSM PBF extract** can be used to build a reproducible pedestrian graph. Do not download a regional extract or build graph tiles automatically.

Requirements:

1. Expose a clear interface for a pedestrian time-distance matrix: ordered origins, ordered targets, request ID, timeout, and explicit request chunk limits.
2. Parse row-ordered matrix results carefully; represent unreachable pairs as `None`, never 0.
3. Include request validation, coordinate range checks, timeouts, retry rules for transient server/network errors, response-size limits, and actionable errors.
4. Keep the Valhalla base URL and limits configurable via environment/config; do not hardcode a public routing endpoint.
5. Add a mocked status/matrix test suite. No live Valhalla server is required for unit tests.
6. Document the API shape, pedestrian costing assumptions, tile build metadata that must be recorded, and the fact that the documented matrix service does not support multimodal costing.
7. Do not call straight-line distance a route time.

## Acceptance criteria

- Unit tests cover correct row-order parsing, mismatched matrix dimensions, null routes, HTTP errors, timeout, invalid coordinates and batching.
- `docs/VALHALLA_SPIKE.md` includes an exact local smoke-test request using a developer-supplied Valhalla instance.
- Provide exact test commands/results and known limitations in your final response.
