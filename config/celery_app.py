"""Celery application for GeoPulse background task processing (Phase 2E).

Broker and backend are configured via environment variables:
  CELERY_BROKER_URL   (default: redis://localhost:6379/0)
  CELERY_RESULT_BACKEND (default: redis://localhost:6379/0)

Workers are started with:
  celery -A config.celery_app worker --loglevel=info -Q reports,default

Design decisions
----------------
* We do NOT put large raster/GeoJSON payloads into Redis.  Tasks receive only
  Django model PKs and pass them to the ORM.
* All tasks must be idempotent: re-queuing a report that is already 'running'
  is a no-op (the task checks the DB status before doing work).
* Graceful degradation: if Redis/Celery is unavailable, the web process
  falls back to synchronous execution for small pilot jobs (≤ 500 cells) and
  returns a clear error for larger ones.  It never silently hangs a request.
"""

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("geopulse")

# Read config from Django settings, namespace CELERY_
app.config_from_object("django.conf:settings", namespace="CELERY")

# Auto-discover tasks in installed apps
app.autodiscover_tasks()
