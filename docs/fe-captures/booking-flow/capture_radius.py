"""Save the coverage-radius profile updates (captures 15 onwards). Run like capture.py, against a
running app on a freshly migrated scratch database."""

from decimal import Decimal

import capture
import httpx


def main():
    capture.import_models()
    db = capture.SessionLocal()
    category = capture.ServiceCategory(name="Home repairs")
    db.add(category)
    db.commit()
    service = capture.Service(name="Plumbing", category_id=category.id)
    db.add(service)
    db.commit()
    artisan = capture.mk_artisan(db, "Emeka Radius", 6, service, 3, hourly_rate_min=Decimal("3000"))

    capture.n = 14
    steps = [
        ("radius-set", {"service_radius_km": 25, "service_radius_edited": True}),
        ("radius-left-alone", {"bio": "Placeholder bio"}),
        ("radius-cleared", {"service_radius_km": None, "service_radius_edited": True}),
        ("radius-old-app-prefill-ignored", {"bio": "Placeholder bio", "service_radius_km": 10}),
        ("radius-out-of-range", {"service_radius_km": 101, "service_radius_edited": True}),
    ]
    with httpx.Client(base_url=capture.API, timeout=20) as http:
        for name, body in steps:
            response = http.put("/profiles/artisans/me", json=body, headers=capture.auth(artisan))
            capture.save(name, response, body)


if __name__ == "__main__":
    main()
