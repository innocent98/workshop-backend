"""
Run the real app for the payment-confirmation / review-request capture walk (scratch DB, fake data).
No stand-ins: run a real Celery worker against the same Redis beside it, so the in-app
notification rows are written by the real task:

    celery -A app.celery_app worker --pool=solo
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import uvicorn  # noqa: E402

from app.main import app  # noqa: E402

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8017, log_level="warning")
