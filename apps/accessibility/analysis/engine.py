"""Population-weighted pedestrian accessibility analysis engine for GeoPulse.

Connects the GridCell population layer, OSM facility database, and Valhalla
pedestrian routing matrix to compute reproducible accessibility indicators.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from typing import Any, Callable

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.accessibility.analysis.metrics import (
    calculate_category_metrics,
    calculate_cell_composite_score,
    calculate_population_weighted_gini,
    calculate_weighted_quantiles,
)
from apps.accessibility.models import (
    AnalysisProfile,
    AnalysisRun,
    CellAccessibilityResult,
    GridCell,
    PopulationDataset,
)
from apps.geography.accessibility import (
    ACCESS_POLICY_ALL,
    VALID_ACCESS_POLICIES,
    _apply_access_policy,
    _geom_routing_point,
    _routing_candidate,
    extract_station_access_candidates,
)
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea
from apps.geography.routing import ValhallaError, pedestrian_matrix

logger = logging.getLogger(__name__)

DEFAULT_CATEGORIES = ["parks", "education", "healthcare", "transit", "civic"]
DEFAULT_THRESHOLDS = [5, 10, 15]
DEFAULT_BATCH_SIZE = 50


class DestinationTarget:
    """A prepared destination for Valhalla matrix routing."""

    def __init__(
        self,
        target_id: int,
        name: str,
        category: str,
        coordinate: tuple[float, float],
        osm_type: str = "node",
        osm_id: int = 0,
    ):
        self.target_id = target_id
        self.name = name
        self.category = category
        self.coordinate = coordinate
        self.osm_type = osm_type
        self.osm_id = osm_id


class AccessibilityAnalysisEngine:
    """Service orchestrating population-weighted accessibility runs."""

    def __init__(
        self,
        study_area: StudyArea,
        population_dataset: PopulationDataset | None = None,
        profile: AnalysisProfile | None = None,
        categories: list[str] | None = None,
        thresholds_minutes: list[int] | None = None,
        category_weights: dict[str, float] | None = None,
        access_policy: str = ACCESS_POLICY_ALL,
        batch_size: int = DEFAULT_BATCH_SIZE,
        method_version: str = "v1.0",
        valhalla_client: Callable[..., Any] | None = None,
        owner: Any = None,
    ):
        self.study_area = study_area
        self.owner = owner

        if population_dataset is None:
            population_dataset = (
                PopulationDataset.objects.filter(cells__study_area=study_area)
                .order_by("-reference_epoch", "-created_at")
                .first()
            )
        self.population_dataset = population_dataset

        self.categories = categories or list(DEFAULT_CATEGORIES)
        self.thresholds_minutes = sorted(thresholds_minutes or list(DEFAULT_THRESHOLDS))
        self.batch_size = max(1, min(batch_size, 50))
        self.method_version = method_version
        self.valhalla_client = valhalla_client or pedestrian_matrix

        if access_policy not in VALID_ACCESS_POLICIES:
            raise ValueError(f"Invalid access_policy '{access_policy}'. Valid: {VALID_ACCESS_POLICIES}")
        self.access_policy = access_policy

        # Resolve or create profile
        if profile is None:
            profile = AnalysisProfile.objects.filter(is_default=True).first()
            if profile is None:
                profile = AnalysisProfile.objects.first()

        self.profile = profile

        # Resolve category weights
        if category_weights is not None:
            raw_weights = category_weights
        elif profile is not None and profile.category_weights:
            raw_weights = profile.category_weights
        else:
            raw_weights = {c: 1.0 for c in self.categories}

        # Validate weights: non-negative and sum > 0
        cleaned_weights: dict[str, float] = {}
        for c in self.categories:
            val = raw_weights.get(c, 1.0)
            try:
                num = float(val)
                if num < 0.0 or not math.isfinite(num):
                    raise ValueError(f"Category weight for '{c}' must be finite and non-negative, got {val}")
                cleaned_weights[c] = num
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Invalid weight for category '{c}': {val}") from exc

        if sum(cleaned_weights.values()) <= 0.0:
            raise ValueError("Category weights must sum to a strictly positive value.")

        self.category_weights = cleaned_weights

    def compute_config_fingerprint(self) -> str:
        """Deterministic fingerprint of all analysis inputs."""
        payload = {
            "study_area_id": self.study_area.pk,
            "population_dataset_id": self.population_dataset.pk if self.population_dataset else None,
            "categories": sorted(self.categories),
            "thresholds_minutes": self.thresholds_minutes,
            "category_weights": {k: self.category_weights[k] for k in sorted(self.category_weights)},
            "access_policy": self.access_policy,
            "method_version": self.method_version,
        }
        serialized = json.dumps(payload, sort_keys=True)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def prepare_destinations(self) -> dict[str, list[DestinationTarget]]:
        """
        Extract eligible facility destinations grouped by category.

        For transit:
        - Aggregates stop_area relations into logical stations using entrance candidates.
        - Preserves standalone bus stops.
        - Excludes platform/stop-position member features from independent double-counting.
        """
        targets_by_cat: dict[str, list[DestinationTarget]] = {c: [] for c in self.categories}

        # 1. Non-transit categories
        non_transit_cats = [c for c in self.categories if c != OSMFeature.Category.TRANSIT]
        if non_transit_cats:
            features = list(
                OSMFeature.objects.filter(category__in=non_transit_cats)
                .select_related("source_batch")
            )
            features = _apply_access_policy(features, self.access_policy)
            for f in features:
                coord = _routing_candidate(f)
                if coord is not None:
                    targets_by_cat[f.category].append(
                        DestinationTarget(
                            target_id=f.pk,
                            name=f.name or f"{f.osm_type}/{f.osm_id}",
                            category=f.category,
                            coordinate=coord,
                            osm_type=f.osm_type,
                            osm_id=f.osm_id,
                        )
                    )

        # 2. Transit category (Logical Aggregation)
        if OSMFeature.Category.TRANSIT in self.categories:
            transit_features = list(
                OSMFeature.objects.filter(category=OSMFeature.Category.TRANSIT)
                .select_related("source_batch")
            )
            transit_features = _apply_access_policy(transit_features, self.access_policy)

            # Identify stop_area relations
            stop_area_relations = [
                f for f in transit_features
                if f.osm_type == OSMFeature.OSMType.RELATION
                and (
                    f.tags.get("public_transport") in ("stop_area", "stop_area_group")
                    or f.tags.get("type") in ("public_transport", "stop_area")
                )
            ]

            members_qs = (
                OSMRelationMember.objects.filter(relation__in=stop_area_relations)
                .select_related("member_feature")
                .order_by("relation_id", "sequence")
            )
            members_by_rel: dict[int, list[OSMRelationMember]] = {}
            for m in members_qs:
                members_by_rel.setdefault(m.relation_id, []).append(m)

            # Build member exclusions
            aggregated_member_feature_ids: set[int] = set()
            aggregated_member_elements: set[tuple[str, int]] = set()
            for m in members_qs:
                if m.member_feature_id:
                    aggregated_member_feature_ids.add(m.member_feature_id)
                aggregated_member_elements.add((m.member_type, m.member_ref))

            relation_pks = {r.pk for r in stop_area_relations}

            # Add station entrance access points
            for rel in stop_area_relations:
                rel_members = members_by_rel.get(rel.pk, [])
                candidates, _ = extract_station_access_candidates(rel_members)
                station_name = rel.name or rel.tags.get("name") or f"Station relation/{rel.osm_id}"
                for cand in candidates:
                    targets_by_cat["transit"].append(
                        DestinationTarget(
                            target_id=rel.pk,
                            name=f"{station_name} ({cand.name or cand.candidate_type})",
                            category="transit",
                            coordinate=cand.coordinate,
                            osm_type=cand.osm_type,
                            osm_id=cand.osm_id,
                        )
                    )

            # Add standalone transit features (e.g. independent bus stops)
            standalone_transit = [
                f for f in transit_features
                if f.pk not in relation_pks
                and f.pk not in aggregated_member_feature_ids
                and (f.osm_type, f.osm_id) not in aggregated_member_elements
            ]
            for f in standalone_transit:
                coord = _routing_candidate(f)
                if coord is not None:
                    targets_by_cat["transit"].append(
                        DestinationTarget(
                            target_id=f.pk,
                            name=f.name or f"{f.osm_type}/{f.osm_id}",
                            category="transit",
                            coordinate=coord,
                            osm_type=f.osm_type,
                            osm_id=f.osm_id,
                        )
                    )

        return targets_by_cat

    def run(self, dry_run: bool = False) -> AnalysisRun:
        """Execute the analysis, calculate metrics, and persist results."""
        start_time = time.time()
        started_at = timezone.now()
        fingerprint = self.compute_config_fingerprint()

        # Check existing grid cells
        cells_qs = GridCell.objects.filter(study_area=self.study_area)
        if self.population_dataset:
            cells_qs = cells_qs.filter(population_source=self.population_dataset)
        cells = list(cells_qs.order_by("row", "col"))

        if not cells:
            raise ValueError(
                f"No GridCells found for StudyArea '{self.study_area.slug}' "
                f"and PopulationDataset '{self.population_dataset}'."
            )

        # Build cell origin points guaranteed on polygon surface
        cell_origins: list[tuple[GridCell, tuple[float, float]]] = []
        for c in cells:
            pt = c.geometry.point_on_surface
            cell_origins.append((c, (pt.x, pt.y)))

        # Eligible population: sum of cells with population > 0
        eligible_cells = [c for c, _ in cell_origins if c.population_count > 0.0]
        eligible_population = sum(c.population_count for c in eligible_cells)

        # Prepare destinations
        destinations_by_cat = self.prepare_destinations()
        calculable_categories = {c for c in self.categories if destinations_by_cat.get(c)}

        max_threshold_seconds = max(self.thresholds_minutes) * 60.0

        # Data structures to collect results
        # cell_id -> {cat: {"duration_seconds": ..., "status": ..., "destination": ...}}
        cell_results_map: dict[int, dict[str, Any]] = {c.pk: {} for c, _ in cell_origins}

        # Route category by category using bounded batches
        for cat in self.categories:
            cat_destinations = destinations_by_cat.get(cat, [])

            if not cat_destinations:
                for c, _ in cell_origins:
                    cell_results_map[c.pk][cat] = {
                        "min_duration_seconds": None,
                        "min_duration_minutes": None,
                        "status": "no_destinations",
                        "destination_id": None,
                        "destination_name": None,
                    }
                continue

            # Batch destinations
            dest_batches = [
                cat_destinations[i : i + self.batch_size]
                for i in range(0, len(cat_destinations), self.batch_size)
            ]

            # Batch origins
            for o_idx in range(0, len(cell_origins), self.batch_size):
                origin_chunk = cell_origins[o_idx : o_idx + self.batch_size]
                origin_coords = [coord for _, coord in origin_chunk]

                # Map origin_idx -> (best_dur, best_dest)
                chunk_best_dur: list[float | None] = [None] * len(origin_chunk)
                chunk_best_dest: list[DestinationTarget | None] = [None] * len(origin_chunk)

                for dest_chunk in dest_batches:
                    dest_coords = [d.coordinate for d in dest_chunk]
                    try:
                        matrix_res = self.valhalla_client(
                            origins=origin_coords,
                            destinations=dest_coords,
                        )
                        durations = matrix_res.durations_seconds
                        for i_orig in range(len(origin_chunk)):
                            if i_orig < len(durations):
                                row = durations[i_orig]
                                for j_dest in range(len(dest_chunk)):
                                    if j_dest < len(row):
                                        dur = row[j_dest]
                                        if dur is not None and math.isfinite(dur):
                                            curr = chunk_best_dur[i_orig]
                                            if curr is None or dur < curr:
                                                chunk_best_dur[i_orig] = dur
                                                chunk_best_dest[i_orig] = dest_chunk[j_dest]
                    except ValhallaError as exc:
                        logger.warning("Valhalla matrix failure in category %s: %s", cat, exc)

                # Store chunk results into cell_results_map
                for i_orig, (cell, _) in enumerate(origin_chunk):
                    dur = chunk_best_dur[i_orig]
                    dest = chunk_best_dest[i_orig]

                    if dur is not None:
                        if dur <= max_threshold_seconds:
                            status = "reachable"
                        else:
                            status = "beyond_threshold"
                    else:
                        status = "unroutable"

                    cell_results_map[cell.pk][cat] = {
                        "min_duration_seconds": round(dur, 1) if dur is not None else None,
                        "min_duration_minutes": round(dur / 60.0, 2) if dur is not None else None,
                        "status": status,
                        "destination_id": dest.target_id if dest else None,
                        "destination_name": dest.name if dest else None,
                    }

        # Calculate composite scores per cell
        cell_scores_map: dict[int, dict[str, float | None]] = {}
        for cell, _ in cell_origins:
            c_times = {
                cat: cell_results_map[cell.pk][cat].get("min_duration_seconds")
                for cat in self.categories
            }
            scores = {}
            for t in self.thresholds_minutes:
                score = calculate_cell_composite_score(
                    category_times=c_times,
                    weights=self.category_weights,
                    threshold_minutes=t,
                    calculable_categories=calculable_categories,
                )
                scores[f"score_{t}"] = score
            cell_scores_map[cell.pk] = scores

        # Calculate category-level population coverage and marginal bands
        category_metrics_summary: dict[str, Any] = {}
        for cat in self.categories:
            cell_data = [
                {
                    "population": cell.population_count,
                    "time_seconds": cell_results_map[cell.pk][cat].get("min_duration_seconds"),
                    "status": cell_results_map[cell.pk][cat].get("status"),
                }
                for cell, _ in cell_origins
            ]
            cat_summary = calculate_category_metrics(
                cell_data=cell_data,
                category=cat,
                thresholds_minutes=self.thresholds_minutes,
                eligible_population=eligible_population,
            )
            cat_summary["destinations_count"] = len(destinations_by_cat.get(cat, []))
            cat_summary["is_calculable"] = cat in calculable_categories
            category_metrics_summary[cat] = cat_summary

        # Calculate study-area wide composite scores & equity metrics
        study_area_mean_scores: dict[str, float | None] = {}
        for t in self.thresholds_minutes:
            key = f"score_{t}"
            scored_cells = [
                (cell_scores_map[cell.pk][key], cell.population_count)
                for cell, _ in cell_origins
                if cell.population_count > 0 and cell_scores_map[cell.pk][key] is not None
            ]
            w_sum = sum(w for _, w in scored_cells)
            mean_score = (
                round(sum(s * w for s, w in scored_cells) / w_sum, 2)
                if w_sum > 0
                else None
            )
            study_area_mean_scores[f"mean_{key}"] = mean_score

        # Gini & quantiles on 15-minute score (or largest threshold)
        max_t = self.thresholds_minutes[-1] if self.thresholds_minutes else 15
        key_max = f"score_{max_t}"
        scored_pairs = [
            (float(cell_scores_map[cell.pk][key_max]), cell.population_count)
            for cell, _ in cell_origins
            if cell.population_count > 0 and cell_scores_map[cell.pk][key_max] is not None
        ]
        gini = calculate_population_weighted_gini(scored_pairs)
        quantiles = calculate_weighted_quantiles(scored_pairs, [0.10, 0.50, 0.90])

        duration_seconds = round(time.time() - start_time, 2)
        completed_at = timezone.now()

        # Provenance source manifest
        batch_ids = list(
            OSMFeature.objects.filter(category__in=self.categories, source_batch__isnull=False)
            .values_list("source_batch_id", flat=True)
            .distinct()
        )
        source_manifest = {
            "study_area": {
                "id": self.study_area.pk,
                "name": self.study_area.name,
                "slug": self.study_area.slug,
                "boundary_caveat": (
                    "StudyArea is a rectangular query envelope / pilot window, "
                    "not an official administrative boundary."
                ),
            },
            "population_dataset": {
                "id": self.population_dataset.pk if self.population_dataset else None,
                "name": self.population_dataset.name if self.population_dataset else None,
                "product": self.population_dataset.product if self.population_dataset else None,
                "publisher": self.population_dataset.publisher if self.population_dataset else None,
                "reference_epoch": self.population_dataset.reference_epoch if self.population_dataset else None,
                "epoch_kind": self.population_dataset.epoch_kind if self.population_dataset else None,
                "citation": self.population_dataset.citation if self.population_dataset else None,
                "license_name": self.population_dataset.license_name if self.population_dataset else None,
                "raw_file_sha256": self.population_dataset.raw_file_sha256 if self.population_dataset else None,
                "disclosure": (
                    "Population figures are modelled estimates derived from GHS-POP R2023A "
                    "calibrated to UN 2025 projections. Values for pixels partially intersecting "
                    "the study boundary are allocated by area weighting under a uniform-within-cell assumption."
                ),
            } if self.population_dataset else None,
            "osm_source": {
                "batch_ids": batch_ids,
                "attribution": "The data included in this document is from www.openstreetmap.org. Made available under ODbL.",
            },
            "routing": {
                "engine": "valhalla",
                "costing": "pedestrian",
                "base_url": getattr(settings, "VALHALLA_BASE_URL", "http://localhost:8002"),
                "batch_size": self.batch_size,
                "limitations": (
                    "Pedestrian network travel time from Valhalla pedestrian costing; "
                    "does not guarantee sidewalk quality or real-world safety."
                ),
            },
            "profile": {
                "id": self.profile.pk if self.profile else None,
                "name": self.profile.name if self.profile else "Custom Configuration",
                "weights": self.category_weights,
                "thresholds_minutes": self.thresholds_minutes,
                "method_version": self.method_version,
            },
        }

        summary_metrics = {
            "eligible_population": round(eligible_population, 1),
            "total_cells_count": len(cells),
            "populated_cells_count": len(eligible_cells),
            "zero_population_cells_count": len(cells) - len(eligible_cells),
            "categories": category_metrics_summary,
            "composite_scores": {
                **study_area_mean_scores,
                f"quantiles_{max_t}": quantiles,
                f"gini_coefficient_{max_t}": gini,
            },
            "calculable_categories": sorted(calculable_categories),
            "unmapped_categories": sorted(set(self.categories) - calculable_categories),
        }

        run = AnalysisRun(
            study_area=self.study_area,
            population_dataset=self.population_dataset,
            profile=self.profile,
            owner=self.owner,
            status=AnalysisRun.Status.SUCCEEDED,
            config_fingerprint=fingerprint,
            requested_config={
                "categories": self.categories,
                "thresholds_minutes": self.thresholds_minutes,
                "category_weights": self.category_weights,
                "access_policy": self.access_policy,
                "batch_size": self.batch_size,
            },
            method_version=self.method_version,
            source_manifest=source_manifest,
            summary_metrics=summary_metrics,
            started_at=started_at,
            completed_at=completed_at,
            duration_seconds=duration_seconds,
        )

        if dry_run:
            return run

        # Persist run and cell results atomically
        with transaction.atomic():
            run.save()

            cell_result_objects = [
                CellAccessibilityResult(
                    run=run,
                    grid_cell=cell,
                    category_results=cell_results_map[cell.pk],
                    scores=cell_scores_map[cell.pk],
                )
                for cell, _ in cell_origins
            ]
            CellAccessibilityResult.objects.bulk_create(cell_result_objects, batch_size=500)

        return run
