"""Booking responses tell the customer whether they have already reviewed the job."""

import pytest

from app.db.models.booking import BookingStatus
from app.db.models.review import Review
from app.db.models.user import UserType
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
        confirmed=True,
    )
    db.commit()
    return artisan, customer, booking


def _add_review(db, artisan, customer, booking, *, flagged=False):
    db.add(
        Review(
            booking_id=booking.id,
            customer_id=customer.id,
            artisan_id=artisan.id,
            rating=4,
            is_flagged=flagged,
        )
    )
    db.commit()


def _listed(client, user):
    r = client.get("/api/v1/bookings", headers=auth(user))
    assert r.status_code == 200
    (booking,) = r.json()["bookings"]
    return booking


def _fetched(client, user, booking):
    r = client.get(f"/api/v1/bookings/{booking.id}", headers=auth(user))
    assert r.status_code == 200
    return r.json()


def test_an_unreviewed_job_is_not_marked_reviewed(client, completed):
    _, customer, booking = completed

    assert _listed(client, customer)["has_review"] is False
    assert _fetched(client, customer, booking)["has_review"] is False


def test_the_customer_sees_their_review_on_the_booking(client, completed):
    _, customer, booking = completed

    r = client.post(
        "/api/v1/reviews", json={"booking_id": booking.id, "rating": 5}, headers=auth(customer)
    )
    assert r.status_code == 201

    assert _listed(client, customer)["has_review"] is True
    assert _fetched(client, customer, booking)["has_review"] is True


def test_a_hidden_review_still_counts_for_its_author(client, db, completed):
    artisan, customer, booking = completed
    _add_review(db, artisan, customer, booking, flagged=True)

    assert _listed(client, customer)["has_review"] is True


def test_the_artisan_is_never_told(client, db, completed):
    artisan, customer, booking = completed
    _add_review(db, artisan, customer, booking, flagged=True)

    assert _listed(client, artisan)["has_review"] is False
    assert _fetched(client, artisan, booking)["has_review"] is False


def test_confirming_again_reports_the_existing_review(client, db, completed):
    artisan, customer, booking = completed
    _add_review(db, artisan, customer, booking)

    r = client.patch(f"/api/v1/bookings/{booking.id}/confirm-completion", headers=auth(customer))

    assert r.status_code == 200
    assert r.json()["has_review"] is True
