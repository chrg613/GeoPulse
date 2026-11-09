"""OSM Import Audit Service for GeoPulse.

Performs data quality, payload reconciliation, and provenance verification
for an ImportBatch and its associated OSM features using PostGIS spatial operations.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.contrib.gis.db.models.functions import GeometryType, IsValid
from django.db import models
from django.db.models import Count, F, Func, Q

from apps.geography.models import ImportBatch, OSMFeature, StudyArea


class ImportBatchNotFoundError(Exception):
    """Raised when the requested ImportBatch does not exist."""


def calculate_file_sha256(path: Path) -> str:
    """Calculate SHA-256 checksum in 64 KiB streaming chunks for memory efficiency."""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


@dataclass
class OSMImportAuditReport:
    """Detailed audit report for an OpenStreetMap import batch."""

    batch: ImportBatch
    study_area: StudyArea | None
    study_area_resolution_method: str | None
    is_query_bounding_box: bool
    spatial_advisory: str | None

    # Audit Scope & Reconciliation
    audit_scope: str  # "complete_payload" | "source_batch_records_only"
    audit_scope_description: str
    payload_elements_count: int | None
    parsed_elements_count: int | None
    persisted_features_count: int
    modified_in_batch_count: int
    unchanged_persisted_count: int
    missing_from_database_count: int
    missing_from_database_sample: list[dict[str, Any]]

    # Feature counts & Category breakdown (across all persisted features in scope)
    total_features: int
    category_counts: dict[str, int]

    # OSM Type breakdown
    osm_type_counts: dict[str, int]

    # Geometry distribution
    geometry_type_counts: dict[str, int]

    # Missing and invalid geometries
    missing_geometry_count: int
    missing_geometry_sample: list[dict[str, Any]]
    invalid_geometry_count: int
    invalid_geometries: list[dict[str, Any]]
    member_backed_relations_count: int
    member_backed_relations_details: list[dict[str, Any]]
    empty_relations_count: int
    unresolved_relation_members_count: int

    # Features without names
    unnamed_count: int
    unnamed_by_category: dict[str, int]
    unnamed_sample: list[dict[str, Any]]

    # Duplicate OSM identities
    duplicate_identity_count: int
    duplicate_identities: list[dict[str, Any]]
    skipped_duplicates_count: int

    # Counts by feature_class
    feature_class_counts: list[dict[str, Any]]

    # Features inside versus outside StudyArea
    spatial_audit_available: bool
    inside_count: int
    strictly_within_count: int
    boundary_intersecting_count: int
    outside_count: int
    outside_sample: list[dict[str, Any]]

    # Suspicious or unsupported tags
    suspicious_tags_count: int
    suspicious_tags_sample: list[dict[str, Any]]
    skipped_elements_from_metadata: list[dict[str, Any]]

    # Provenance and file verification
    raw_payload_file_exists: bool
    raw_payload_file_size: int | None
    calculated_payload_sha256: str | None
    raw_payload_sha256_match: bool | None
    provenance_details: dict[str, Any] = field(default_factory=dict)

    # Verdict
    verdict_status: str = "PASS"  # "PASS", "PASS_WITH_ADVISORIES", "FAIL"
    verdict_summary: str = ""
    verdict_issues: list[str] = field(default_factory=list)
    verdict_advisories: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize audit report to a machine-readable dictionary for JSON output."""
        return {
            "verdict": {
                "status": self.verdict_status,
                "summary": self.verdict_summary,
                "issues": self.verdict_issues,
                "advisories": self.verdict_advisories,
            },
            "scope": {
                "type": self.audit_scope,
                "description": self.audit_scope_description,
                "payload_elements_count": self.payload_elements_count,
                "parsed_elements_count": self.parsed_elements_count,
                "persisted_features_count": self.persisted_features_count,
                "modified_in_batch_count": self.modified_in_batch_count,
                "unchanged_persisted_count": self.unchanged_persisted_count,
                "missing_from_database_count": self.missing_from_database_count,
                "missing_from_database_sample": self.missing_from_database_sample,
                "skipped_elements_count": len(self.skipped_elements_from_metadata),
            },
            "batch": {
                "id": self.batch.pk,
                "status": self.batch.status,
                "source_kind": self.batch.source_kind,
                "source_url": self.batch.source_url,
                "osm_timestamp": (
                    self.batch.osm_timestamp.isoformat()
                    if self.batch.osm_timestamp
                    else None
                ),
                "retrieved_at": (
                    self.batch.retrieved_at.isoformat()
                    if self.batch.retrieved_at
                    else None
                ),
                "raw_payload_sha256_expected": self.batch.raw_payload_sha256,
                "raw_payload_sha256_calculated": self.calculated_payload_sha256,
                "raw_payload_sha256_verified": self.raw_payload_sha256_match,
                "raw_payload_path": self.batch.raw_payload_path,
                "raw_payload_file_exists": self.raw_payload_file_exists,
                "raw_payload_file_size_bytes": self.raw_payload_file_size,
                "attribution": self.batch.attribution,
                "metadata": self.batch.metadata or {},
                "error_message": self.batch.error_message,
            },
            "study_area": {
                "id": self.study_area.pk if self.study_area else None,
                "name": self.study_area.name if self.study_area else None,
                "slug": self.study_area.slug if self.study_area else None,
                "resolution_method": self.study_area_resolution_method,
                "is_query_bounding_box": self.is_query_bounding_box,
            }
            if self.study_area
            else None,
            "counts": {
                "total_features": self.total_features,
                "by_category": self.category_counts,
                "by_osm_type": self.osm_type_counts,
                "by_geometry_type": self.geometry_type_counts,
                "by_feature_class": self.feature_class_counts,
            },
            "data_quality": {
                "missing_geometries": self.missing_geometry_count,
                "missing_geometry_sample": self.missing_geometry_sample,
                "invalid_geometries": {
                    "count": self.invalid_geometry_count,
                    "sample": self.invalid_geometries,
                },
                "member_backed_relations": {
                    "count": self.member_backed_relations_count,
                    "empty_count": self.empty_relations_count,
                    "unresolved_members_count": self.unresolved_relation_members_count,
                    "relations": self.member_backed_relations_details,
                },
                "unnamed_features": {
                    "count": self.unnamed_count,
                    "percentage": round(
                        (self.unnamed_count / self.total_features * 100)
                        if self.total_features
                        else 0.0,
                        2,
                    ),
                    "by_category": self.unnamed_by_category,
                    "sample": self.unnamed_sample,
                },
                "duplicate_identities": {
                    "database_count": self.duplicate_identity_count,
                    "duplicates": self.duplicate_identities,
                    "skipped_in_batch": self.skipped_duplicates_count,
                },
            },
            "spatial_alignment": {
                "available": self.spatial_audit_available,
                "is_query_bounding_box": self.is_query_bounding_box,
                "boundary_type": (
                    "query_window" if self.is_query_bounding_box else "administrative"
                ),
                "strictly_within": self.strictly_within_count,
                "boundary_intersecting": self.boundary_intersecting_count,
                "total_inside": self.inside_count,
                "outside": self.outside_count,
                "outside_sample": self.outside_sample,
                "missing_geometries_unaligned": self.missing_geometry_count,
                "advisory": self.spatial_advisory,
            },
            "suspicious_tags": {
                "count": self.suspicious_tags_count,
                "sample": self.suspicious_tags_sample,
                "skipped_elements_from_metadata": self.skipped_elements_from_metadata,
            },
        }


class OSMImportAuditor:
    """Auditor engine that evaluates data quality of an ImportBatch."""

    SUSPICIOUS_KEY_PREFIXES = (
        "disused:",
        "abandoned:",
        "construction:",
        "demolished:",
        "proposed:",
        "razed:",
        "was:",
    )
    SUSPICIOUS_EXACT_KEYS = (
        "fixme",
        "FIXME",
        "todo",
        "TODO",
        "note",
        "disused",
        "abandoned",
        "construction",
        "demolished",
    )

    def __init__(self, batch_id: int):
        self.batch_id = batch_id

    def run(self) -> OSMImportAuditReport:
        """Run all audit checks and generate the audit report."""
        batch = ImportBatch.objects.filter(pk=self.batch_id).first()
        if not batch:
            raise ImportBatchNotFoundError(
                f"ImportBatch with ID {self.batch_id} does not exist."
            )

        batch_metadata = batch.metadata or {}

        # 1. Resolve StudyArea
        study_area, resolution_method = self._resolve_study_area(batch)
        is_query_bbox, spatial_advisory = self._assess_study_area_envelope(
            study_area, batch
        )

        # 2. Parse Skipped Elements from batch metadata
        raw_skipped = batch_metadata.get("skipped_reasons", [])
        skipped_list: list[dict[str, Any]] = []
        if isinstance(raw_skipped, list):
            for item in raw_skipped:
                if isinstance(item, dict):
                    skipped_list.append(item)
                else:
                    skipped_list.append({"reason": str(item)})
        elif isinstance(raw_skipped, dict):
            for k, val in raw_skipped.items():
                if isinstance(val, list):
                    for sub in val:
                        if isinstance(sub, dict):
                            skipped_list.append({**sub, "reason": sub.get("reason", k)})
                        else:
                            skipped_list.append({"reason": f"{k}: {sub}"})
                elif isinstance(val, dict):
                    skipped_list.append({**val, "reason": val.get("reason", k)})
                else:
                    skipped_list.append({"reason": f"{k}: {val}"})

        skipped_duplicates = [
            r
            for r in skipped_list
            if "duplicate" in str(r.get("reason", "")).lower()
        ]
        skipped_duplicates_count = len(skipped_duplicates)

        skipped_identities = {
            (s.get("osm_type"), int(s["osm_id"]))
            for s in skipped_list
            if s.get("osm_type") and s.get("osm_id") is not None
        }

        # 3. Raw Payload File Verification (Streaming SHA-256 Checksum)
        raw_payload_file_exists = False
        raw_payload_file_size: int | None = None
        calculated_payload_sha256: str | None = None
        raw_payload_sha256_match: bool | None = None
        payload_elements: list[dict[str, Any]] = []
        payload_loaded = False

        if batch.raw_payload_path:
            p = Path(batch.raw_payload_path)
            if p.is_file():
                raw_payload_file_exists = True
                try:
                    raw_payload_file_size = p.stat().st_size
                    calculated_payload_sha256 = calculate_file_sha256(p)
                    if batch.raw_payload_sha256:
                        raw_payload_sha256_match = (
                            calculated_payload_sha256.lower()
                            == batch.raw_payload_sha256.strip().lower()
                        )
                    # Attempt to load elements from JSON payload
                    with open(p, "r", encoding="utf-8") as f:
                        payload_data = json.load(f)
                    if isinstance(payload_data, dict) and "elements" in payload_data:
                        payload_elements = payload_data["elements"]
                        payload_loaded = True
                except Exception:
                    raw_payload_file_size = None
                    calculated_payload_sha256 = None
                    raw_payload_sha256_match = None
                    payload_loaded = False

        # 4. Resolve Audit Scope & Persisted Features
        # An audit of an ImportBatch evaluates the complete payload (created, updated,
        # and unchanged records retained from prior batches). If raw payload is missing,
        # it falls back to source_batch foreign key records only.
        missing_from_db_sample: list[dict[str, Any]] = []
        missing_from_db_count = 0

        if payload_loaded and payload_elements:
            audit_scope = "complete_payload"
            audit_scope_description = (
                "Complete payload audit: Evaluates all persisted OSM features "
                "represented by the raw payload, including unchanged records "
                "retained from prior imports."
            )
            payload_elements_count = len(payload_elements)

            # Map (osm_type, osm_id) identities from payload that were NOT intentionally skipped
            type_ids: dict[str, set[int]] = {}
            for el in payload_elements:
                if isinstance(el, dict):
                    t = el.get("type")
                    i = el.get("id")
                    if t and i is not None:
                        ident = (t, int(i))
                        if ident not in skipped_identities:
                            type_ids.setdefault(t, set()).add(int(i))

            parsed_elements_count = sum(len(ids) for ids in type_ids.values())

            # Query all matching OSMFeature records across the database
            q = Q()
            for t, ids in type_ids.items():
                q |= Q(osm_type=t, osm_id__in=ids)

            if q:
                features = OSMFeature.objects.filter(q)
            else:
                features = OSMFeature.objects.none()

            persisted_identities = set(
                features.values_list("osm_type", "osm_id")
            )

            # Distinguish intentionally skipped elements from missing-from-DB records
            for el in payload_elements:
                if isinstance(el, dict):
                    t = el.get("type")
                    i = el.get("id")
                    if t and i is not None:
                        ident = (t, int(i))
                        if ident not in skipped_identities and ident not in persisted_identities:
                            missing_from_db_count += 1
                            if len(missing_from_db_sample) < 10:
                                missing_from_db_sample.append(
                                    {
                                        "osm_type": t,
                                        "osm_id": int(i),
                                        "tags": el.get("tags", {}),
                                    }
                                )

            persisted_features_count = features.count()
            modified_in_batch_count = features.filter(source_batch=batch).count()
            unchanged_persisted_count = features.exclude(source_batch=batch).count()

        else:
            # Fallback when raw payload file is missing or unparseable
            audit_scope = "source_batch_records_only"
            audit_scope_description = (
                "Source batch audit: Raw payload file is missing or unavailable. "
                "Evaluates only features directly created or updated in this batch "
                "(source_batch foreign key). Unchanged records from prior batches "
                "could not be resolved from raw payload."
            )
            payload_elements_count = batch_metadata.get("elements_received")
            parsed_elements_count = batch_metadata.get("features_parsed") or batch_metadata.get("parsed_count")
            features = OSMFeature.objects.filter(source_batch=batch)
            persisted_features_count = features.count()
            modified_in_batch_count = persisted_features_count
            unchanged_persisted_count = 0
            missing_from_db_count = 0

        total_features = persisted_features_count

        # 5. Category counts (across all persisted features in scope)
        category_counts = {cat: 0 for cat in OSMFeature.Category.values}
        for item in (
            features.values("category")
            .annotate(count=Count("id"))
            .order_by("-count")
        ):
            category_counts[item["category"]] = item["count"]

        # 6. OSM Type counts
        osm_type_counts = {t: 0 for t in OSMFeature.OSMType.values}
        for item in (
            features.values("osm_type")
            .annotate(count=Count("id"))
            .order_by("-count")
        ):
            osm_type_counts[item["osm_type"]] = item["count"]

        # 7. Geometry Type breakdown (PostGIS GeometryType)
        geom_type_counts: dict[str, int] = {}
        for item in (
            features.annotate(gtype=GeometryType("geometry"))
            .values("gtype")
            .annotate(count=Count("id"))
            .order_by("-count")
        ):
            raw_type = item["gtype"] or "UNKNOWN"
            upper_type = raw_type.replace("ST_", "").upper()
            mapping = {
                "POINT": "Point",
                "POLYGON": "Polygon",
                "LINESTRING": "LineString",
                "MULTIPOLYGON": "MultiPolygon",
                "MULTILINESTRING": "MultiLineString",
                "MULTIPOINT": "MultiPoint",
                "GEOMETRYCOLLECTION": "GeometryCollection",
            }
            clean_type = mapping.get(upper_type, upper_type.capitalize())
            geom_type_counts[clean_type] = item["count"]

        # 8. Missing and Invalid Geometries (PostGIS IsValid and ST_IsValidReason)
        all_missing_geom_features = features.filter(geometry__isnull=True)
        valid_geom_qs = features.filter(geometry__isnull=False)

        ordinary_missing_sample: list[dict[str, Any]] = []
        ordinary_missing_count = 0
        member_backed_relations_details: list[dict[str, Any]] = []
        member_backed_relations_count = 0
        empty_relations_count = 0
        unusable_relations_count = 0
        unresolved_relation_members_count = 0

        for feat in all_missing_geom_features:
            is_logical_relation = (
                feat.osm_type == OSMFeature.OSMType.RELATION
                and (
                    feat.feature_class
                    in ("public_transport=stop_area", "public_transport=stop_area_group")
                    or (feat.tags or {}).get("public_transport")
                    in ("stop_area", "stop_area_group")
                    or (feat.tags or {}).get("type") in ("public_transport", "stop_area")
                )
            )
            if is_logical_relation:
                members = feat.members.all()
                m_count = members.count()
                usable_geom_count = members.filter(geometry__isnull=False).count()
                unresolved_ref_count = members.filter(member_feature__isnull=True).count()
                missing_m_geom_count = members.filter(geometry__isnull=True).count()

                if m_count == 0:
                    empty_relations_count += 1
                elif usable_geom_count == 0:
                    unusable_relations_count += 1

                member_backed_relations_count += 1
                unresolved_relation_members_count += unresolved_ref_count
                member_backed_relations_details.append(
                    {
                        "osm_type": feat.osm_type,
                        "osm_id": feat.osm_id,
                        "name": feat.name or f"relation/{feat.osm_id}",
                        "feature_class": feat.feature_class,
                        "members_count": m_count,
                        "usable_members_count": usable_geom_count,
                        "missing_member_geom_count": missing_m_geom_count,
                        "unresolved_members_count": unresolved_ref_count,
                    }
                )
            else:
                ordinary_missing_count += 1
                if len(ordinary_missing_sample) < 10:
                    ordinary_missing_sample.append(
                        {
                            "osm_type": feat.osm_type,
                            "osm_id": feat.osm_id,
                            "name": feat.name or "",
                            "category": feat.category,
                            "feature_class": feat.feature_class,
                        }
                    )

        missing_geom_count = ordinary_missing_count

        invalid_qs = valid_geom_qs.annotate(is_valid=IsValid("geometry")).filter(
            is_valid=False
        )
        invalid_geom_count = invalid_qs.count()
        invalid_geometries: list[dict[str, Any]] = []
        if invalid_geom_count > 0:
            invalid_with_reason = (
                invalid_qs.annotate(
                    reason=Func(
                        F("geometry"),
                        function="ST_IsValidReason",
                        output_field=models.CharField(),
                    )
                ).values("osm_type", "osm_id", "name", "reason")[:10]
            )
            for item in invalid_with_reason:
                invalid_geometries.append(
                    {
                        "osm_type": item["osm_type"],
                        "osm_id": item["osm_id"],
                        "name": item["name"] or "",
                        "reason": item["reason"],
                    }
                )

        # 9. Unnamed Features
        unnamed_qs = features.filter(Q(name__isnull=True) | Q(name__exact=""))
        unnamed_count = unnamed_qs.count()
        unnamed_by_cat_qs = (
            unnamed_qs.values("category")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        unnamed_by_category = {
            item["category"]: item["count"] for item in unnamed_by_cat_qs
        }
        unnamed_sample = list(
            unnamed_qs.values("osm_type", "osm_id", "category", "feature_class")[:10]
        )

        # 10. Duplicate OSM Identities in DB (among features in scope)
        dup_qs = (
            features.values("osm_type", "osm_id")
            .annotate(count=Count("id"))
            .filter(count__gt=1)
        )
        duplicate_identity_count = dup_qs.count()
        duplicate_identities = list(dup_qs[:10])

        # 11. Feature Class Counts
        feature_class_counts = list(
            features.values("feature_class", "category")
            .annotate(count=Count("id"))
            .order_by("-count")
        )

        # 12. Spatial Alignment (Inside vs Outside StudyArea Polygon)
        # Evaluated across all persisted features in scope.
        if study_area and study_area.boundary:
            spatial_audit_available = True
            inside_count = valid_geom_qs.filter(
                geometry__intersects=study_area.boundary
            ).count()
            strictly_within_count = valid_geom_qs.filter(
                geometry__within=study_area.boundary
            ).count()
            boundary_intersecting_count = inside_count - strictly_within_count
            outside_qs = valid_geom_qs.exclude(
                geometry__intersects=study_area.boundary
            )
            outside_count = outside_qs.count()
            outside_sample = list(
                outside_qs.values(
                    "osm_type", "osm_id", "name", "category", "feature_class"
                )[:10]
            )
        else:
            spatial_audit_available = False
            inside_count = 0
            strictly_within_count = 0
            boundary_intersecting_count = 0
            outside_count = 0
            outside_sample = []

        # 13. Suspicious / Unsupported Tags (streams via .values())
        suspicious_tags_sample, suspicious_tags_count = self._audit_suspicious_tags(
            features
        )

        # 14. Determine Overall Audit Verdict
        verdict_status, verdict_summary, verdict_issues, verdict_advisories = (
            self._determine_verdict(
                batch=batch,
                invalid_geom_count=invalid_geom_count,
                missing_geom_count=missing_geom_count,
                empty_relations_count=empty_relations_count,
                unusable_relations_count=unusable_relations_count,
                member_backed_relations_count=member_backed_relations_count,
                unresolved_relation_members_count=unresolved_relation_members_count,
                duplicate_identity_count=duplicate_identity_count,
                raw_payload_sha256_match=raw_payload_sha256_match,
                raw_payload_file_exists=raw_payload_file_exists,
                outside_count=outside_count,
                unnamed_count=unnamed_count,
                skipped_count=len(skipped_list),
                missing_from_db_count=missing_from_db_count,
                suspicious_tags_count=suspicious_tags_count,
                is_query_bbox=is_query_bbox,
                audit_scope=audit_scope,
            )
        )

        return OSMImportAuditReport(
            batch=batch,
            study_area=study_area,
            study_area_resolution_method=resolution_method,
            is_query_bounding_box=is_query_bbox,
            spatial_advisory=spatial_advisory,
            audit_scope=audit_scope,
            audit_scope_description=audit_scope_description,
            payload_elements_count=payload_elements_count,
            parsed_elements_count=parsed_elements_count,
            persisted_features_count=persisted_features_count,
            modified_in_batch_count=modified_in_batch_count,
            unchanged_persisted_count=unchanged_persisted_count,
            missing_from_database_count=missing_from_db_count,
            missing_from_database_sample=missing_from_db_sample,
            total_features=total_features,
            category_counts=category_counts,
            osm_type_counts=osm_type_counts,
            geometry_type_counts=geom_type_counts,
            missing_geometry_count=missing_geom_count,
            missing_geometry_sample=ordinary_missing_sample,
            invalid_geometry_count=invalid_geom_count,
            invalid_geometries=invalid_geometries,
            member_backed_relations_count=member_backed_relations_count,
            member_backed_relations_details=member_backed_relations_details,
            empty_relations_count=empty_relations_count,
            unresolved_relation_members_count=unresolved_relation_members_count,
            unnamed_count=unnamed_count,
            unnamed_by_category=unnamed_by_category,
            unnamed_sample=unnamed_sample,
            duplicate_identity_count=duplicate_identity_count,
            duplicate_identities=duplicate_identities,
            skipped_duplicates_count=skipped_duplicates_count,
            feature_class_counts=feature_class_counts,
            spatial_audit_available=spatial_audit_available,
            inside_count=inside_count,
            strictly_within_count=strictly_within_count,
            boundary_intersecting_count=boundary_intersecting_count,
            outside_count=outside_count,
            outside_sample=outside_sample,
            suspicious_tags_count=suspicious_tags_count,
            suspicious_tags_sample=suspicious_tags_sample,
            skipped_elements_from_metadata=skipped_list,
            raw_payload_file_exists=raw_payload_file_exists,
            raw_payload_file_size=raw_payload_file_size,
            calculated_payload_sha256=calculated_payload_sha256,
            raw_payload_sha256_match=raw_payload_sha256_match,
            verdict_status=verdict_status,
            verdict_summary=verdict_summary,
            verdict_issues=verdict_issues,
            verdict_advisories=verdict_advisories,
        )

    def _assess_study_area_envelope(
        self, study_area: StudyArea | None, batch: ImportBatch
    ) -> tuple[bool, str | None]:
        """Determine whether the study area is a temporary query bounding box."""
        if not study_area:
            return False, None

        batch_meta = batch.metadata or {}
        area_meta = study_area.metadata or {}

        if area_meta.get("is_query_bbox") or area_meta.get("is_pilot_window"):
            return (
                True,
                "StudyArea is a rectangular query envelope / pilot window, not an official "
                "administrative boundary. 100% spatial alignment confirms query bounds execution only.",
            )

        name_lower = (study_area.name or "").lower()
        slug_lower = (study_area.slug or "").lower()
        if (
            "pilot" in name_lower
            or "window" in name_lower
            or "bbox" in name_lower
            or "pilot" in slug_lower
            or "window" in slug_lower
        ):
            return (
                True,
                "StudyArea is a temporary rectangular query window. 100% spatial intersection "
                "proves the Overpass bounding box query executed correctly, but does NOT confirm "
                "facilities fall within official municipal boundaries.",
            )

        bbox = batch_meta.get("bbox")
        if (
            bbox
            and len(bbox) == 4
            and study_area.boundary
            and study_area.boundary.num_geom == 1
        ):
            poly = study_area.boundary[0]
            if len(poly.exterior_ring) == 5:
                return (
                    True,
                    "StudyArea geometry is a 4-corner bounding rectangle matching the Overpass query window. "
                    "Spatial intersection demonstrates query filter adherence rather than official administrative boundaries.",
                )

        return False, None

    def _resolve_study_area(
        self, batch: ImportBatch
    ) -> tuple[StudyArea | None, str | None]:
        """Resolve associated StudyArea by foreign key or batch metadata."""
        sa = StudyArea.objects.filter(source_batch=batch).first()
        if sa:
            return sa, "foreign_key"

        meta = batch.metadata or {}
        sa_id = meta.get("study_area_id")
        if sa_id:
            sa = StudyArea.objects.filter(pk=sa_id).first()
            if sa:
                return sa, "metadata.study_area_id"

        sa_slug = meta.get("study_area_slug")
        if sa_slug:
            sa = StudyArea.objects.filter(slug=sa_slug).first()
            if sa:
                return sa, "metadata.study_area_slug"

        return None, None

    def _audit_suspicious_tags(
        self, features: models.QuerySet[OSMFeature]
    ) -> tuple[list[dict[str, Any]], int]:
        """
        Scan features for lifecycle, placeholder, or unusual tags.
        Streams records via .values() and .iterator() without loading
        model instances or deserializing geometry into memory.
        """
        sample: list[dict[str, Any]] = []
        total_suspicious = 0

        qs = features.values(
            "osm_type", "osm_id", "name", "category", "feature_class", "tags"
        )

        for feat in qs.iterator(chunk_size=1000):
            is_suspicious = False
            tags = feat.get("tags") or {}
            issues: list[str] = []

            if feat["category"] == OSMFeature.Category.OTHER:
                is_suspicious = True
                issues.append("categorized_as_other")

            if tags.get("amenity") == "park":
                is_suspicious = True
                issues.append("deprecated_tag:amenity=park")

            if tags.get("access") in ("private", "no"):
                is_suspicious = True
                issues.append(f"restricted_access:{tags.get('access')}")

            for k, v in tags.items():
                k_lower = k.lower()
                if (
                    k_lower in self.SUSPICIOUS_EXACT_KEYS
                    or k_lower.startswith(self.SUSPICIOUS_KEY_PREFIXES)
                ):
                    is_suspicious = True
                    issues.append(f"{k}={v}")

            if is_suspicious:
                total_suspicious += 1
                if len(sample) < 15:
                    sample.append(
                        {
                            "osm_type": feat["osm_type"],
                            "osm_id": feat["osm_id"],
                            "name": feat["name"] or "<unnamed>",
                            "category": feat["category"],
                            "feature_class": feat["feature_class"],
                            "issues": issues,
                        }
                    )

        return sample, total_suspicious

    def _determine_verdict(
        self,
        *,
        batch: ImportBatch,
        invalid_geom_count: int,
        missing_geom_count: int,
        empty_relations_count: int = 0,
        unusable_relations_count: int = 0,
        member_backed_relations_count: int = 0,
        unresolved_relation_members_count: int = 0,
        duplicate_identity_count: int,
        raw_payload_sha256_match: bool | None,
        raw_payload_file_exists: bool,
        outside_count: int,
        unnamed_count: int,
        skipped_count: int,
        missing_from_db_count: int,
        suspicious_tags_count: int,
        is_query_bbox: bool,
        audit_scope: str,
    ) -> tuple[str, str, list[str], list[str]]:
        """Determine overall verdict status, summary, issues, and advisories."""
        issues: list[str] = []
        advisories: list[str] = []

        # Hard failure conditions
        if batch.status == ImportBatch.Status.FAILED:
            issues.append(f"ImportBatch marked as FAILED: {batch.error_message}")
        if invalid_geom_count > 0:
            issues.append(f"{invalid_geom_count} invalid geometry(ies) detected")
        if missing_geom_count > 0:
            issues.append(f"{missing_geom_count} ordinary feature(s) missing geometry entirely")
        if empty_relations_count > 0:
            issues.append(f"{empty_relations_count} logical relation(s) missing member records")
        if unusable_relations_count > 0:
            issues.append(f"{unusable_relations_count} logical relation(s) have 0 usable member geometries")
        if duplicate_identity_count > 0:
            issues.append(
                f"{duplicate_identity_count} duplicate OSM element identities in database"
            )
        if raw_payload_sha256_match is False:
            issues.append("Raw payload SHA-256 checksum MISMATCH (possible payload tampering)")
        if missing_from_db_count > 0:
            issues.append(
                f"{missing_from_db_count} payload element(s) missing from database and not marked skipped"
            )

        # Advisory conditions
        if member_backed_relations_count > 0:
            advisories.append(
                f"{member_backed_relations_count} logical relation parent(s) audited via persisted member records"
            )
        if unresolved_relation_members_count > 0:
            advisories.append(
                f"{unresolved_relation_members_count} relation member reference(s) unresolved to database features"
            )
        if not raw_payload_file_exists and batch.raw_payload_path:
            advisories.append("Raw payload file missing from disk")
        if audit_scope == "source_batch_records_only":
            advisories.append(
                "Audit evaluated source_batch foreign key records only (raw payload missing/unreadable)"
            )
        if outside_count > 0:
            advisories.append(f"{outside_count} feature(s) fall outside target study area")
        if unnamed_count > 0:
            advisories.append(f"{unnamed_count} unnamed feature(s)")
        if skipped_count > 0:
            advisories.append(f"{skipped_count} element(s) skipped during import")
        if suspicious_tags_count > 0:
            advisories.append(
                f"{suspicious_tags_count} feature(s) with lifecycle/suspicious tags"
            )
        if is_query_bbox:
            advisories.append(
                "Spatial alignment evaluated against rectangular query window, not administrative boundary"
            )
        if batch.status == ImportBatch.Status.PARTIAL:
            advisories.append("Import status is PARTIAL")

        if issues:
            status = "FAIL"
            summary = f"Issues detected: {'; '.join(issues)}"
        elif advisories:
            status = "PASS_WITH_ADVISORIES"
            summary = f"Completed with advisories: {'; '.join(advisories)}"
        else:
            status = "PASS"
            summary = "Clean import (0 issues, all quality checks passed)"

        return status, summary, issues, advisories
