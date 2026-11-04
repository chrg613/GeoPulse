# Agent 2 — Explainable accessibility scoring core

Read `AGENTS.md`, `docs/SCORING_METHOD.md`, and `docs/ARCHITECTURE.md` first.

## Ownership boundary

You may create/modify only:

- `apps/accessibility/scoring.py`
- `apps/accessibility/profiles.py`
- `apps/accessibility/tests/**`
- `apps/accessibility/__init__.py`

Do not edit geography models/import, migrations, settings, compose, routing or frontend files.

## Task

Implement pure, deterministic, well-tested scoring functions for the v0 method. Do not build a UI or database persistence layer.

Requirements:

1. Define typed profile/category configuration structures containing category weight, time threshold (minutes), and target opportunity count.
2. Validate that thresholds and targets are positive, weights are finite/non-negative, enabled categories have complete configuration, and the sum of weights equals 1 within a documented tolerance. Do not silently normalize invalid weights.
3. Compute cumulative opportunity counts from a supplied matrix of origin IDs, destination IDs/categories, and travel times. Preserve null/unreachable pairs; do not count them.
4. Compute per-category normalized scores using `100 * min(count / target, 1)` and the profile weights.
5. Compute area-weighted and population-weighted aggregates separately. If population is missing/zero, return an explicit unavailable state for population-weighted results rather than silently falling back.
6. Implement weighted quantiles (p10/p50/p90) and percentage of population below a configured threshold with deterministic behavior and tests.
7. Include score-component explanations so downstream code can show why an area received its score.
8. No Django ORM or Valhalla HTTP calls in this module. Keep the math separable from infrastructure.

## Acceptance criteria

- Unit tests cover no facilities, all-unreachable destinations, threshold boundary equality, more facilities than target, missing categories, invalid weights, zero population, weighted quantiles, and deterministic repeatability.
- Tests prove population-weighted and area-weighted aggregation can differ.
- Test inputs are synthetic and explicitly labelled; no project result is fabricated.
- Add a short module docstring explaining that this is an indicator, not a universal liveability grade.
- Provide exact test commands/results and assumptions in your final response.
