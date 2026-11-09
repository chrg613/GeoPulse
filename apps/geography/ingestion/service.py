"""Service orchestrating the complete OpenStreetMap ingestion workflow.

Data Lifecycle and Field Semantics:
- `first_seen_at`: Timestamp when an OSM feature was first observed and created in GeoPulse.
  Strictly preserved across all subsequent imports.
- `last_seen_at`: Timestamp when an OSM feature's data (geometry, tags, name, category) was
  last modified by an import. When an incoming feature is unchanged, database writes are
  skipped, leaving `last_seen_at` representing the timestamp of the last confirmed data change.
- `source_batch`: ForeignKey to the `ImportBatch` that created or last modified the feature.
"""

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.geography.ingestion.client import OverpassClient
from apps.geography.ingestion.constants import (
    DEFAULT_ATTRIBUTION,
    DEFAULT_OVERPASS_ENDPOINT,
    DEFAULT_TIMEOUT_SECONDS,
)
from apps.geography.ingestion.exceptions import (
    IngestionDatabaseError,
    IngestionError,
    OverpassResponseInvalidError,
    StudyAreaNotFoundError,
)
from apps.geography.ingestion.parser import (
    ParsedFeature,
    SkippedElement,
    parse_overpass_elements,
    validate_overpass_payload,
)
from apps.geography.ingestion.query import (
    build_overpass_query,
    compute_query_hash,
    get_overpass_bbox_from_geos_extent,
)
from apps.geography.models import (
    ImportBatch,
    OSMFeature,
    OSMRelationMember,
    StudyArea,
)

logger = logging.getLogger(__name__)


def _geometries_equal(g1: Any, g2: Any, tol: float = 1e-7) -> bool:
    """Check geometric equality handling nulls safely."""
    if g1 is None and g2 is None:
        return True
    if g1 is None or g2 is None:
        return False
    return bool(g1.equals_exact(g2, tolerance=tol))


@dataclass
class IngestionResult:
    """Summary of an executed OSM ingestion run with fully reconciled statistics.

    Reconciliation guarantees:
        elements_received == parsed_count + skipped_count
        parsed_count == created_count + updated_count + unchanged_count
    """

    batch: ImportBatch
    elements_received: int
    parsed_count: int
    created_count: int
    updated_count: int
    unchanged_count: int
    skipped_count: int
    skipped_elements: list[SkippedElement]
    duration_seconds: float

    @property
    def total_observed(self) -> int:
        return self.created_count + self.updated_count + self.unchanged_count


class OSMIngestionService:
    """Callable service for acquiring, validating, reconstructing, and persisting OSM data."""

    def __init__(
        self,
        endpoint: str = DEFAULT_OVERPASS_ENDPOINT,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        client: OverpassClient | None = None,
        raw_data_dir: Path | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.timeout = timeout
        self.client = client or OverpassClient(
            endpoint=endpoint, timeout=timeout
        )
        base_dir = getattr(settings, "BASE_DIR", Path.cwd())
        self.raw_data_dir = raw_data_dir or (
            Path(base_dir) / "data" / "raw" / "overpass"
        )

    def run(
        self,
        study_area_slug: str,
        from_file: str | Path | None = None,
    ) -> IngestionResult:
        """Run the ingestion pipeline for a given study area.

        Args:
            study_area_slug: Unique slug of the target StudyArea.
            from_file: Optional path to a local cached JSON file instead of making network calls.

        Returns:
            IngestionResult: Structured results of the import run with reconciled statistics.

        Raises:
            StudyAreaNotFoundError: If the study area does not exist.
            IngestionDatabaseError: If database transaction fails.
            OverpassClientError: On network or protocol errors.
            OverpassResponseInvalidError: If payload fails structural validation.
        """
        start_time = time.time()
        study_area = StudyArea.objects.filter(slug=study_area_slug).first()
        if not study_area:
            raise StudyAreaNotFoundError(
                f"StudyArea with slug '{study_area_slug}' not found."
            )

        query_str: str | None = None
        query_hash = ""
        source_url = self.endpoint
        initial_metadata: dict[str, Any] = {
            "study_area_slug": study_area.slug,
            "study_area_id": study_area.id,
        }

        if from_file:
            from_path = Path(from_file).resolve()
            source_url = f"file://{from_path}"
            initial_metadata["from_file"] = str(from_path)
        else:
            bbox = get_overpass_bbox_from_geos_extent(
                study_area.boundary.extent
            )
            query_str = build_overpass_query(
                bbox, timeout_seconds=self.timeout
            )
            query_hash = compute_query_hash(query_str)
            initial_metadata["bbox"] = list(bbox)
            initial_metadata["query_text"] = query_str

        # 1. Create ImportBatch row BEFORE beginning network/read operation
        batch = ImportBatch.objects.create(
            source_kind=ImportBatch.SourceKind.OVERPASS,
            source_url=source_url,
            query_hash=query_hash,
            status=ImportBatch.Status.STARTED,
            retrieved_at=timezone.now(),
            metadata=initial_metadata,
        )

        try:
            # 2. Acquire raw payload (from local file or Overpass API)
            if from_file:
                try:
                    raw_bytes = from_path.read_bytes()
                except OSError as exc:
                    raise IngestionError(
                        f"Failed to read file from '{from_path}': {exc}"
                    ) from exc
                try:
                    payload_data = json.loads(raw_bytes.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise OverpassResponseInvalidError(
                        f"Failed to parse JSON from file '{from_path}': {exc}"
                    ) from exc
            else:
                assert query_str is not None
                payload_data, raw_bytes = self.client.query(query_str)

            # 3. Persist raw payload to disk outside Git and immediately commit provenance
            payload_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            try:
                self.raw_data_dir.mkdir(parents=True, exist_ok=True)
                raw_payload_file = (
                    self.raw_data_dir / f"{batch.id}_{payload_sha256[:12]}.json"
                )
                raw_payload_file.write_bytes(raw_bytes)
                batch.raw_payload_path = str(raw_payload_file)
            except OSError as exc:
                raise IngestionError(
                    f"Failed to persist raw payload to disk: {exc}"
                ) from exc

            batch.raw_payload_sha256 = payload_sha256

            # 4. Extract provenance from Overpass metadata (osm3s)
            osm3s = (
                payload_data.get("osm3s", {})
                if isinstance(payload_data, dict)
                else {}
            )
            osm_timestamp_str = osm3s.get("timestamp_osm_base")
            if osm_timestamp_str:
                batch.osm_timestamp = parse_datetime(osm_timestamp_str)
            batch.attribution = (
                osm3s.get("copyright") or DEFAULT_ATTRIBUTION
            )[:255]

            # Immediately commit raw provenance to DB so failures preserve it
            batch.save(
                update_fields=[
                    "raw_payload_sha256",
                    "raw_payload_path",
                    "osm_timestamp",
                    "attribution",
                    "metadata",
                ]
            )

            # 5. Validate response structure (elements must exist and be a list)
            elements = validate_overpass_payload(payload_data)

            # 6. Parse elements and reconstruct geometries
            parsed_features, skipped_elements = parse_overpass_elements(
                elements
            )

            # 7. Upsert features into PostGIS within an atomic database transaction
            created_count = 0
            updated_count = 0
            unchanged_count = 0
            category_counts: dict[str, int] = {}
            now = timezone.now()

            try:
                with transaction.atomic():
                    # Bulk lookup existing features by osm_id
                    osm_ids = [feat.osm_id for feat in parsed_features]
                    existing_qs = OSMFeature.objects.filter(osm_id__in=osm_ids)
                    existing_map = {
                        (f.osm_type, f.osm_id): f for f in existing_qs
                    }
                    feature_instances: dict[tuple[str, int], OSMFeature] = {}

                    for feat in parsed_features:
                        cat = feat.category
                        category_counts[cat] = (
                            category_counts.get(cat, 0) + 1
                        )
                        key = (feat.osm_type, feat.osm_id)
                        existing = existing_map.get(key)

                        if existing is None:
                            # Create new feature: record first_seen_at and source_batch
                            new_feat = OSMFeature.objects.create(
                                osm_type=feat.osm_type,
                                osm_id=feat.osm_id,
                                feature_class=feat.feature_class,
                                category=feat.category,
                                name=feat.name,
                                tags=feat.tags,
                                geometry=feat.geometry,
                                source_batch=batch,
                                first_seen_at=now,
                                last_seen_at=now,
                            )
                            created_count += 1
                            feature_instances[key] = new_feat
                        else:
                            # Check if imported state is unchanged
                            is_geom_equal = _geometries_equal(
                                existing.geometry, feat.geometry
                            )
                            is_tags_equal = existing.tags == feat.tags
                            is_meta_equal = (
                                existing.category == feat.category
                                and existing.feature_class == feat.feature_class
                                and existing.name == feat.name
                            )

                            if (
                                is_geom_equal
                                and is_tags_equal
                                and is_meta_equal
                            ):
                                # State is completely unchanged. Avoid unnecessary database UPDATE!
                                unchanged_count += 1
                            else:
                                # State has changed: update feature fields.
                                # Note: source_batch records the batch that modified it.
                                # first_seen_at is strictly preserved across all imports!
                                existing.category = feat.category
                                existing.feature_class = feat.feature_class
                                existing.name = feat.name
                                existing.tags = feat.tags
                                existing.geometry = feat.geometry
                                existing.source_batch = batch
                                existing.last_seen_at = now
                                existing.save(
                                    update_fields=[
                                        "category",
                                        "feature_class",
                                        "name",
                                        "tags",
                                        "geometry",
                                        "source_batch",
                                        "last_seen_at",
                                    ]
                                )
                                updated_count += 1
                            feature_instances[key] = existing

                    # 2. Persist & reconcile OSMRelationMember records for relations
                    rel_features = [
                        f for f in parsed_features if f.osm_type == "relation"
                    ]
                    if rel_features:
                        member_keys = {
                            (m.member_type, m.member_ref)
                            for f in rel_features
                            for m in f.members
                        }
                        target_feature_map: dict[tuple[str, int], OSMFeature] = {}
                        if member_keys:
                            m_types = {k[0] for k in member_keys}
                            m_ids = {k[1] for k in member_keys}
                            for target_f in OSMFeature.objects.filter(
                                osm_type__in=m_types, osm_id__in=m_ids
                            ):
                                target_feature_map[
                                    (target_f.osm_type, target_f.osm_id)
                                ] = target_f

                        for rel_feat in rel_features:
                            parent_obj = feature_instances[
                                (rel_feat.osm_type, rel_feat.osm_id)
                            ]
                            existing_members = list(
                                OSMRelationMember.objects.filter(
                                    relation=parent_obj
                                ).order_by("sequence")
                            )

                            # Check if existing members are identical
                            is_members_identical = len(
                                existing_members
                            ) == len(rel_feat.members)
                            if is_members_identical:
                                for ex_m, in_m in zip(
                                    existing_members, rel_feat.members
                                ):
                                    resolved_feat = target_feature_map.get(
                                        (in_m.member_type, in_m.member_ref)
                                    )
                                    resolved_feat_id = (
                                        resolved_feat.id
                                        if resolved_feat
                                        else None
                                    )
                                    if not (
                                        ex_m.member_type == in_m.member_type
                                        and ex_m.member_ref == in_m.member_ref
                                        and ex_m.role == in_m.role
                                        and ex_m.sequence == in_m.sequence
                                        and ex_m.member_tags == in_m.member_tags
                                        and _geometries_equal(
                                            ex_m.geometry, in_m.geometry
                                        )
                                        and ex_m.member_feature_id
                                        == resolved_feat_id
                                    ):
                                        is_members_identical = False
                                        break

                            if not is_members_identical:
                                # Reconcile atomically: update in-place to preserve PKs where possible
                                for in_m in rel_feat.members:
                                    resolved_feat = target_feature_map.get(
                                        (in_m.member_type, in_m.member_ref)
                                    )
                                    if in_m.sequence < len(existing_members):
                                        ex_m = existing_members[in_m.sequence]
                                        ex_m.member_type = in_m.member_type
                                        ex_m.member_ref = in_m.member_ref
                                        ex_m.role = in_m.role
                                        ex_m.sequence = in_m.sequence
                                        ex_m.geometry = in_m.geometry
                                        ex_m.member_tags = in_m.member_tags
                                        ex_m.member_feature = resolved_feat
                                        ex_m.save()
                                    else:
                                        OSMRelationMember.objects.create(
                                            relation=parent_obj,
                                            member_type=in_m.member_type,
                                            member_ref=in_m.member_ref,
                                            role=in_m.role,
                                            sequence=in_m.sequence,
                                            geometry=in_m.geometry,
                                            member_tags=in_m.member_tags,
                                            member_feature=resolved_feat,
                                        )

                                if len(rel_feat.members) < len(
                                    existing_members
                                ):
                                    OSMRelationMember.objects.filter(
                                        relation=parent_obj,
                                        sequence__gte=len(rel_feat.members),
                                    ).delete()

            except Exception as exc:
                raise IngestionDatabaseError(
                    f"Failed to upsert OSM features in database: {exc}"
                ) from exc

            # 8. Reconciled statistics and final batch state
            duration = round(time.time() - start_time, 2)
            total_observed = created_count + updated_count + unchanged_count
            batch.feature_count = total_observed

            if skipped_elements:
                batch.status = ImportBatch.Status.PARTIAL
            else:
                batch.status = ImportBatch.Status.SUCCEEDED

            # Merge metadata, preserving study_area_id, bbox, query_text, etc.
            batch.metadata = {
                **batch.metadata,
                "elements_received": len(elements),
                "parsed_count": len(parsed_features),
                "created_count": created_count,
                "updated_count": updated_count,
                "unchanged_count": unchanged_count,
                "skipped_count": len(skipped_elements),
                "skipped_reasons": [s.to_dict() for s in skipped_elements],
                "category_counts": category_counts,
                "duration_seconds": duration,
            }
            batch.save()

            logger.info(
                "OSM Ingestion finished for '%s' in %.2fs: "
                "status=%s, received=%d, parsed=%d, created=%d, updated=%d, unchanged=%d, skipped=%d",
                study_area.slug,
                duration,
                batch.status,
                len(elements),
                len(parsed_features),
                created_count,
                updated_count,
                unchanged_count,
                len(skipped_elements),
            )

            return IngestionResult(
                batch=batch,
                elements_received=len(elements),
                parsed_count=len(parsed_features),
                created_count=created_count,
                updated_count=updated_count,
                unchanged_count=unchanged_count,
                skipped_count=len(skipped_elements),
                skipped_elements=skipped_elements,
                duration_seconds=duration,
            )

        except Exception as exc:
            # Lifecycle guarantee: every started batch must reach a terminal state
            batch.status = ImportBatch.Status.FAILED
            batch.error_message = f"{type(exc).__name__}: {exc}"
            batch.metadata = {
                **batch.metadata,
                "failed_at": timezone.now().isoformat(),
                "error_type": type(exc).__name__,
                "error_message": str(exc),
            }
            batch.save()
            raise
