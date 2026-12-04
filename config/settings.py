import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Auto-detect bundled GDAL and GEOS libraries from rasterio / shapely on macOS
if "GDAL_LIBRARY_PATH" not in os.environ:
    try:
        import rasterio
        rasterio_dylibs = Path(rasterio.__file__).parent / ".dylibs"
        for candidate in rasterio_dylibs.glob("libgdal*.dylib"):
            os.environ["GDAL_LIBRARY_PATH"] = str(candidate)
            GDAL_LIBRARY_PATH = str(candidate)
            break
    except Exception:
        pass

if "GEOS_LIBRARY_PATH" not in os.environ:
    try:
        import shapely
        shapely_dylibs = Path(shapely.__file__).parent / ".dylibs"
        for candidate in shapely_dylibs.glob("libgeos_c*.dylib"):
            os.environ["GEOS_LIBRARY_PATH"] = str(candidate)
            GEOS_LIBRARY_PATH = str(candidate)
            break
    except Exception:
        pass

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "unsafe-local-development-key")
DEBUG = os.getenv("DJANGO_DEBUG", "0").lower() in {"1", "true", "yes"}
ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    if host.strip()
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.gis",
    "apps.core",
    "apps.geography",
    "apps.accessibility",
    "apps.reports",
    "django.contrib.postgres",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.accessibility.context_processors.study_area_context",
            ],
        },
    }
]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.contrib.gis.db.backends.postgis",
        "NAME": os.getenv("POSTGRES_DB", "geopulse"),
        "USER": os.getenv("POSTGRES_USER", "geopulse"),
        "PASSWORD": os.getenv("POSTGRES_PASSWORD", "geopulse-local-password"),
        "HOST": os.getenv("POSTGRES_HOST", "localhost"),
        "PORT": os.getenv("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 60,
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# Routing (Valhalla)
# ---------------------------------------------------------------------------
# Base URL for the Valhalla pedestrian routing service.
# Override with the VALHALLA_BASE_URL environment variable in production or
# when running docker compose --profile routing up -d valhalla.
# Leave blank to use the default (http://localhost:8002).
VALHALLA_BASE_URL = os.getenv("VALHALLA_BASE_URL", "http://localhost:8002")

# ---------------------------------------------------------------------------
# Authentication (Phase 2E)
# ---------------------------------------------------------------------------
LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/workspace/"
LOGOUT_REDIRECT_URL = "/"

# ---------------------------------------------------------------------------
# Celery (Phase 2E)
# ---------------------------------------------------------------------------
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_ACKS_LATE = True  # re-queue on worker crash
CELERY_WORKER_PREFETCH_MULTIPLIER = 1  # one task at a time per worker

# ---------------------------------------------------------------------------
# Reports (Phase 2E)
# ---------------------------------------------------------------------------
# Absolute path to the directory where generated PDF files are stored.
# Must be outside the Git repository.  Created automatically on first use.
GEOPULSE_REPORTS_DIR = os.getenv("GEOPULSE_REPORTS_DIR", str(BASE_DIR / "data" / "reports"))

# Username of the shared demo admin account.  Existing demo AnalysisRun
# records (owner=null) are readable by all authenticated users.
GEOPULSE_DEMO_ADMIN = os.getenv("GEOPULSE_DEMO_ADMIN", "demo_admin")

# ---------------------------------------------------------------------------
# Phase 2F: Multi-Region Platform & Geocoding Configuration
# ---------------------------------------------------------------------------
GEOPULSE_GEOCODER_PROVIDER = os.getenv("GEOPULSE_GEOCODER_PROVIDER", "photon")
PHOTON_BASE_URL = os.getenv("PHOTON_BASE_URL", "https://photon.komoot.io")
PHOTON_TIMEOUT_SECONDS = float(os.getenv("PHOTON_TIMEOUT_SECONDS", "5.0"))
OVERPASS_BOUNDARY_URL = os.getenv("OVERPASS_BOUNDARY_URL", "https://overpass-api.de/api/interpreter")
OVERPASS_TIMEOUT_SECONDS = float(os.getenv("OVERPASS_TIMEOUT_SECONDS", "15.0"))

# Maximum allowable StudyArea area in km² (prevents accidental continental requests)
STUDY_AREA_MAX_AREA_KM2 = float(os.getenv("STUDY_AREA_MAX_AREA_KM2", "2500.0"))
STUDY_AREA_MAX_VERTICES = int(os.getenv("STUDY_AREA_MAX_VERTICES", "50000"))

# ---------------------------------------------------------------------------
# CARTO Basemaps (Leaflet tile layers)
# ---------------------------------------------------------------------------
CARTO_API_KEY = os.getenv("CARTO_API_KEY", "")


