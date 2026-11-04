# Agent 1 — Bounded OSM ingestion adapter

Read `AGENTS.md`, `docs/ARCHITECTURE.md`, and `docs/DATA_PIPELINE.md` first.

## Ownership boundary

You may create/modify only:

- `apps/geography/ingestion/**`
- `apps/geography/tests/test_ingestion*.py`
- `requirements-dev.txt` only if a new dev-only dependency is essential (explain why)

Do not edit models, migrations, settings, compose, the scoring engine, or routing files.

## Task

Implement a small, testable Overpass ingestion adapter for a **caller-supplied bounded StudyArea polygon**. It must not invent a default study polygon or make network calls automatically.

Requirements:

1. Build Overpass QL for a bounded geometry/bbox and a configured allowlist of relevant OSM tags for parks/green space, education, healthcare, transit and civic facilities.
2. Use a descriptive User-Agent, finite connect/read timeout, bounded response size, concurrency limit, and retry with exponential backoff only for retryable failures (e.g. 429/502/503/504). Respect `Retry-After` where present.
3. Never retry malformed queries or permanent 4xx responses indiscriminately.
4. Parse and validate the Overpass response, retaining `osm_type`, `osm_id`, complete original `tags`, geometry, OSM base timestamp, endpoint and query hash.
5. Map tags to existing `OSMFeature.Category` values through a documented, deterministic classifier. Unknown tags must remain available as `OTHER` rather than being discarded.
6. Make the import idempotent using `(osm_type, osm_id)`. Use bounded bulk upserts/transactions and attach an `ImportBatch`.
7. Preserve the raw response outside Git (configurable data path), calculate SHA-256, and record the path/hash in `ImportBatch`.
8. Record partial failures and clear error details; do not report success for a truncated or invalid response.
9. No live API calls in tests. Use checked-in small fixtures and mocked HTTP.

## Acceptance criteria

- Tests cover node, way, and relation parsing, classification, malformed JSON, empty result, duplicate identity, transient HTTP error, permanent HTTP error, timeout, and idempotent second import.
- Tests verify original tags and source timestamps are retained.
- All code is typed where useful, documented, and formatted with Ruff.
- Include exact test commands/results and known limitations in your final response.
