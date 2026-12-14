"""Fire-and-forget push notification helper shared by services and endpoints."""

from typing import Optional

from sqlalchemy.orm import Session

from app.core.logger import logger
from app.db.models.review import Review
from app.tasks.notification_tasks import send_push_notification


def notify_user(user_id, title: str, body: str, data: Optional[dict] = None) -> None:
    """Queue a push notification. Never raises: notifications must not break money flows."""
    try:
        send_push_notification.delay(
            user_id=str(user_id),
            title=title,
            body=body,
            data=data or {},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Could not queue notification for user {user_id}: {exc}")


def request_review(db: Session, booking_id: int, customer_id) -> None:
    """Ask the customer to review a job. Call only after its confirmation is committed: a failure
    here is logged and the session rolled back. Never raises."""
    try:
        if db.query(Review.id).filter(Review.booking_id == booking_id).first():
            return
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning(f"Could not check for a review of booking {booking_id}: {exc}")
        return
    notify_user(
        customer_id,
        "How did your job go?",
        "Rate your artisan to help other customers choose.",
        {"booking_id": str(booking_id), "event": "review_request"},
    )
