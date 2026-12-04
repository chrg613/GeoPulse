"""Service for creating and managing StudyAreas with duplicate detection and provenance."""

from __future__ import annotations

import re
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon
from django.db import transaction
from django.utils.text import slugify

from apps.geography.locations.validators import (
    BoundaryValidationError,
    validate_boundary_geometry,
)
from apps.geography.models import StudyArea

User = get_user_model()


class DuplicateStudyAreaError(Exception):
    """Raised when a candidate StudyArea overlaps identically with an existing one."""

    def __init__(self, message: str, existing_study_area: StudyArea | None = None) -> None:
        super().__init__(message)
        self.existing_study_area = existing_study_area
        self.existing_slug = existing_study_area.slug if existing_study_area else None


def generate_unique_slug(name: str, instance_id: int | None = None) -> str:
    """Generate a deterministic, unique slug for a StudyArea."""
    base_slug = slugify(name) or "study-area"
    base_slug = re.sub(r"-+", "-", base_slug).strip("-")[:160]

    slug = base_slug
    counter = 1
    qs = StudyArea.objects.all()
    if instance_id:
        qs = qs.exclude(pk=instance_id)

    while qs.filter(slug=slug).exists():
        counter += 1
        slug = f"{base_slug}-{counter}"
    return slug


def check_for_duplicates(
    boundary: MultiPolygon,
    boundary_source_ref: str = "",
    name: str = "",
    overlap_threshold: float = 0.98,
    exclude_id: int | None = None,
) -> StudyArea | None:
    """Check if a matching StudyArea already exists by source reference or spatial overlap.

    Returns the existing StudyArea if a duplicate is found, else None.
    """
    qs = StudyArea.objects.all()
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)

    # Check 1: Canonical source reference identity (e.g. osm:relation:12345 or upload:hash)
    if boundary_source_ref:
        ref_match = qs.filter(boundary_source_ref=boundary_source_ref).first()
        if ref_match:
            return ref_match

    # Check 2: Spatial Jaccard overlap (Intersection over Union >= threshold)
    intersecting_candidates = qs.filter(boundary__intersects=boundary)
    for candidate in intersecting_candidates:
        try:
            inter = candidate.boundary.intersection(boundary)
            union = candidate.boundary.union(boundary)
            if union.area > 0:
                iou = inter.area / union.area
                if iou >= overlap_threshold:
                    return candidate
        except Exception:
            continue

    return None


@transaction.atomic
def create_study_area(
    name: str,
    boundary_input: Any,
    user: Any = None,
    boundary_kind: str = StudyArea.BoundaryKind.ADMINISTRATIVE,
    boundary_source_ref: str = "",
    city: str = "",
    state: str = "",
    country_code: str = "IN",
    metadata: dict[str, Any] | None = None,
    allow_duplicate: bool = False,
    slug: str | None = None,
) -> tuple[StudyArea, dict[str, Any]]:
    """Validate boundary, check duplicates, and create a new StudyArea."""
    if not name or not name.strip():
        raise BoundaryValidationError("StudyArea name cannot be empty.")

    name = name.strip()
    valid_boundary, validation_meta = validate_boundary_geometry(boundary_input)

    duplicate = check_for_duplicates(
        boundary=valid_boundary,
        boundary_source_ref=boundary_source_ref.strip(),
        name=name,
    )
    if duplicate and not allow_duplicate:
        raise DuplicateStudyAreaError(
            f"A StudyArea with matching identity or boundary already exists: '{duplicate.name}' ({duplicate.slug}).",
            existing_study_area=duplicate,
        )

    assigned_slug = slug if slug else generate_unique_slug(name)
    owner = user if (user and getattr(user, "is_authenticated", False)) else None

    meta = metadata or {}
    meta["boundary_validation"] = validation_meta

    study_area = StudyArea.objects.create(
        name=name,
        slug=assigned_slug,
        city=city.strip() or "Noida",
        state=state.strip() or "Uttar Pradesh",
        country_code=country_code.strip() or "IN",
        boundary=valid_boundary,
        owner=owner,
        status=StudyArea.Status.CREATED,
        boundary_kind=boundary_kind,
        boundary_source_ref=boundary_source_ref.strip(),
        area_km2=validation_meta.get("area_km2", 0.0),
        metadata=meta,
    )

    return study_area, validation_meta
