# Accessibility scoring — v0 research specification

This is a transparent starting method, not a validated universal measure of liveability. Category weights, targets and time thresholds are normative choices and must be stored in a versioned profile and shown in every report.

## Unit of analysis

A neighbourhood is divided into a regular grid in a local metric CRS. Start with 250 m square cells for the Noida pilot; test 100 m and 500 m sensitivity on the same sample area before locking the resolution. Exclude cells outside the study boundary or retain partial cells with their clipped geometry and area fraction.

The grid centroid is the initial routing origin. For large/irregular cells, test alternative representative points or population-weighted centroids; a geometric centroid can fall outside the traversable street network or outside the cell.

## Routing input

For each grid-cell origin `i` and amenity destination `j`, obtain pedestrian travel time `t_ij` from the same versioned Valhalla graph. Preserve `null` for unreachable origin-destination pairs. Do not replace null with zero or a guessed straight-line estimate.

## Category opportunity count

For facility category `k` and time threshold `T_k`, define:

`C[i,k] = count of distinct facilities j in category k where t[i,j] <= T_k`

Distinct OSM elements must be deduplicated carefully. Some real-world facilities may be represented by multiple mapped elements; category-specific deduplication by OSM identity is a baseline, not a guarantee of one record per physical campus.

## Per-category normalized score

A profile supplies a target opportunity count `Q[k] > 0` for each enabled category:

`S[i,k] = 100 * min(C[i,k] / Q[k], 1)`

This is deliberately simple and explainable. It does not imply that one facility is enough for every population size or that all facilities have equal capacity. Targets should be justified and configurable.

## Composite cell score

A profile supplies non-negative weights `w[k]` that sum to 1:

`A[i] = sum over k of (w[k] * S[i,k])`

Validate that all enabled categories have a target, threshold, and weight. Normalize weights only through an explicit profile-validation step; do not silently change user input.

## Neighbourhood aggregation

When a compatible population grid exists, use population-weighted mean accessibility:

`A_pop = sum_i(P[i] * A[i]) / sum_i(P[i])`

where `P[i]` is estimated population allocated to the clipped analysis cell. Record population dataset, release/year, resolution and allocation method.

Without a population grid, use an area-weighted mean and label it `area_weighted_score`; do not label it population-weighted.

## Coverage and inequality metrics

For each category, report:

- fraction of total estimated population in cells with at least one facility reachable within the profile threshold;
- population-weighted share meeting the category's opportunity target;
- weighted p10, p50 and p90 of cell accessibility scores, where population weights are available;
- share of population in cells below a profile-defined low-access threshold.

For the composite score, report the median and lower-tail score, not only the mean. Two neighbourhoods with the same mean may have very different within-neighbourhood distributions.

## Healthcare extension: 2SFCA

Consider a two-step floating catchment area (2SFCA) or enhanced 2SFCA indicator only when defensible facility capacity and population demand data are available. OSM facility presence alone generally does not establish bed count, clinician count or service capacity. Do not present a nearest-hospital count as capacity-aware healthcare access.

## Sensitivity and validation

Before treating the score as a project result:

1. Compare grid resolutions (100/250/500 m) on a small fixed area.
2. Compare one or more time thresholds (e.g. 5/10/15 min) and profile targets.
3. Quantify how results change if unnamed/uncategorized OSM facilities are excluded.
4. Inspect a sample of routes and unreachable pairs manually on the map.
5. Compare selected outputs with a small hand-checked sample using known roads/facilities.
6. Record method version and include a sensitivity note in the PDF report.

## Required disclosure

The score measures access to **mapped facilities along a modelled pedestrian network**. It does not measure facility quality, capacity, safety, sidewalk condition, opening hours, affordability, disability access, or service availability unless those are independently sourced and modelled. OSM completeness and population-grid uncertainty must be visible in the UI and report.
