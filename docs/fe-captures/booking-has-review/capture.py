"""Walk confirm -> review -> reload against the running capture_server.py and save every
request/response next to this file. All data is fake.

Run with the same DATABASE_URL and SECRET_KEY as the server.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import httpx  # noqa: E402
from geoalchemy2 import WKTElement  # noqa: E402

from app.core.security import create_access_token  # noqa: E402
from app.db.base import import_models  # noqa: E402
from app.db.models.booking import Booking, BookingStatus  # noqa: E402
from app.db.models.service import Service  # noqa: E402
from app.db.models.user import User, UserType  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402

OUT = Path(__file__).resolve().parent
API = "http://127.0.0.1:8463/api/v1"
n = 0


def save(name, resp, req_body=None):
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
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(record, indent=2) + "\n")
    print(f"{n:02d} {resp.request.method} {record['request']['path']} -> {resp.status_code}")
    return record["response"]


def auth(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}


def mk_user(db, name, index, user_type):
    user = User(
        full_name=name,
        email=f"capture{index}@example.test",
        phone_number=f"+23480000{index:05d}",
        user_type=user_type,
        is_active=True,
        is_email_verified=True,
        registration_completed=True,
    )
    db.add(user)
    db.commit()
    return user


def main():
    import_models()
    db = SessionLocal()
    service = Service(name="Plumbing")
    db.add(service)
    db.commit()
    customer = mk_user(db, "Capture Customer", 1, UserType.CLIENT)
    artisan = mk_user(db, "Capture Artisan", 2, UserType.ARTISAN)
    now = datetime.now(timezone.utc)
    booking = Booking(
        booking_reference="BK-CAPTURE-1",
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
        status=BookingStatus.COMPLETED,
        completed_at=now,
        completion_marked_by_artisan_at=now,
        completion_confirmation_deadline_at=now + timedelta(hours=24),
    )
    db.add(booking)
    db.commit()
    booking_id, artisan_id = booking.id, str(artisan.id)

    with httpx.Client(base_url=API, timeout=20) as http:
        save(
            "confirm-completion",
            http.patch(f"/bookings/{booking_id}/confirm-completion", headers=auth(customer)),
        )
        save("customer-notifications", http.get("/notifications", headers=auth(customer)))
        save("list-before-review", http.get("/bookings", headers=auth(customer)))
        body = {
            "booking_id": booking_id,
            "rating": 4.5,
            "review_text": "Neat work and on time.",
            "is_anonymous": False,
        }
        review = save(
            "create-review", http.post("/reviews", json=body, headers=auth(customer)), body
        )
        save("list-after-review", http.get("/bookings", headers=auth(customer)))
        save("customer-reads-booking", http.get(f"/bookings/{booking_id}", headers=auth(customer)))
        save("artisan-reads-booking", http.get(f"/bookings/{booking_id}", headers=auth(artisan)))
        save("review-again", http.post("/reviews", json=body, headers=auth(customer)), body)
        body = {"artisan_response": "Thank you, it was a pleasure to help."}
        save(
            "artisan-responds",
            http.patch(f"/reviews/{review['id']}/respond", json=body, headers=auth(artisan)),
            body,
        )
        save(
            "artisan-review-list",
            http.get(
                f"/reviews/artisan/{artisan_id}?page=1&page_size=20", headers=auth(artisan)
            ),
        )
    db.close()


if __name__ == "__main__":
    main()
