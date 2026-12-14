"""The customer is asked once to review a job when the client confirms its completion."""

from types import SimpleNamespace

import pytest
from sqlalchemy import literal_column

from app.db.models.booking import BookingStatus
from app.db.models.review import Review
from app.db.models.user import UserType
from app.services import notify
from tests.admin.conftest import auth
from tests.factories import make_booking, make_service, make_user


@pytest.fixture
def completed(db):
    artisan = make_user(db, UserType.ARTISAN)
    customer = make_user(db, UserType.CLIENT)
    booking = make_booking(
        db,
        artisan,
        customer,
        make_service(db),
        status=BookingStatus.COMPLETED,
        deadline_hours=24,
    )
    db.commit()
    return artisan, customer, booking


def _confirm(client, customer, booking):
    return client.patch(f"/api/v1/bookings/{booking.id}/confirm-completion", headers=auth(customer))


def _requests(notifications):
    return [n for n in notifications if n["data"]["event"] == "review_request"]


def test_confirming_completion_asks_the_customer_for_a_review(client, completed, notifications):
    _, customer, booking = completed

    assert _confirm(client, customer, booking).status_code == 200

    (request,) = _requests(notifications)
    assert request["user_id"] == str(customer.id)
    assert request["data"] == {"booking_id": str(booking.id), "event": "review_request"}


def test_confirming_again_does_not_ask_twice(client, completed, notifications):
    _, customer, booking = completed

    assert _confirm(client, customer, booking).status_code == 200
    assert _confirm(client, customer, booking).status_code == 200

    assert len(_requests(notifications)) == 1


def test_an_already_reviewed_booking_is_not_asked_again(client, db, completed, notifications):
    artisan, customer, booking = completed
    db.add(Review(booking_id=booking.id, customer_id=customer.id, artisan_id=artisan.id, rating=5))
    db.commit()

    assert _confirm(client, customer, booking).status_code == 200

    assert _requests(notifications) == []


def test_a_send_failure_does_not_affect_the_confirmation(client, db, completed, monkeypatch):
    _, customer, booking = completed

    def broker_down(**kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(notify.send_push_notification, "delay", broker_down)

    r = _confirm(client, customer, booking)

    assert r.status_code == 200
    assert r.json()["completion_confirmed_by_client_at"] is not None
    db.refresh(booking)
    assert booking.completion_confirmed_by_client_at is not None


def test_a_failed_review_lookup_does_not_affect_the_confirmation(
    client, db, completed, monkeypatch, notifications
):
    _, customer, booking = completed
    # A real database error, so the session is left needing a rollback.
    monkeypatch.setattr(
        notify,
        "Review",
        SimpleNamespace(id=literal_column("no_such_column"), booking_id=literal_column("1")),
    )

    r = _confirm(client, customer, booking)

    assert r.status_code == 200
    assert r.json()["completion_confirmed_by_client_at"] is not None
    assert _requests(notifications) == []
