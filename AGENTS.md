# Instructions for coding agents

You are contributing to GeoPulse, a student-led but portfolio-grade spatial analytics system. Optimize for correctness, traceability, and explainability over code volume.

## Non-negotiable rules

1. Read `README.md`, `docs/PROJECT_CHARTER.md`, `docs/ARCHITECTURE.md`, and the task brief you were assigned.
2. Work only inside the file ownership boundary stated in your task. Do not edit another agent's files.
3. Do not claim a feature is complete unless its tests run and the acceptance criteria pass.
4. Do not use live external APIs in unit tests. Use fixtures and mocked HTTP responses.
5. Do not invent OSM tags, population values, amenity capacity, or neighbourhood boundaries.
6. Keep source geometry and source tags/provenance. Never discard raw tags during normalization.
7. Use explicit SRIDs. Source OSM geometry is WGS84 (EPSG:4326); distance/grid calculations must use an appropriate projected CRS (initial Noida pilot: evaluate UTM zone 43N / EPSG:32643, and document the choice).
8. Do not call a buffer, radius, or straight-line distance a walking-time catchment. Only a routing result may be described as network travel time or an isochrone.
9. Preserve unreachable routes as `null`/unreachable. Never coerce missing routes to zero minutes.
10. Use transactions for bulk upserts; make import operations idempotent; record source timestamps, query/extract hashes, retrieval times, and attribution.
11. Avoid N+1 queries and unbounded API payloads. Batch large requests and document batch limits.
12. Keep secrets in environment variables. Never add a real API key or password to the repository.
13. Prefer small, typed, well-tested modules over a large generated implementation.
14. Do not add dependencies without explaining why and pin/range them in the appropriate dependency file.
15. Do not broaden scope into frontend, authentication, or reporting unless the task explicitly asks for it.

## Required output from every agent

- Summary of what changed.
- List of files created/modified.
- Design decisions and assumptions.
- Commands run and exact test results.
- Known limitations and follow-up tasks.
- No fabricated test output.

## Integration protocol

- Each agent works on its own Git branch/worktree.
- Rebase/merge only after a reviewer checks the diff and tests.
- The coordinating developer owns shared interfaces and integration.
- If the task brief conflicts with the architecture docs, stop and report the conflict rather than silently changing the design.
