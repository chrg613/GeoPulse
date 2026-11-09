"""Constants and configuration defaults for OSM Overpass ingestion."""

from typing import Final

# Overpass API defaults
DEFAULT_OVERPASS_ENDPOINT: Final[str] = "https://overpass-api.de/api/interpreter"
DEFAULT_USER_AGENT: Final[str] = (
    "GeoPulse/0.1 (urban accessibility analyzer; research project)"
)
DEFAULT_TIMEOUT_SECONDS: Final[float] = 60.0
DEFAULT_MAX_RETRIES: Final[int] = 3
DEFAULT_BACKOFF_FACTOR: Final[float] = 2.0
DEFAULT_MAX_RESPONSE_BYTES: Final[int] = 50 * 1024 * 1024  # 50 MiB

# Default attribution string required for OpenStreetMap derived data
DEFAULT_ATTRIBUTION: Final[str] = "© OpenStreetMap contributors"

# Documented OSM tag categories and their query patterns.
# Used to construct deterministic Overpass QL union queries.
# Syntax follows Overpass QL regular expressions or exact matches.
TAG_QUERY_SPECS: Final[tuple[tuple[str, str, str], ...]] = (
    # (element_selector, tag_key, regex_or_value)
    # 1. Parks, recreation, and sports
    (
        "nwr",
        "leisure",
        "^(park|garden|nature_reserve|playground|recreation_ground|pitch|sports_centre|fitness_station)$",
    ),
    ("nwr", "landuse", "^(recreation_ground|village_green)$"),
    # 2. Education
    ("nwr", "amenity", "^(school|college|university|kindergarten)$"),
    # 3. Healthcare and diagnostics
    ("nwr", "amenity", "^(hospital|clinic|doctors|pharmacy|dentist|laboratory)$"),
    ("nwr", "healthcare", ".*"),
    ("nwr", "shop", "chemist"),
    # 4. Public transport
    ("nwr", "highway", "bus_stop"),
    (
        "nwr",
        "public_transport",
        "^(station|stop_position|platform|stop_area|stop_area_group)$",
    ),
    ("relation", "type", "public_transport"),
    ("nwr", "railway", "^(station|subway_entrance|halt|tram_stop)$"),
    ("nwr", "amenity", "^(bus_station|ferry_terminal)$"),
    # 5. Civic and community
    (
        "nwr",
        "amenity",
        "^(community_centre|library|post_office|police|fire_station|townhall|courthouse|social_facility)$",
    ),
    ("nwr", "office", "government"),
)

# Tags that define an area when present on a closed way in OSM.
# If a closed way has one of these tags (and not area=no), it represents a polygon.
# Based on official OpenStreetMap wiki 'Overpass QL' and 'Map Features' rules.
AREA_IMPLYING_KEYS: Final[frozenset[str]] = frozenset(
    {
        "amenity",
        "building",
        "leisure",
        "landuse",
        "healthcare",
        "boundary",
        "historic",
        "place",
        "tourism",
        "shop",
        "office",
    }
)

# Keys that are primarily linear in OSM, even when the way forms a closed loop
# (e.g., a roundabout or a barrier fence), unless explicitly tagged with area=yes.
LINEAR_KEYS_BY_DEFAULT: Final[frozenset[str]] = frozenset(
    {
        "highway",
        "barrier",
        "railway",
        "waterway",
        "aerialway",
        "man_made",
        "power",
    }
)
