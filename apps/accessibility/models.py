"""Population dataset and analysis grid models for the GeoPulse accessibility layer.

Design decisions
----------------
* ``PopulationDataset`` records every piece of provenance required to reproduce the
  raster-to-grid allocation: publisher, epoch, whether the epoch is a projection or
  estimate, native resolution and CRS, source URL, raw-file path, SHA-256 hash, and
  the full citation string.  It delegates import-batch tracking to the existing
  ``ImportBatch`` model from ``apps.geography``.

* ``GridCell`` stores one row per 100 m grid square.  Population is stored as a
  ``FloatField`` because GHS-POP cell values are fractional after area-weighted
  boundary clipping.  Zero-population cells (parks, water, roads) are retained with
  ``population_count=0.0`` so that routing origins can still be generated for them.
  NoData cells are **not** ingested; they are discarded at parse time and counted in
  ``PopulationDataset.metadata``.

* Geometries are stored in EPSG:4326 (WGS84) for interchange with the rest of
  GeoPulse, but every arithmetic operation (area, intersection fraction) is performed
  in EPSG:32643 (UTM Zone 43N) which is the agreed projected CRS for the Noida pilot
  (see ``docs/ARCHITECTURE.md``).

* ``GridCell.grid_key`` is a deterministic string
  ``<study_area_slug>_<dataset_id>_<col>_<row>`` generated once at ingest time.
  It survives re-imports unchanged, making idempotency checks O(1) per cell.

* ``GridCell.cell_area_m2`` stores the *full* native cell area in square metres
  computed from the source raster pixel dimensions projected to EPSG:32643.  For
  boundary cells partially clipped to the StudyArea the ``population_count`` is
  already the area-weighted share; ``cell_area_m2`` still records the full native
  size so that downstream code can recover the fraction if needed.

Uniform-within-cell assumption
-------------------------------
Population within each source raster pixel is assumed to be uniformly distributed
across its area.  When a pixel partially intersects the study boundary the allocated
population is::

    P_allocated = P_cell * (area_intersection / area_full_pixel)

This is an approximation.  In dense, mixed-use urban areas like Noida's residential
sectors the true within-pixel distribution is non-uniform.  Any report generated from
these figures must include the disclosure::

    "Population figures are modelled estimates derived from GHS-POP R2023A (JRC,
    European Commission) calibrated to UN 2025 projections.  Values for pixels
    partially intersecting the study boundary are allocated by area weighting under
    a uniform-within-cell assumption."
"""

import hashlib
import json

from django.conf import settings
from django.contrib.gis.db import models as gis_models
from django.contrib.gis.geos import Point
from django.contrib.postgres.indexes import GistIndex
from django.db import models
from django.utils import timezone

from apps.geography.models import ImportBatch, StudyArea


class PopulationDataset(models.Model):
    """Metadata record for one ingested population raster product.

    One row per distinct raster file that is imported into GeoPulse.  A single
    product (e.g. GHS-POP R2023A, 2025 epoch, 100 m) corresponds to exactly one row.
    Re-importing the same file (identical SHA-256) is a no-op at the dataset level
    and an idempotent upsert at the ``GridCell`` level.
    """

    class Product(models.TextChoices):
        GHS_POP = "ghs_pop", "Global Human Settlement Layer – Population (GHS-POP)"
        WORLDPOP_CONSTRAINED = (
            "worldpop_constrained",
            "WorldPop Constrained Individual Country",
        )

    class Publisher(models.TextChoices):
        JRC = "jrc", "European Commission Joint Research Centre (JRC)"
        WORLDPOP = "worldpop", "WorldPop (University of Southampton / CIESIN)"

    class EpochKind(models.TextChoices):
        ESTIMATE = "estimate", "Census-calibrated estimate"
        PROJECTION = "projection", "Modelled projection (not observed)"

    # --- product identity ---
    name = models.CharField(
        max_length=200,
        help_text="Human-readable label, e.g. 'GHS-POP R2023A 2025 100m Mollweide'.",
    )
    product = models.CharField(max_length=40, choices=Product.choices)
    publisher = models.CharField(max_length=20, choices=Publisher.choices)
    reference_epoch = models.PositiveSmallIntegerField(
        help_text="Reference year of the population estimate or projection (e.g. 2020, 2025).",
    )
    epoch_kind = models.CharField(
        max_length=12,
        choices=EpochKind.choices,
        help_text="Whether the epoch is a census-calibrated estimate or a modelled projection.",
    )

    # --- spatial metadata ---
    native_resolution_m = models.PositiveSmallIntegerField(
        help_text="Nominal spatial resolution of the source raster in metres (e.g. 100).",
    )
    native_crs = models.CharField(
        max_length=32,
        help_text="EPSG code of the source raster CRS, e.g. 'EPSG:54009' or 'EPSG:4326'.",
    )

    # --- provenance ---
    source_url = models.URLField(
        max_length=500,
        help_text="Official publisher download page or direct tile URL.",
    )
    citation = models.TextField(
        help_text=(
            "Full bibliographic citation required by the dataset license. "
            "Must appear in every derived report or export."
        ),
    )
    license_name = models.CharField(
        max_length=100,
        default="CC BY 4.0",
        help_text="SPDX or common name of the data license.",
    )
    raw_file_path = models.CharField(
        max_length=500,
        help_text="Absolute path to the immutable source GeoTIFF kept outside Git.",
    )
    raw_file_sha256 = models.CharField(
        max_length=64,
        unique=True,
        help_text="SHA-256 hex digest of the raw GeoTIFF byte stream.",
    )

    # --- import linkage ---
    source_batch = models.ForeignKey(
        ImportBatch,
        on_delete=models.CASCADE,
        related_name="population_datasets",
        help_text="ImportBatch that created this dataset record.",
    )
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Supplementary provenance: raster dimensions, tile name, "
            "nodata_count, cell_count, processing warnings, etc."
        ),
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-reference_epoch", "product"]

    def __str__(self) -> str:
        return f"{self.name} [{self.get_epoch_kind_display()}, {self.reference_epoch}]"


class GridCell(models.Model):
    """One analysis grid cell populated from a raster pixel (or partial pixel).

    Each row corresponds to one raster pixel that falls within or partially
    intersects the study area.  The cell geometry is the native pixel footprint
    reprojected to EPSG:4326 (clipped to the study boundary for edge pixels).
    ``population_count`` is the area-weighted resident count allocated to this cell.

    Re-importing the same raster is idempotent: cells whose ``grid_key`` already
    exists are skipped (unchanged) or updated (changed population/geometry).
    """

    study_area = gis_models.ForeignKey(
        StudyArea,
        on_delete=models.CASCADE,
        related_name="grid_cells",
        help_text="Study area this cell belongs to.",
    )
    population_source = models.ForeignKey(
        PopulationDataset,
        on_delete=models.CASCADE,
        related_name="cells",
        help_text="Population dataset from which this cell's count was derived.",
    )

    # --- deterministic identity ---
    grid_key = models.CharField(
        max_length=120,
        db_index=True,
        help_text=(
            "Deterministic string key: '<study_area_slug>_pop<dataset_id>_c<col>_r<row>'. "
            "Stable across re-imports of the same raster."
        ),
    )

    # --- geometry (EPSG:4326, native pixel footprint or clipped edge polygon) ---
    geometry = gis_models.PolygonField(
        srid=4326,
        help_text=(
            "Native raster pixel footprint reprojected to EPSG:4326. "
            "For edge pixels this is the intersection with the study boundary."
        ),
    )

    # --- population ---
    population_count = models.FloatField(
        help_text=(
            "Estimated resident population allocated to this cell. "
            "For fully contained pixels this equals the raw raster value. "
            "For boundary pixels this is raw_value * (intersection_area / pixel_area). "
            "Zero is a valid value (parks, water, roads). NoData pixels are not stored."
        ),
    )
    raw_population = models.FloatField(
        help_text=(
            "Unmodified raster pixel value before area-weighted clipping. "
            "Equals population_count for fully contained pixels."
        ),
    )
    area_fraction = models.FloatField(
        default=1.0,
        help_text=(
            "Fraction of the native pixel area that intersects the study boundary [0, 1]. "
            "1.0 for fully contained pixels; < 1.0 for boundary pixels."
        ),
    )

    # --- geometry bookkeeping ---
    cell_area_m2 = models.FloatField(
        help_text=(
            "Full native pixel area in square metres computed in EPSG:32643. "
            "Constant for all interior pixels; may differ slightly for edge pixels."
        ),
    )

    # --- column / row in source raster (for debugging and re-key) ---
    col = models.IntegerField(help_text="Zero-indexed column in source raster.")
    row = models.IntegerField(help_text="Zero-indexed row in source raster.")

    class Meta:
        ordering = ["study_area", "row", "col"]
        constraints = [
            models.UniqueConstraint(
                fields=["study_area", "population_source", "col", "row"],
                name="unique_grid_cell_position",
            )
        ]
        indexes = [
            GistIndex(fields=["geometry"], name="grid_cell_geom_gist_idx"),
        ]

    def __str__(self) -> str:
        return (
            f"{self.grid_key} "
            f"(pop={self.population_count:.2f}, frac={self.area_fraction:.3f})"
        )


class AnalysisProfile(models.Model):
    """Configuration profile containing versioned category weights and travel-time thresholds."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_profiles",
        help_text="User that created this profile. Null means a built-in system profile available to all users.",
    )
    name = models.CharField(max_length=200, help_text="Descriptive profile name, e.g. 'Balanced 15-Minute City'.")
    description = models.TextField(blank=True, help_text="Explanation of weighting rationale and target use cases.")
    category_weights = models.JSONField(
        default=dict,
        blank=True,
        help_text="Dictionary of non-negative weights by category: {'parks': 1.0, 'transit': 1.0, ...}.",
    )
    thresholds_minutes = models.JSONField(
        default=list,
        blank=True,
        help_text="Ordered list of travel-time thresholds in minutes, e.g. [5, 10, 15].",
    )
    method_version = models.CharField(
        max_length=32,
        default="v1.0",
        help_text="Algorithm/scoring methodology version string.",
    )
    is_default = models.BooleanField(
        default=False,
        help_text="Whether this profile is pre-selected as the system default.",
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_default", "name"]

    def __str__(self) -> str:
        return f"{self.name} [{self.method_version}]"

    def get_effective_thresholds(self) -> list[int]:
        """Return validated list of thresholds in minutes, defaulting to [5, 10, 15]."""
        if self.thresholds_minutes and isinstance(self.thresholds_minutes, list):
            valid = sorted({int(t) for t in self.thresholds_minutes if isinstance(t, (int, float)) and t > 0})
            if valid:
                return valid
        return [5, 10, 15]

    def get_effective_weights(self, categories: list[str]) -> dict[str, float]:
        """Return non-negative normalized weights for the requested categories."""
        raw_weights = self.category_weights or {}
        weights = {}
        for cat in categories:
            val = raw_weights.get(cat, 1.0)
            try:
                num = float(val)
                weights[cat] = num if num >= 0.0 else 0.0
            except (ValueError, TypeError):
                weights[cat] = 1.0
        total = sum(weights.values())
        if total <= 0:
            return {cat: 1.0 / len(categories) for cat in categories} if categories else {}
        return {cat: w / total for cat, w in weights.items()}


class AnalysisRun(models.Model):
    """A persisted, repeatable population-weighted accessibility analysis run."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        PARTIAL = "partial", "Partial"
        FAILED = "failed", "Failed"

    study_area = models.ForeignKey(
        StudyArea,
        on_delete=models.CASCADE,
        related_name="analysis_runs",
        help_text="StudyArea analysed.",
    )
    population_dataset = models.ForeignKey(
        PopulationDataset,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="analysis_runs",
        help_text="PopulationDataset used for resident weighting.",
    )
    profile = models.ForeignKey(
        AnalysisProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="runs",
        help_text="AnalysisProfile snapshot used for this run.",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="owned_analysis_runs",
        help_text=(
            "User that created this run. Null means a shared demo record "
            "accessible to all authenticated users in read-only mode."
        ),
    )
    config_fingerprint = models.CharField(
        max_length=64,
        db_index=True,
        help_text="Deterministic SHA-256 fingerprint of input study area, dataset, categories, and profile.",
    )
    requested_config = models.JSONField(
        default=dict,
        blank=True,
        help_text="Snapshot of requested parameters: categories, thresholds, weights, access policy, batch size.",
    )
    method_version = models.CharField(
        max_length=32,
        default="v1.0",
        help_text="Scoring methodology version string.",
    )
    source_manifest = models.JSONField(
        default=dict,
        blank=True,
        help_text="Full provenance manifest: study area, population raster, OSM import batches, routing build info.",
    )
    summary_metrics = models.JSONField(
        default=dict,
        blank=True,
        help_text="Aggregated population coverage, composite scores, equity metrics, and unrouted counts.",
    )
    error_message = models.TextField(blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self) -> str:
        return f"AnalysisRun #{self.pk} [{self.study_area.slug}, {self.status}]"


class CellAccessibilityResult(models.Model):
    """Per-grid-cell accessibility result and composite score for a specific AnalysisRun."""

    run = models.ForeignKey(
        AnalysisRun,
        on_delete=models.CASCADE,
        related_name="cell_results",
    )
    grid_cell = models.ForeignKey(
        GridCell,
        on_delete=models.CASCADE,
        related_name="accessibility_results",
    )
    category_results = models.JSONField(
        default=dict,
        blank=True,
        help_text="Per-category reachability: min_duration_seconds, min_duration_minutes, status, nearest feature info.",
    )
    scores = models.JSONField(
        default=dict,
        blank=True,
        help_text="Composite accessibility scores per threshold: {'score_5': ..., 'score_10': ..., 'score_15': ...}.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["run", "grid_cell"],
                name="unique_run_grid_cell",
            )
        ]
        indexes = [
            models.Index(fields=["run", "grid_cell"], name="run_grid_cell_idx"),
        ]

    def __str__(self) -> str:
        return f"CellResult [Run {self.run_id}, Cell {self.grid_cell_id}]"


# ---------------------------------------------------------------------------
# Phase 2D: Facility Placement Scenario models
# ---------------------------------------------------------------------------


class FacilityPlacementScenario(models.Model):
    """Persisted record for one facility placement scenario run.

    A scenario is associated with a completed ``AnalysisRun`` baseline,
    a target category and walking threshold, and a list of user-submitted
    candidate hypothetical access locations.  The greedy selection result
    and summary metrics are stored in JSON fields to avoid schema churn.

    Methodology disclosure
    ----------------------
    Selected sites are hypothetical pedestrian access points determined by
    a greedy maximum-coverage heuristic.  They do not imply land
    availability, ownership, zoning, planning permission, environmental
    suitability, construction feasibility or cost.
    """

    CATEGORY_CHOICES = [
        ("parks", "Parks & Recreation"),
        ("healthcare", "Healthcare"),
        ("education", "Education"),
        ("civic", "Civic Services"),
    ]

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    baseline_run = models.ForeignKey(
        AnalysisRun,
        on_delete=models.CASCADE,
        related_name="placement_scenarios",
        help_text="Completed AnalysisRun used as the accessibility baseline.",
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="owned_scenarios",
        help_text="User that created this scenario. Null means a shared demo scenario.",
    )
    category = models.CharField(
        max_length=20,
        choices=CATEGORY_CHOICES,
        help_text="Facility category targeted by this scenario (transit excluded).",
    )
    threshold_minutes = models.PositiveSmallIntegerField(
        help_text="Walking-time threshold in minutes (5, 10, or 15).",
    )
    k_facilities = models.PositiveSmallIntegerField(
        help_text="Maximum number of new facilities to select (1–5).",
    )
    algorithm_version = models.CharField(
        max_length=32,
        default="greedy_maximum_coverage_v1",
        help_text="Identifier for the optimisation algorithm used.",
    )
    # SHA-256 of category + threshold + k + sorted candidate coordinates
    input_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        db_index=True,
        help_text="Deterministic hash of scenario inputs for deduplication.",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    # Summary from PlacementResult (all scalar fields)
    summary = models.JSONField(
        default=dict,
        blank=True,
        help_text="Scenario summary metrics (population, coverage, selections).",
    )
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["baseline_run", "status"], name="fps_run_status_idx"),
        ]

    def __str__(self) -> str:
        return (
            f"PlacementScenario #{self.pk} "
            f"[{self.category}, {self.threshold_minutes}min, K={self.k_facilities}, "
            f"{self.status}]"
        )

    @staticmethod
    def compute_fingerprint(
        category: str, threshold: int, k: int, candidate_coords: list[tuple[float, float]]
    ) -> str:
        """Return a deterministic SHA-256 hex fingerprint for de-duplication."""
        payload = json.dumps(
            {
                "category": category,
                "threshold": threshold,
                "k": k,
                "candidates": sorted(candidate_coords),
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode()).hexdigest()


class FacilityPlacementCandidate(models.Model):
    """One user-submitted hypothetical candidate access location.

    Stores both the originally submitted WGS-84 point and, when available
    from the Valhalla snapping process, the network-snapped point and
    snap distance.  The ``status`` field records whether routing succeeded
    or the site was rejected with a reason.
    """

    class SiteStatus(models.TextChoices):
        VALID = "valid", "Valid"
        INVALID = "invalid", "Invalid (pre-routing)"
        UNROUTABLE = "unroutable", "Unroutable"

    scenario = models.ForeignKey(
        FacilityPlacementScenario,
        on_delete=models.CASCADE,
        related_name="candidates",
    )
    candidate_index = models.PositiveSmallIntegerField(
        help_text="Stable 0-based position in the user-submitted candidate list.",
    )
    submitted_point = gis_models.PointField(
        srid=4326,
        help_text="Exact WGS-84 point submitted by the user.",
    )
    snapped_point = gis_models.PointField(
        srid=4326,
        null=True,
        blank=True,
        help_text="Network-snapped pedestrian access point from Valhalla (if available).",
    )
    snap_distance_m = models.FloatField(
        null=True,
        blank=True,
        help_text="Distance in metres between submitted and snapped point.",
    )
    status = models.CharField(
        max_length=20,
        choices=SiteStatus.choices,
        default=SiteStatus.VALID,
        db_index=True,
    )
    rejection_reason = models.TextField(
        blank=True,
        help_text="Why this candidate was excluded from optimisation (empty if valid).",
    )
    routing_diagnostics = models.JSONField(
        default=dict,
        blank=True,
        help_text="Raw routing metadata for this candidate.",
    )

    class Meta:
        ordering = ["scenario", "candidate_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["scenario", "candidate_index"],
                name="unique_candidate_index_per_scenario",
            )
        ]
        indexes = [
            gis_models.Index(fields=["submitted_point"], name="fps_submitted_point_gist"),
        ]

    def __str__(self) -> str:
        return f"Candidate #{self.candidate_index} [Scenario {self.scenario_id}, {self.status}]"


class FacilityPlacementSelection(models.Model):
    """One site selected by the greedy algorithm within a scenario.

    Records the selection order, marginal and cumulative population gains,
    and a reference back to the candidate record.
    """

    scenario = models.ForeignKey(
        FacilityPlacementScenario,
        on_delete=models.CASCADE,
        related_name="selections",
    )
    candidate = models.ForeignKey(
        FacilityPlacementCandidate,
        on_delete=models.CASCADE,
        related_name="selections",
    )
    selection_order = models.PositiveSmallIntegerField(
        help_text="1-based position in the greedy selection sequence.",
    )
    marginal_population = models.FloatField(
        help_text="Unique additional population newly covered by selecting this site.",
    )
    cumulative_population = models.FloatField(
        help_text="Total newly covered population up to and including this selection.",
    )
    # Cell-level outcomes stored as JSON (list of cell_id integers)
    newly_covered_cell_ids = models.JSONField(
        default=list,
        blank=True,
        help_text="IDs of grid cells newly covered by this selection.",
    )
    # Cell-level scenario outcomes for the full study area (stored on 1st selection only)
    cell_outcomes = models.JSONField(
        default=list,
        blank=True,
        help_text="Full per-cell before/after outcomes (populated on 1st selection).",
    )

    class Meta:
        ordering = ["scenario", "selection_order"]
        constraints = [
            models.UniqueConstraint(
                fields=["scenario", "selection_order"],
                name="unique_selection_order_per_scenario",
            )
        ]

    def __str__(self) -> str:
        return (
            f"Selection #{self.selection_order} [Scenario {self.scenario_id}, "
            f"marginal={self.marginal_population:.2f}]"
        )
