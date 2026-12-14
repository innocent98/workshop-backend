"""Walk the refund request against a running app and save every request/response next to this
file. All data is fake. The admin refund resolution is not walked: it needs Paystack.

Run the app first (scratch database migrated with ``alembic upgrade head``):

    uvicorn app.main:app --port 8462

then run this script with the same DATABASE_URL and SECRET_KEY.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import httpx  # noqa: E402
from geoalchemy2 import WKTElement  # noqa: E402

from app.core.security import create_access_token, get_password_hash  # noqa: E402
from app.db.base import import_models  # noqa: E402
from app.db.models.booking import Booking, BookingStatus  # noqa: E402
from app.db.models.payment import Payment, PaymentStatus  # noqa: E402
from app.db.models.service import Service  # noqa: E402
from app.db.models.user import User, UserType  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402

OUT = Path(__file__).resolve().parent
API = "http://127.0.0.1:8462/api/v1"
REASON = "The artisan has not turned up to do the job."
n = 0


def save(name, resp, req_body=None, note=None):
    global n
    n += 1
    record = {
        "request": {
            "method": resp.request.method,
            "path": resp.request.url.raw_path.decode(),
            "body": req_body,
        },
        "status": resp.status_code,
        "response": resp.json(),
    }
    if note:
        record["note"] = note
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(record, indent=2) + "\n")
    print(f"{n:02d} {resp.request.method} {record['request']['path']} -> {resp.status_code}")
    return record["response"]


def auth(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}


def mk_user(db, name, index, user_type, is_admin=False):
    user = User(
        full_name=name,
        email=f"capture{index}@example.test",
        phone_number=f"+23480000{index:05d}",
        user_type=user_type,
        hashed_password=get_password_hash("Placeholder-pw-1"),
        is_admin=is_admin,
        is_active=True,
        is_email_verified=True,
        registration_completed=True,
    )
    db.add(user)
    db.commit()
    return user


def mk_booking(db, index, customer, artisan, service, status, paid=True):
    now = datetime.now(timezone.utc)
    booking = Booking(
        booking_reference=f"BK-CAPTURE-{index}",
        customer_id=customer.id,
        artisan_id=artisan.id,
        service_id=service.id,
        job_description="Fix the kitchen sink",
        job_date=now + timedelta(days=1),
        job_location=WKTElement("POINT(3.35 6.5)", srid=4326),
        job_address="1 Placeholder Street, Lagos",
        budget_min=Decimal("5000"),
        budget_max=Decimal("10000"),
        agreed_amount=Decimal("8000"),
        status=status,
        paid_at=now if paid else None,
        started_at=now if status == BookingStatus.IN_PROGRESS else None,
    )
    db.add(booking)
    db.flush()
    if paid:
        db.add(
            Payment(
                payment_reference=f"PAY-CAPTURE-{index}",
                paystack_reference=f"ps-capture-{index}",
                booking_id=booking.id,
                amount=Decimal("8000"),
                platform_fee=Decimal("800"),
                artisan_amount=Decimal("7200"),
                status=PaymentStatus.SUCCESS,
                customer_email=customer.email,
                customer_name=customer.full_name,
                paid_at=now,
            )
        )
    db.commit()
    return booking


def main():
    import_models()
    db = SessionLocal()
    service = Service(name="Plumbing")
    db.add(service)
    db.commit()
    customer = mk_user(db, "Capture Customer", 1, UserType.CLIENT)
    artisan = mk_user(db, "Capture Artisan", 2, UserType.ARTISAN)
    admin = mk_user(db, "Capture Admin", 3, UserType.CLIENT, is_admin=True)
    paid = mk_booking(db, 1, customer, artisan, service, BookingStatus.PAID).id
    working = mk_booking(db, 2, customer, artisan, service, BookingStatus.IN_PROGRESS).id
    unpaid = mk_booking(db, 3, customer, artisan, service, BookingStatus.ACCEPTED, paid=False).id

    with httpx.Client(base_url=API, timeout=20) as http:

        def ask(name, booking_id, user, reason=REASON, **kw):
            body = {"reason": reason}
            return save(
                name,
                http.patch(
                    f"/bookings/{booking_id}/request-refund", json=body, headers=auth(user)
                ),
                body,
                **kw,
            )

        ask("request-reason-too-short", paid, customer, reason="Late")
        ask("request-not-paid", unpaid, customer)
        ask("request-by-artisan", paid, artisan)
        ask("request-on-paid-booking", paid, customer)
        ask("request-again", paid, customer)
        save("start-refused", http.patch(f"/bookings/{paid}/start", headers=auth(artisan)))
        body = {"cancellation_reason": "I want to cancel this booking"}
        save(
            "cancel-refused",
            http.patch(f"/bookings/{paid}/cancel", json=body, headers=auth(customer)),
            body,
        )
        save("artisan-reads-booking", http.get(f"/bookings/{paid}", headers=auth(artisan)))
        ask("request-on-job-in-progress", working, customer)
        save(
            "complete-refused",
            http.patch(f"/bookings/{working}/complete", json={}, headers=auth(artisan)),
            {},
        )
        save(
            "progress-log-refused",
            http.post(
                f"/bookings/{working}/progress-logs",
                data={"description": "Still working on it"},
                headers=auth(artisan),
            ),
            {"description": "Still working on it (multipart form)"},
        )
        save("admin-dispute-queue", http.get("/admin/disputes", headers=auth(admin)))
        body = {"resolution": "release_to_artisan", "note": "Customer confirmed the visit."}
        save(
            "admin-release",
            http.post(f"/admin/bookings/{paid}/resolve-dispute", json=body, headers=auth(admin)),
            body,
        )
        save("booking-after-release", http.get(f"/bookings/{paid}", headers=auth(customer)))
        ask("request-after-release", paid, customer)


if __name__ == "__main__":
    main()
