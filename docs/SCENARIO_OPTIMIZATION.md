# Infrastructure gap simulator — research design

## Why this feature matters

A conventional accessibility dashboard reports the current state. GeoPulse can go one step further: estimate the marginal benefit of adding a hypothetical facility at one or more candidate locations. This turns the analysis into a transparent planning-support experiment.

## Problem formulation: maximum coverage

Inputs:

- a population-weighted set of grid cells `i`, each with estimated population `P[i]`;
- existing facilities for one category;
- analyst-supplied candidate locations `j` for a hypothetical new facility;
- pedestrian travel-time threshold `T`;
- a facility budget `B` (maximum number of candidates to select);
- a compatible Valhalla pedestrian time matrix from grid origins to candidates.

Let:

- `base[i] = 1` when cell `i` can already reach an existing facility within `T`, otherwise `0`;
- `reachable[i,j] = 1` when candidate `j` can be reached from cell `i` within `T`, otherwise `0`;
- `x[j] = 1` when candidate `j` is selected, otherwise `0`.

The additional population newly covered by a selected set is:

`gain = sum_i P[i] * (1 - base[i]) * I(any selected candidate j is reachable from i)`

subject to:

`sum_j x[j] <= B`

This is a maximum-coverage formulation. It avoids double-counting residents who are already covered or who can reach multiple selected candidates.

## Implementation ladder

1. **Baseline (small candidate sets):** implement and test a transparent greedy maximum-coverage heuristic. At each iteration, add the candidate that covers the largest amount of currently uncovered population; stop at `B` or when no candidate adds coverage.
2. **Exact/benchmark solver:** for larger candidate sets, evaluate an integer-programming/CP-SAT formulation. Compare its objective value and runtime with the greedy result on fixed synthetic and pilot fixtures.
3. **Equity-aware scenario:** report both total additional population covered and the change in the lower-tail access distribution (e.g. population-weighted p10). Do not collapse efficiency and equity into one unexplained objective. Allow explicit scenario modes, such as `maximize additional population` and `prioritize underserved cells`.
4. **Multi-category extension:** only after category-specific facility assumptions are explicit. A new park candidate should not count as a new healthcare facility.

## Guardrails

- Candidate locations must be user-drawn or sourced from a documented candidate dataset. OSM landuse `greenfield`/`vacant` tags do not prove that land is available, publicly accessible, legally developable or suitable.
- The result is a **network accessibility what-if**, not a parcel feasibility assessment, construction recommendation or causal forecast.
- Store scenario inputs, candidate coordinates, route graph snapshot, profile/method version, thresholds, population source, selected sites and objective values.
- Preserve both baseline and scenario outputs so the marginal effect is auditable.
- No population grid means no population-coverage gain claim. An area-weighted fallback must be explicitly labelled as area-weighted.

## Validation

- A hand-computable toy case where greedy selection is known to be optimal.
- A case where multiple candidate sites reach the same cells, proving no double-counting.
- A case where existing coverage prevents double-counting baseline residents.
- A case with unreachable candidates.
- A case where the equity-priority option improves the lower tail but covers fewer total residents; show both outcomes rather than hiding the trade-off.
- Compare the greedy objective against an exact solver for small random fixtures.
