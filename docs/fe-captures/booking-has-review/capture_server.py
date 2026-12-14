"""The real app, with Celery tasks run inline so notifications are stored without a worker.

Run from the repo root against a scratch database migrated with ``alembic upgrade head``:

    FCM_ENABLED=false python docs/fe-captures/booking-has-review/capture_server.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import uvicorn  # noqa: E402

from app.celery_app import celery_app  # noqa: E402
from app.main import app  # noqa: E402

celery_app.conf.task_always_eager = True

uvicorn.run(app, host="127.0.0.1", port=8463)
