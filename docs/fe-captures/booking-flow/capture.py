"""Walk artisan search, availability and booking creation against a running app and save every
request/response next to this file. All data is fake.

Run the app first (scratch database migrated with ``alembic upgrade head``):

    uvicorn app.main:app --port 8461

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
from app.db.models.artisan_profile import ArtisanProfile  # noqa: E402
from app.db.models.service import Service, UserService  # noqa: E402
from app.db.models.service_category import ServiceCategory  # noqa: E402
from app.db.models.user import User, UserType  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402

OUT = Path(__file__).resolve().parent
API = "http://127.0.0.1:8461/api/v1"
LAT, LNG = 6.5000, 3.3500
KM_PER_DEGREE = 110.574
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


def mk_user(db, name, index, user_type):
    user = User(
        full_name=name,
        email=f"capture{index}@example.test",
        phone_number=f"+23480000{index:05d}",
        user_type=user_type,
        hashed_password=get_password_hash("Placeholder-pw-1"),
        is_active=True,
        is_email_verified=True,
        registration_completed=True,
    )
    db.add(user)
    db.commit()
    return user


def mk_artisan(db, name, index, service, km, **fields):
    user = mk_user(db, name, index, UserType.ARTISAN)
    point = WKTElement(f"POINT({LNG} {LAT + km / KM_PER_DEGREE})", srid=4326)
    db.add(
        ArtisanProfile(
            user_id=user.id, location=point, location_address="Placeholder area, Lagos", **fields
        )
    )
    db.add(UserService(user_id=user.id, service_id=service.id))
    db.commit()
    return user


def main():
    import_models()
    db = SessionLocal()
    category = ServiceCategory(name="Home repairs")
    db.add(category)
    db.commit()
    service = Service(name="Plumbing", category_id=category.id)
    db.add(service)
    db.commit()

    customer = mk_user(db, "Capture Customer", 1, UserType.CLIENT)
    near = mk_artisan(
        db,
        "Ada Nearby",
        2,
        service,
        1,
        is_verified=True,
        average_rating=4.6,
        total_ratings=12,
        hourly_rate_min=Decimal("3000"),
        hourly_rate_max=Decimal("6000"),
        response_time_avg_minutes=12,
    )
    mk_artisan(db, "Bola NoRadius", 3, service, 25, average_rating=3.0, total_ratings=2)
    short = mk_artisan(db, "Chidi ShortRadius", 4, service, 8)
    away = mk_artisan(db, "Dayo Away", 5, service, 2)

    here = {"latitude": LAT, "longitude": LNG, "radius_km": 100}
    with httpx.Client(base_url=API, timeout=20) as http:
        body = {"service_radius_km": 5}
        save(
            "artisan-sets-radius",
            http.put("/profiles/artisans/me", json=body, headers=auth(short)),
            body,
        )
        body = {"availability_status": "offline"}
        save(
            "artisan-goes-offline",
            http.patch("/profiles/artisans/me/availability", json=body, headers=auth(away)),
            body,
        )
        save(
            "search-default",
            http.get("/search/artisans", params=here),
            note="4 artisans are seeded: one is offline and one (5 km radius, 8 km away) is out "
            "of range, so 2 come back.",
        )
        save(
            "search-filtered-sorted",
            http.get(
                "/search/artisans",
                params={
                    **here,
                    "verified_only": True,
                    "min_rating": 4,
                    "min_hourly_rate": 2000,
                    "max_hourly_rate": 5000,
                    "sort_by": "rating",
                    "sort_order": "desc",
                    "service_ids": str(service.id),
                    "page_size": 100,
                },
            ),
        )
        save(
            "search-price-sort",
            http.get("/search/artisans", params={**here, "sort_by": "price"}),
        )
        save(
            "search-no-match",
            http.get("/search/artisans", params={**here, "min_rating": 5}),
        )
        save(
            "search-bad-service-ids",
            http.get("/search/artisans", params={**here, "service_ids": "a,b"}),
        )
        save(
            "search-bad-min-rating",
            http.get("/search/artisans", params={**here, "min_rating": 9}),
        )
        save(
            "nearby-summary",
            http.get("/search/artisans/nearby/summary", params=here),
        )
        save("public-profile-offline", http.get(f"/profiles/artisans/{away.id}"))
        save(
            "public-profile-no-radius",
            http.get(f"/profiles/artisans/{near.id}"),
        )

        booking = {
            "artisan_id": str(away.id),
            "service_ids": [service.id],
            "job_date": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            "job_address": "12 Placeholder Close, Ikeja, Lagos",
            "job_latitude": LAT,
            "job_longitude": LNG,
            "budget_min": 0,
            "budget_max": 0,
        }
        save(
            "booking-refused-unavailable",
            http.post("/bookings", json=booking, headers=auth(customer)),
            booking,
        )
        booking = {**booking, "artisan_id": str(near.id)}
        save(
            "booking-created",
            http.post("/bookings", json=booking, headers=auth(customer)),
            booking,
        )
        short_address = {**booking, "job_address": "Home"}
        save(
            "booking-address-too-short",
            http.post("/bookings", json=short_address, headers=auth(customer)),
            short_address,
        )
    db.close()


if __name__ == "__main__":
    main()
