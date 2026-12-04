from django.conf import settings
from django.contrib.gis.db import models
from django.contrib.postgres.indexes import GistIndex
from django.utils import timezone


class ImportBatch(models.Model):
    class SourceKind(models.TextChoices):
        OVERPASS = "overpass", "Overpass API"
        PBF = "pbf", "OSM PBF extract"

    class Status(models.TextChoices):
        STARTED = "started", "Started"
        SUCCEEDED = "succeeded", "Succeeded"
        PARTIAL = "partial", "Partial"
        FAILED = "failed", "Failed"

    source_kind = models.CharField(max_length=16, choices=SourceKind.choices)
    source_url = models.URLField(max_length=500)
    query_hash = models.CharField(max_length=64, blank=True)
    osm_timestamp = models.DateTimeField(null=True, blank=True)
    retrieved_at = models.DateTimeField(default=timezone.now, db_index=True)
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.STARTED, db_index=True
    )
    feature_count = models.PositiveIntegerField(default=0)
    raw_payload_sha256 = models.CharField(max_length=64, blank=True)
    raw_payload_path = models.CharField(max_length=500, blank=True)
    attribution = models.CharField(
        max_length=255, default="© OpenStreetMap contributors"
    )
    metadata = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True)

    class Meta:
        ordering = ["-retrieved_at"]

    def __str__(self) -> str:
        return f"{self.source_kind}:{self.pk} ({self.status})"


class StudyArea(models.Model):
    class Status(models.TextChoices):
        CREATED = "created", "Created"
        PREPARATION_QUEUED = "preparation_queued", "Preparation Queued"
        PREPARING = "preparing", "Preparing"
        PARTIALLY_READY = "partially_ready", "Partially Ready"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"
        ARCHIVED = "archived", "Archived"

    class BoundaryKind(models.TextChoices):
        ADMINISTRATIVE = "administrative", "Administrative boundary"
        LOCALITY = "locality", "Neighbourhood / locality"
        MANUAL_DRAW = "manual_draw", "Manually drawn"
        UPLOADED = "uploaded", "Uploaded GeoJSON"
        CUSTOM = "custom", "Custom polygon"

    name = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180, unique=True)
    city = models.CharField(max_length=100, default="Noida")
    state = models.CharField(max_length=100, default="Uttar Pradesh")
    country_code = models.CharField(max_length=2, default="IN")
    boundary = models.MultiPolygonField(srid=4326)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="owned_study_areas",
    )
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.READY,
        db_index=True,
    )
    boundary_kind = models.CharField(
        max_length=32,
        choices=BoundaryKind.choices,
        default=BoundaryKind.ADMINISTRATIVE,
    )
    boundary_source_ref = models.CharField(max_length=120, blank=True)
    area_km2 = models.FloatField(null=True, blank=True)
    source_batch = models.ForeignKey(
        ImportBatch,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="study_areas",
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        indexes = [GistIndex(fields=["boundary"], name="study_boundary_gist_idx")]

    def __str__(self) -> str:
        return f"{self.name}, {self.city}"

    def update_area_km2(self, save: bool = True) -> float:
        from apps.geography.locations.validators import calculate_planar_area_km2
        val = calculate_planar_area_km2(self.boundary)
        self.area_km2 = round(val, 4)
        if save:
            self.save(update_fields=["area_km2", "updated_at"])
        return self.area_km2


class RegionalDataArtifact(models.Model):
    class ArtifactType(models.TextChoices):
        OSM_EXTRACT = "osm_extract", "OSM Extract (PBF)"
        OSM_OVERPASS = "osm_overpass", "OSM Overpass Extract"
        POPULATION_TILE = "population_tile", "Population Raster Tile"
        POPULATION_MOSAIC = "population_mosaic", "Population Mosaic (VRT)"
        VALHALLA_GRAPH = "valhalla_graph", "Valhalla Routing Graph"

    class Status(models.TextChoices):
        READY = "ready", "Ready"
        PENDING = "pending", "Pending"
        FAILED = "failed", "Failed"
        STALE = "stale", "Stale"

    artifact_type = models.CharField(
        max_length=32, choices=ArtifactType.choices, db_index=True
    )
    name = models.CharField(max_length=255)
    coverage_extent = models.PolygonField(srid=4326, null=True, blank=True)
    file_path = models.CharField(max_length=500, blank=True)
    file_checksum = models.CharField(max_length=64, blank=True)
    file_size_bytes = models.BigIntegerField(default=0)
    source_url = models.CharField(max_length=500, blank=True)
    source_version = models.CharField(max_length=64, blank=True)
    crs = models.CharField(max_length=64, blank=True)
    resolution = models.CharField(max_length=64, blank=True)
    attribution = models.CharField(
        max_length=255, default="© OpenStreetMap contributors"
    )
    license_name = models.CharField(max_length=100, default="ODbL")
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.READY, db_index=True
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["artifact_type", "name"]
        indexes = [
            GistIndex(fields=["coverage_extent"], name="artifact_geom_gist_idx")
        ]

    def __str__(self) -> str:
        return f"{self.artifact_type}: {self.name} ({self.status})"


class StudyAreaDatasetLink(models.Model):
    study_area = models.ForeignKey(
        StudyArea, on_delete=models.CASCADE, related_name="dataset_links"
    )
    artifact = models.ForeignKey(
        RegionalDataArtifact, on_delete=models.CASCADE, related_name="study_area_links"
    )
    role = models.CharField(max_length=32, default="source")
    coverage_status = models.CharField(max_length=24, default="full")
    is_active = models.BooleanField(default=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["study_area", "role", "artifact"]
        constraints = [
            models.UniqueConstraint(
                fields=["study_area", "artifact", "role"],
                name="unique_study_area_artifact_role",
            )
        ]

    def __str__(self) -> str:
        return f"{self.study_area.slug} -> {self.artifact.name} ({self.role})"


class StudyAreaPreparation(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        PARTIAL = "partial", "Partially Succeeded"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    class Stage(models.TextChoices):
        QUEUED = "queued", "Queued"
        CHECKING_ARTIFACTS = "checking_artifacts", "Checking existing artifacts"
        OSM_INGESTION = "osm_ingestion", "Ingesting OpenStreetMap features"
        POPULATION_INGESTION = "population_ingestion", "Ingesting population raster"
        ROUTING_VERIFICATION = "routing_verification", "Verifying routing graph"
        COMPLETED = "completed", "Preparation completed"
        FAILED = "failed", "Preparation failed"

    class ComponentStatus(models.TextChoices):
        QUEUED = "queued", "Queued"
        CHECKING = "checking", "Checking"
        REUSED = "reused", "Reused existing artifact"
        PREPARING = "preparing", "Preparing data"
        READY = "ready", "Ready"
        PARTIAL = "partial", "Partial"
        UNAVAILABLE = "unavailable", "Unavailable"
        FAILED = "failed", "Failed"

    study_area = models.ForeignKey(
        StudyArea, on_delete=models.CASCADE, related_name="preparations"
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="study_area_preparations",
    )
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    stage = models.CharField(
        max_length=32, choices=Stage.choices, default=Stage.QUEUED
    )
    osm_status = models.CharField(
        max_length=24,
        choices=ComponentStatus.choices,
        default=ComponentStatus.QUEUED,
    )
    population_status = models.CharField(
        max_length=24,
        choices=ComponentStatus.choices,
        default=ComponentStatus.QUEUED,
    )
    routing_status = models.CharField(
        max_length=24,
        choices=ComponentStatus.choices,
        default=ComponentStatus.QUEUED,
    )
    progress_pct = models.IntegerField(default=0)
    requested_options = models.JSONField(default=dict, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, db_index=True)
    celery_task_id = models.CharField(max_length=64, blank=True)
    retry_count = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True)
    log_entries = models.JSONField(default=list, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Preparation #{self.pk} for {self.study_area.slug} ({self.status})"

    def add_log(self, message: str, level: str = "info") -> None:
        if self.log_entries is None:
            self.log_entries = []
        self.log_entries.append({
            "timestamp": timezone.now().isoformat(),
            "level": level,
            "stage": self.stage,
            "message": message,
        })


class OSMFeature(models.Model):
    class OSMType(models.TextChoices):
        NODE = "node", "Node"
        WAY = "way", "Way"
        RELATION = "relation", "Relation"

    class Category(models.TextChoices):
        PARKS = "parks", "Parks and green space"
        EDUCATION = "education", "Education"
        HEALTHCARE = "healthcare", "Healthcare"
        TRANSIT = "transit", "Public transport"
        CIVIC = "civic", "Civic and community"
        OTHER = "other", "Other mapped facility"

    osm_type = models.CharField(max_length=8, choices=OSMType.choices)
    osm_id = models.PositiveBigIntegerField()
    feature_class = models.CharField(max_length=40)
    category = models.CharField(
        max_length=20, choices=Category.choices, db_index=True
    )
    name = models.CharField(max_length=240, blank=True)
    tags = models.JSONField(default=dict, blank=True)
    geometry = models.GeometryField(srid=4326, null=True, blank=True)
    # Field semantics:
    # - source_batch: FK to the ImportBatch that created or last modified the feature.
    # - first_seen_at: Timestamp of the import run when the feature was first ingested.
    # - last_seen_at: Timestamp of the import run when the feature's data was last changed.
    source_batch = models.ForeignKey(
        ImportBatch,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="features",
    )
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["category", "name", "osm_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["osm_type", "osm_id"], name="unique_osm_element"
            )
        ]
        indexes = [GistIndex(fields=["geometry"], name="osm_geom_gist_idx")]

    def __str__(self) -> str:
        label = self.name or f"{self.osm_type}/{self.osm_id}"
        return f"{label} [{self.category}]"

    @property
    def access_level(self) -> str:
        """Independently interpreted access restriction derived from raw tags."""
        from apps.geography.ingestion.classifier import interpret_access

        return interpret_access(self.tags)


class OSMRelationMember(models.Model):
    relation = models.ForeignKey(
        OSMFeature,
        on_delete=models.CASCADE,
        related_name="members",
    )
    member_type = models.CharField(
        max_length=8, choices=OSMFeature.OSMType.choices
    )
    member_ref = models.PositiveBigIntegerField()
    role = models.CharField(max_length=255, blank=True)
    sequence = models.PositiveIntegerField()
    geometry = models.GeometryField(srid=4326, null=True, blank=True)
    member_tags = models.JSONField(default=dict, blank=True)
    member_feature = models.ForeignKey(
        OSMFeature,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="relation_memberships",
    )

    class Meta:
        ordering = ["relation", "sequence"]
        constraints = [
            models.UniqueConstraint(
                fields=["relation", "sequence"],
                name="unique_relation_member_sequence",
            )
        ]
        indexes = [
            models.Index(
                fields=["member_type", "member_ref"],
                name="rel_member_ref_idx",
            ),
            GistIndex(fields=["geometry"], name="rel_member_geom_gist_idx"),
        ]

    def __str__(self) -> str:
        role_desc = f" ({self.role})" if self.role else ""
        return f"{self.relation.osm_id} -> {self.member_type}/{self.member_ref}#{self.sequence}{role_desc}"
