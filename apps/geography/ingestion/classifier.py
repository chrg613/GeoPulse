"""Deterministic tag normalization and facility classification."""

from typing import Any

from apps.geography.models import OSMFeature


class AccessLevel:
    """Standardized access level interpretations for OSM features."""

    PUBLIC = "public"
    PERMISSIVE = "permissive"
    PRIVATE = "private"
    CUSTOMERS = "customers"
    RESTRICTED = "restricted"
    UNSPECIFIED = "unspecified"


def interpret_access(tags: dict[str, Any]) -> str:
    """Interpret access restrictions from OSM tags without data loss.

    Distinguishes:
    - 'public': explicit access=yes or access=public.
    - 'permissive': access=permissive (public access granted by owner's permission,
                    revocable; distinctly NOT equivalent to private).
    - 'private': access=private or access=no (prohibited to general public).
    - 'customers': access=customers (patrons only).
    - 'restricted': access in {destination, delivery, permit, emergency, forestry, agricultural}.
    - 'unspecified': when no access tag is present (avoids unverified assumptions).
    """
    if not isinstance(tags, dict):
        return AccessLevel.UNSPECIFIED

    access = str(tags.get("access", "")).strip().lower()
    if not access:
        return AccessLevel.UNSPECIFIED

    if access in {"yes", "public"}:
        return AccessLevel.PUBLIC
    if access == "permissive":
        return AccessLevel.PERMISSIVE
    if access in {"private", "no"}:
        return AccessLevel.PRIVATE
    if access == "customers":
        return AccessLevel.CUSTOMERS
    if access in {
        "destination",
        "delivery",
        "permit",
        "emergency",
        "forestry",
        "agricultural",
    }:
        return AccessLevel.RESTRICTED

    return access[:20]


def extract_feature_name(tags: dict[str, Any]) -> str:
    """Extract a human-readable name from OSM tags.

    Checks 'name', then 'name:en', falling back to empty string.
    Truncates to 240 chars to match OSMFeature.name model definition.
    """
    if not isinstance(tags, dict):
        return ""
    name = tags.get("name") or tags.get("name:en") or ""
    return str(name)[:240].strip()


def classify_tags(tags: dict[str, Any]) -> tuple[str, str]:
    """Classify OSM tags into an OSMFeature.Category and feature_class string.

    Classification order is deterministic with explicit precedence to resolve
    overlapping tags (e.g. a school building or hospital with green space).

    Precedence order:
        1. Healthcare
        2. Education
        3. Civic
        4. Transit
        5. Parks
        6. Other (fallback; never discard features)

    Returns:
        tuple[str, str]: (category_choice, feature_class)
    """
    if not isinstance(tags, dict):
        return OSMFeature.Category.OTHER, "unknown"

    amenity = str(tags.get("amenity", "")).strip().lower()
    leisure = str(tags.get("leisure", "")).strip().lower()
    healthcare = str(tags.get("healthcare", "")).strip().lower()
    highway = str(tags.get("highway", "")).strip().lower()
    public_transport = str(tags.get("public_transport", "")).strip().lower()
    railway = str(tags.get("railway", "")).strip().lower()
    office = str(tags.get("office", "")).strip().lower()
    landuse = str(tags.get("landuse", "")).strip().lower()
    shop = str(tags.get("shop", "")).strip().lower()

    # 1. Healthcare and diagnostics
    if amenity in {
        "hospital",
        "clinic",
        "doctors",
        "pharmacy",
        "dentist",
        "laboratory",
    }:
        return OSMFeature.Category.HEALTHCARE, f"amenity={amenity}"[:40]
    if healthcare and healthcare != "no":
        return OSMFeature.Category.HEALTHCARE, f"healthcare={healthcare}"[:40]
    if shop == "chemist":
        # Keep shop=chemist distinct from amenity=pharmacy; check dispensing capability if present
        dispensing = str(tags.get("dispensing", "")).strip().lower()
        if dispensing == "yes":
            return OSMFeature.Category.HEALTHCARE, "shop=chemist;dispensing=yes"
        return OSMFeature.Category.HEALTHCARE, "shop=chemist"

    # 2. Education
    if amenity in {"school", "college", "university", "kindergarten"}:
        return OSMFeature.Category.EDUCATION, f"amenity={amenity}"[:40]

    # 3. Civic and community
    if amenity == "post_office":
        po_type = str(tags.get("post_office", "")).strip().lower()
        if po_type == "post_partner":
            # Distinguish franchise/courier partner desks from full-service post offices
            return OSMFeature.Category.CIVIC, "post_office=post_partner"
        return OSMFeature.Category.CIVIC, "amenity=post_office"

    if amenity in {
        "community_centre",
        "library",
        "police",
        "fire_station",
        "townhall",
        "courthouse",
        "social_facility",
    }:
        return OSMFeature.Category.CIVIC, f"amenity={amenity}"[:40]
    if office == "government":
        return OSMFeature.Category.CIVIC, "office=government"

    # 4. Public transport
    if highway == "bus_stop":
        return OSMFeature.Category.TRANSIT, "highway=bus_stop"
    if public_transport in {
        "station",
        "stop_position",
        "platform",
        "stop_area",
        "stop_area_group",
    }:
        return (
            OSMFeature.Category.TRANSIT,
            f"public_transport={public_transport}"[:40],
        )
    rel_type = str(tags.get("type", "")).strip().lower()
    if rel_type == "public_transport":
        return OSMFeature.Category.TRANSIT, "type=public_transport"
    if railway in {"station", "subway_entrance", "halt", "tram_stop"}:
        return OSMFeature.Category.TRANSIT, f"railway={railway}"[:40]
    if amenity in {"bus_station", "ferry_terminal"}:
        return OSMFeature.Category.TRANSIT, f"amenity={amenity}"[:40]

    # 5. Parks, recreation, and sports
    if leisure in {
        "park",
        "garden",
        "nature_reserve",
        "playground",
        "recreation_ground",
        "pitch",
        "sports_centre",
        "fitness_station",
    }:
        return OSMFeature.Category.PARKS, f"leisure={leisure}"[:40]
    if landuse in {"recreation_ground", "village_green"}:
        return OSMFeature.Category.PARKS, f"landuse={landuse}"[:40]

    # 6. Fallback: Other
    # Determine the most meaningful distinguishing key for feature_class
    for key in ("amenity", "leisure", "building", "shop", "office", "landuse"):
        val = str(tags.get(key, "")).strip().lower()
        if val and val != "no":
            return OSMFeature.Category.OTHER, f"{key}={val}"[:40]

    return OSMFeature.Category.OTHER, "other"
