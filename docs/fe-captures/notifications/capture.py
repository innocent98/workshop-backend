"""Pay for a booking, complete it and confirm it against the running capture server, saving every
request/response (see capture_server.py). Seeds fake data into the scratch DB named by
DATABASE_URL, which must already be migrated (`alembic upgrade head`) and empty."""

import hashlib
import hmac
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import httpx  # noqa: E402

from app.core.security import create_access_token, get_password_hash  # noqa: E402
from app.db.base import import_models  # noqa: E402
from app.db.models.booking import Booking, BookingStatus  # noqa: E402
from app.db.models.payment import Payment, PaymentStatus  # noqa: E402
from app.db.models.service import Service  # noqa: E402
from app.db.models.user import User, UserType  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402

OUT = Path(__file__).resolve().parent
API = "http://127.0.0.1:8017/api/v1"
SECRET = os.environ["PAYSTACK_WEBHOOK_SECRET"]
n = 0


def save(name, method, path, resp, req_body=None, note=None):
    global n
    n += 1
    body = resp.json()
    rec = {
        "request": {"method": method, "path": path, "body": req_body},
        "status": resp.status_code,
        "response": body,
    }
    if note:
        rec["note"] = note
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(rec, indent=2) + "\n")
    print(f"{n:02d} {method} {path} -> {resp.status_code}")
    return body


def mk_user(db, name, email, phone, utype):
    user = User(
        full_name=name,
        email=email,
        phone_number=phone,
        user_type=utype,
        hashed_password=get_password_hash("Placeholder-pw-1"),
        is_active=True,
        is_email_verified=True,
        registration_completed=True,
    )
    db.add(user)
    db.commit()
    return user


def seed():
    import_models()
    db = SessionLocal()
    artisan = mk_user(db, "Test Artisan", "artisan@example.test", "08000000001", UserType.ARTISAN)
    customer = mk_user(db, "Test Customer", "customer@example.test", "08000000002", UserType.CLIENT)
    service = Service(name="Plumbing")
    db.add(service)
    db.commit()
    now = datetime.now(timezone.utc)
    booking = Booking(
        booking_reference="BKCAPTURE1",
        customer_id=customer.id,
        artisan_id=artisan.id,
        service_id=service.id,
        job_date=now + timedelta(days=1),
        job_location="SRID=4326;POINT(3.3792 6.5244)",
        job_address="1 Example Street, Lagos",
        budget_min=Decimal("1000.00"),
        budget_max=Decimal("20000.00"),
        agreed_amount=Decimal("10000.00"),
        status=BookingStatus.ACCEPTED,
    )
    db.add(booking)
    db.commit()
    payment = Payment(
        payment_reference="PAYCAPTURE1",
        booking_id=booking.id,
        amount=Decimal("10000.00"),
        platform_fee=Decimal("1000.00"),
        artisan_amount=Decimal("9000.00"),
        currency="NGN",
        status=PaymentStatus.PENDING,
        customer_email=customer.email,
        customer_name=customer.full_name,
    )
    db.add(payment)
    db.commit()

    def bearer(user):
        return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}

    ids = booking.id, bearer(artisan), bearer(customer)
    db.close()
    return ids


def wait_for_events(client, headers, expected):
    """The worker writes the rows; wait for them, then a little longer to catch a duplicate."""
    for _ in range(60):
        rows = client.get("/notifications", headers=headers).json()["notifications"]
        if len(rows) >= expected:
            break
        time.sleep(0.5)
    time.sleep(2)


def main():
    booking_id, artisan, customer = seed()
    client = httpx.Client(base_url=API, timeout=30)

    event = {
        "event": "charge.success",
        "data": {
            "reference": "PAYCAPTURE1",
            "status": "success",
            "amount": 1_000_000,
            "currency": "NGN",
            "channel": "card",
        },
    }
    raw = json.dumps(event).encode()
    signed = {
        "x-paystack-signature": hmac.new(SECRET.encode(), raw, hashlib.sha512).hexdigest(),
        "content-type": "application/json",
    }
    hook = "/payments/webhook"
    for name in ("webhook-first", "webhook-redelivered"):
        save(name, "POST", hook, client.post(hook, content=raw, headers=signed), event)

    wait_for_events(client, customer, 1)
    r = client.get("/notifications", headers=customer)
    save("customer-after-payment", "GET", "/notifications", r, note="customer token")
    r = client.get("/notifications", headers=artisan)
    save("artisan-after-payment", "GET", "/notifications", r, note="artisan token")

    base = f"/bookings/{booking_id}"
    assert client.patch(f"{base}/start", headers=artisan).status_code == 200
    r = client.post(
        f"{base}/progress-logs", headers=artisan, data={"description": "Replaced the pipe"}
    )
    assert r.status_code == 201, r.text
    r = client.patch(f"{base}/complete", headers=artisan, json={"completion_notes": "Done"})
    assert r.status_code == 200, r.text
    for name in ("confirm-completion", "confirm-completion-again"):
        r = client.patch(f"{base}/confirm-completion", headers=customer)
        save(name, "PATCH", f"{base}/confirm-completion", r, note="customer token")

    wait_for_events(client, customer, 3)
    r = client.get("/notifications", headers=customer)
    save("customer-after-confirmation", "GET", "/notifications", r, note="customer token")


if __name__ == "__main__":
    main()
