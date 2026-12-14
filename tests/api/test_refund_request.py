"""A customer asks for a refund on a paid job: the booking goes into the dispute queue, nothing
can start, complete, confirm or pay it out while it is open, and both admin resolutions work."""

import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.db.models.booking import Booking, BookingStatus
from app.db.models.booking_progress_log import BookingProgressLog
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.user import UserType
from app.db.session import get_db
from app.main import app
from app.services.account_deletion import find_blockers
from app.services.paystack import PaystackService
from app.services.withdrawal_service import available_balance
from app.tasks.booking_tasks import auto_confirm_due_bookings
from tests.admin.conftest import auth, make_booking, make_user
from tests.conftest import TestingSessionLocal
from tests.factories import make_service

BASE = "/api/v1/bookings"
ADMIN = "/api/v1/admin"
REASON = "The artisan never turned up and is not answering"


@pytest.fixture()
def service(db):
    s = make_service(db)
    db.commit()
    return s


@pytest.fixture()
def admin_h(db):
    return auth(make_user(db, is_admin=True))


def setup(db, service, status=BookingStatus.PAID, payment_status=PaymentStatus.SUCCESS):
    customer = make_user(db, user_type=UserType.CLIENT)
    artisan = make_user(db, user_type=UserType.ARTISAN)
    booking = make_booking(
        db,
        service,
        customer,
        artisan,
        status=status,
        payment_status=payment_status,
        disputed=False,
    )
    return customer, artisan, booking


def request_refund(client, user, booking_id, reason=REASON):
    return client.patch(
        f"{BASE}/{booking_id}/request-refund", headers=auth(user), json={"reason": reason}
    )


def fresh(db, booking_id):
    db.expire_all()
    return db.get(Booking, booking_id)


# ------------------------------------------------------------------ requesting


@pytest.mark.parametrize("status", [BookingStatus.PAID, BookingStatus.IN_PROGRESS])
def test_request_opens_a_dispute_and_tells_both_parties(client, db, service, notifications, status):
    customer, artisan, booking = setup(db, service, status=status)

    resp = request_refund(client, customer, booking.id, reason=f"   {REASON}   ")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "disputed"
    assert body["dispute_type"] == "refund_request"
    assert body["completion_dispute_reason"] == REASON
    assert body["completion_disputed_at"] is not None
    assert body["completion_marked_by_artisan_at"] is None
    row = fresh(db, booking.id)
    assert row.status == BookingStatus.DISPUTED
    assert row.payment.status == PaymentStatus.SUCCESS
    assert [(p["user_id"], p["data"]["event"]) for p in notifications] == [
        (str(customer.id), "refund_request_received"),
        (str(artisan.id), "refund_requested"),
    ]


@pytest.mark.parametrize("reason", ["too short", "             ", "x" * 501])
def test_reason_is_required_and_bounded(client, db, service, notifications, reason):
    customer, _, booking = setup(db, service)

    assert request_refund(client, customer, booking.id, reason=reason).status_code == 422
    assert fresh(db, booking.id).status == BookingStatus.PAID
    assert notifications == []


@pytest.mark.parametrize(
    "status",
    [
        BookingStatus.PENDING,
        BookingStatus.ACCEPTED,
        BookingStatus.COMPLETED,
        BookingStatus.CANCELLED,
        BookingStatus.REJECTED,
    ],
)
def test_refused_outside_paid_and_in_progress(client, db, service, notifications, status):
    customer, _, booking = setup(db, service, status=status)

    resp = request_refund(client, customer, booking.id)

    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "refund_not_available"
    row = fresh(db, booking.id)
    assert row.status == status
    assert row.completion_disputed_at is None
    assert notifications == []


@pytest.mark.parametrize(
    "payment_status",
    [None, PaymentStatus.PENDING, PaymentStatus.REFUNDED, PaymentStatus.RELEASED],
)
def test_refused_when_no_payment_is_held(client, db, service, payment_status):
    customer, _, booking = setup(db, service, payment_status=payment_status)

    resp = request_refund(client, customer, booking.id)

    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "refund_not_available"
    assert fresh(db, booking.id).status == BookingStatus.PAID


def test_cannot_be_requested_twice(client, db, service, notifications):
    customer, _, booking = setup(db, service)
    first = request_refund(client, customer, booking.id)

    second = request_refund(client, customer, booking.id, reason="A different second reason")

    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "refund_already_requested"
    assert fresh(db, booking.id).completion_dispute_reason == REASON
    assert first.status_code == 200
    assert len(notifications) == 2


def test_only_the_bookings_customer_may_ask(client, db, service):
    _, artisan, booking = setup(db, service)
    stranger = make_user(db, user_type=UserType.CLIENT)

    assert request_refund(client, artisan, booking.id).status_code == 403
    assert request_refund(client, stranger, booking.id).status_code == 403
    assert request_refund(client, stranger, booking.id + 999).status_code == 404
    anonymous = client.patch(f"{BASE}/{booking.id}/request-refund", json={"reason": REASON})
    assert anonymous.status_code in (401, 403)
    assert fresh(db, booking.id).status == BookingStatus.PAID


def test_allowed_when_the_artisan_account_is_no_longer_active(client, db, service):
    customer, artisan, booking = setup(db, service)
    artisan.is_active = False
    db.commit()

    assert request_refund(client, customer, booking.id).status_code == 200


# ------------------------------------------------------- what an open request blocks


@pytest.mark.parametrize(
    "status,suffix,kwargs",
    [
        (BookingStatus.PAID, "/start", {}),
        (BookingStatus.IN_PROGRESS, "/complete", {"json": {}}),
        (
            BookingStatus.IN_PROGRESS,
            "/progress-logs",
            {"data": {"description": "Still working on it"}},
        ),
    ],
)
def test_artisan_cannot_move_the_job(client, db, service, status, suffix, kwargs):
    customer, artisan, booking = setup(db, service, status=status)
    db.add(BookingProgressLog(booking_id=booking.id, artisan_id=artisan.id, description="Began"))
    db.commit()
    request_refund(client, customer, booking.id)

    method = "post" if suffix == "/progress-logs" else "patch"
    resp = client.request(method, f"{BASE}/{booking.id}{suffix}", headers=auth(artisan), **kwargs)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "refund_under_review"
    assert fresh(db, booking.id).status == BookingStatus.DISPUTED


@pytest.mark.parametrize(
    "suffix,payload",
    [
        ("/confirm-completion", None),
        ("/dispute-completion", {"dispute_reason": "Another reason here"}),
        ("/cancel", {"cancellation_reason": "Changed my mind about it"}),
    ],
)
def test_customer_cannot_move_it_another_way(client, db, service, suffix, payload):
    customer, _, booking = setup(db, service, status=BookingStatus.IN_PROGRESS)
    request_refund(client, customer, booking.id)

    resp = client.patch(f"{BASE}/{booking.id}{suffix}", headers=auth(customer), json=payload)

    assert resp.status_code == 400, resp.text
    row = fresh(db, booking.id)
    assert row.status == BookingStatus.DISPUTED
    assert row.completion_dispute_reason == REASON
    assert row.completion_confirmed_by_client_at is None


def test_nothing_confirms_pays_out_reviews_or_deletes(client, db, service):
    customer, artisan, booking = setup(db, service, status=BookingStatus.IN_PROGRESS)
    request_refund(client, customer, booking.id)

    later = datetime.now(timezone.utc) + timedelta(days=30)
    assert auto_confirm_due_bookings(db, now=later) == 0
    assert available_balance(db, artisan.id) == Decimal("0")
    review = client.post(
        "/api/v1/reviews",
        headers=auth(customer),
        json={"booking_id": booking.id, "rating": 5},
    )
    assert review.status_code == 400
    for user in (customer, artisan):
        assert "active_bookings" in [b["code"] for b in find_blockers(db, user)]


# ---------------------------------------------------------------------- admin


def queue(client, admin_h):
    return client.get(f"{ADMIN}/disputes", headers=admin_h).json()["items"]


def resolve(client, admin_h, booking_id, resolution):
    return client.post(
        f"{ADMIN}/bookings/{booking_id}/resolve-dispute",
        headers=admin_h,
        json={"resolution": resolution, "note": "Checked with both sides"},
    )


def test_admin_queue_shows_reason_and_that_the_job_was_not_completed(client, db, service, admin_h):
    customer, artisan, booking = setup(db, service, status=BookingStatus.IN_PROGRESS)
    booking.started_at = datetime.now(timezone.utc)
    db.commit()
    request_refund(client, customer, booking.id)

    (item,) = queue(client, admin_h)

    assert item["booking_id"] == booking.id
    assert item["dispute_type"] == "refund_request"
    assert item["job_completed"] is False
    assert item["started_at"] is not None
    assert item["dispute_reason"] == REASON
    assert item["payment_status"] == "success"


def test_admin_queue_marks_a_completion_dispute_as_completed(client, db, service, admin_h):
    customer, artisan, booking = setup(db, service, status=BookingStatus.IN_PROGRESS)
    db.add(BookingProgressLog(booking_id=booking.id, artisan_id=artisan.id, description="Began"))
    db.commit()
    client.patch(f"{BASE}/{booking.id}/complete", headers=auth(artisan), json={})
    disputed = client.patch(
        f"{BASE}/{booking.id}/dispute-completion",
        headers=auth(customer),
        json={"dispute_reason": "The sink still leaks badly"},
    )
    assert disputed.json()["dispute_type"] == "completion_dispute"

    (item,) = queue(client, admin_h)

    assert item["dispute_type"] == "completion_dispute"
    assert item["job_completed"] is True
    again = request_refund(client, customer, booking.id)
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "refund_not_available"


def test_admin_release_pays_the_artisan_without_touching_paystack(
    client, db, service, admin_h, notifications, monkeypatch
):
    def no_paystack(*args, **kwargs):
        raise AssertionError("release must not call Paystack")

    monkeypatch.setattr(PaystackService, "refund", staticmethod(no_paystack))
    customer, artisan, booking = setup(db, service)
    request_refund(client, customer, booking.id)
    notifications.clear()

    resp = resolve(client, admin_h, booking.id, "release_to_artisan")

    assert resp.status_code == 200, resp.text
    assert resp.json()["booking_status"] == "completed"
    row = fresh(db, booking.id)
    assert row.completed_at is None
    assert row.completion_marked_by_artisan_at is None
    assert row.completion_disputed_at is None
    assert available_balance(db, artisan.id) == Decimal("7200.00")
    assert queue(client, admin_h) == []
    by_user = {p["user_id"]: p for p in notifications}
    assert "refund request" in by_user[str(customer.id)]["body"]
    assert "refund request" in by_user[str(artisan.id)]["body"]
    again = request_refund(client, customer, booking.id)
    assert again.status_code == 409
    detail = client.get(f"{BASE}/{booking.id}", headers=auth(customer)).json()
    assert detail["dispute_type"] is None


def test_admin_refund_cancels_the_booking_and_a_failed_refund_reopens_it(
    client, db, service, admin_h, notifications, monkeypatch
):
    calls = []

    def refund(reference, **kwargs):
        calls.append(reference)
        return {"id": 555, "status": "pending"}

    monkeypatch.setattr(PaystackService, "refund", staticmethod(refund))
    monkeypatch.setattr(PaystackService, "list_refunds", staticmethod(lambda reference: []))
    customer, artisan, booking = setup(db, service, status=BookingStatus.IN_PROGRESS)
    request_refund(client, customer, booking.id)
    notifications.clear()

    resp = resolve(client, admin_h, booking.id, "refund_customer")

    assert resp.status_code == 200, resp.text
    assert resp.json()["booking_status"] == "cancelled"
    assert resp.json()["payment_status"] == "refunded"
    assert len(calls) == 1
    assert available_balance(db, artisan.id) == Decimal("0")
    by_user = {p["user_id"]: p for p in notifications}
    assert "refund request" in by_user[str(customer.id)]["body"]
    assert "refund request" in by_user[str(artisan.id)]["body"]

    from app.services.admin import handle_refund_event

    reference = db.query(Payment).one().paystack_reference
    handle_refund_event(
        db, "refund.failed", {"transaction_reference": reference, "id": 555, "status": "failed"}
    )

    row = fresh(db, booking.id)
    assert row.status == BookingStatus.DISPUTED
    detail = client.get(f"{BASE}/{booking.id}", headers=auth(customer)).json()
    assert detail["dispute_type"] == "refund_request"
    start = client.patch(f"{BASE}/{booking.id}/start", headers=auth(artisan))
    assert start.status_code == 409
    assert queue(client, admin_h)[0]["dispute_type"] == "refund_request"


def test_an_old_completed_job_without_the_artisan_stamp_stays_a_completion_dispute(
    client, db, service, admin_h, notifications
):
    customer, _, booking = setup(db, service, status=BookingStatus.COMPLETED)
    booking.completed_at = datetime.now(timezone.utc) - timedelta(days=60)
    db.commit()

    disputed = client.patch(
        f"{BASE}/{booking.id}/dispute-completion",
        headers=auth(customer),
        json={"dispute_reason": "The sink still leaks badly"},
    )

    assert disputed.json()["dispute_type"] == "completion_dispute"
    assert queue(client, admin_h)[0]["job_completed"] is True
    notifications.clear()
    resolve(client, admin_h, booking.id, "release_to_artisan")
    assert all("refund request" not in p["body"] for p in notifications)


# ---------------------------------------------------------------------- races


def _call_while_locked(booking_id, mutate, request):
    """Hold the booking row lock, start ``request``, change the row, commit: the request must have
    waited and must act on the committed state."""
    holder = TestingSessionLocal()
    row = holder.query(Booking).filter(Booking.id == booking_id).with_for_update().one()

    def thread_session():
        s = TestingSessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = thread_session
    result = {}

    def call():
        with TestClient(app) as c:
            result["resp"] = request(c)

    thread = threading.Thread(target=call)
    thread.start()
    try:
        time.sleep(1.0)
        assert thread.is_alive(), "the request did not wait for the booking row lock"
        mutate(row)
        holder.commit()
    finally:
        holder.close()
        thread.join(timeout=15)
        app.dependency_overrides.clear()
    return result["resp"]


def test_refund_request_loses_to_a_completion_that_committed_first(db, service):
    customer, _, booking = setup(db, service, status=BookingStatus.IN_PROGRESS)
    booking_id = booking.id

    def complete(row):
        row.status = BookingStatus.COMPLETED
        row.completion_marked_by_artisan_at = datetime.now(timezone.utc)

    resp = _call_while_locked(
        booking_id, complete, lambda c: request_refund(c, customer, booking_id)
    )

    assert resp.status_code == 409
    assert fresh(db, booking_id).status == BookingStatus.COMPLETED


def test_start_loses_to_a_refund_request_that_committed_first(db, service):
    _, artisan, booking = setup(db, service)
    booking_id = booking.id

    def open_request(row):
        row.status = BookingStatus.DISPUTED
        row.completion_disputed_at = datetime.now(timezone.utc)

    resp = _call_while_locked(
        booking_id,
        open_request,
        lambda c: c.patch(f"{BASE}/{booking_id}/start", headers=auth(artisan)),
    )

    assert resp.status_code == 409
    assert fresh(db, booking_id).status == BookingStatus.DISPUTED
