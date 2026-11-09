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
    name = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180, unique=True)
    city = models.CharField(max_length=100, default="Noida")
    state = models.CharField(max_length=100, default="Uttar Pradesh")
    country_code = models.CharField(max_length=2, default="IN")
    boundary = models.MultiPolygonField(srid=4326)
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
