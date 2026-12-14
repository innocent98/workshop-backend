"""Customer-facing artisan lists (filters, sorting, coverage radius, availability) and the
booking-creation availability guard."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.db.models.artisan_profile import ArtisanProfile, AvailabilityStatus
from app.db.models.booking import BookingStatus
from app.db.models.service import Service, UserService
from app.db.models.service_category import ServiceCategory
from app.db.models.user import UserType
from tests.admin.conftest import auth, make_booking, make_user

SEARCH = "/api/v1/search/artisans"

# The customer stands here; 0.01 degrees of latitude is about 1.11 km.
LAT, LNG = 6.5000, 3.3500
KM_PER_DEGREE = 110.574


def _north(km: float) -> str:
    return f"SRID=4326;POINT({LNG} {LAT + km / KM_PER_DEGREE})"


@pytest.fixture()
def plumbing(db):
    category = ServiceCategory(name="Home repairs")
    db.add(category)
    db.commit()
    service = Service(name="Plumbing", category_id=category.id)
    db.add(service)
    db.commit()
    return service


@pytest.fixture()
def make_artisan(db, plumbing):
    def _make(name, *, km=1.0, **profile_fields):
        user = make_user(db, user_type=UserType.ARTISAN, full_name=name)
        profile = db.query(ArtisanProfile).filter(ArtisanProfile.user_id == user.id).one()
        profile.location = _north(km)
        for field, value in profile_fields.items():
            setattr(profile, field, value)
        db.add(UserService(user_id=user.id, service_id=plumbing.id))
        db.commit()
        return user

    return _make


def _search(client, **params):
    response = client.get(
        SEARCH, params={"latitude": LAT, "longitude": LNG, "radius_km": 100, **params}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _names(client, **params):
    return [r["full_name"] for r in _search(client, **params)["results"]]


# ------------------------------------------------------------------ coverage radius


def test_artisan_whose_radius_stops_short_of_the_customer_is_hidden(client, make_artisan):
    make_artisan("Short", km=8, service_radius_km=5)
    make_artisan("Long", km=8, service_radius_km=10)
    assert _names(client) == ["Long"]


def test_unset_radius_means_no_restriction(client, db, make_artisan):
    far = make_artisan("Unset", km=60)
    profile = db.query(ArtisanProfile).filter(ArtisanProfile.user_id == far.id).one()
    assert profile.service_radius_km is None
    assert _names(client) == ["Unset"]


def test_customer_search_radius_still_applies(client, make_artisan):
    make_artisan("Far", km=30)
    assert _names(client, radius_km=10) == []


# ------------------------------------------------------------------ availability


@pytest.mark.parametrize("status", [AvailabilityStatus.BUSY, AvailabilityStatus.OFFLINE])
def test_unavailable_artisans_are_not_listed(client, make_artisan, status):
    make_artisan("Away", availability_status=status)
    make_artisan("Here")
    assert _names(client) == ["Here"]

    summary = client.get(
        "/api/v1/search/artisans/nearby/summary", params={"latitude": LAT, "longitude": LNG}
    ).json()
    assert summary["total_artisans"] == 1
    assert summary["services_offered"] == 1

    availability = client.get(
        "/api/v1/search/services/availability", params={"latitude": LAT, "longitude": LNG}
    ).json()
    assert [a["artisans_available"] for a in availability] == [1]


# ------------------------------------------------------------------ filters


def test_verified_only(client, make_artisan):
    make_artisan("Checked", is_verified=True)
    make_artisan("Unchecked")
    assert _names(client, verified_only=True) == ["Checked"]


def test_minimum_rating(client, make_artisan):
    make_artisan("Good", average_rating=4.5)
    make_artisan("Poor", average_rating=2.0)
    assert _names(client, min_rating=4) == ["Good"]


def test_price_range_keeps_artisans_whose_rates_overlap_it(client, make_artisan):
    make_artisan("Cheap", hourly_rate_min=Decimal("1000"), hourly_rate_max=Decimal("2000"))
    make_artisan("Mid", hourly_rate_min=Decimal("3000"), hourly_rate_max=Decimal("6000"))
    make_artisan("Dear", hourly_rate_min=Decimal("9000"), hourly_rate_max=Decimal("12000"))
    make_artisan("OneFigure", hourly_rate_max=Decimal("4500"))
    make_artisan("NoRate")

    names = _names(client, min_hourly_rate=4000, max_hourly_rate=5000, sort_by="price")

    assert names == ["Mid", "OneFigure"]


# ------------------------------------------------------------------ sorting


@pytest.fixture()
def sortable(make_artisan):
    make_artisan(
        "A",
        km=3,
        average_rating=3.0,
        hourly_rate_min=Decimal("5000"),
        response_time_avg_minutes=5,
    )
    make_artisan("B", km=1, average_rating=5.0, response_time_avg_minutes=60)
    make_artisan("C", km=2, average_rating=4.0, hourly_rate_min=Decimal("1000"))


@pytest.mark.parametrize(
    "sort_by,sort_order,expected",
    [
        ("distance", "asc", ["B", "C", "A"]),
        ("distance", "desc", ["A", "C", "B"]),
        ("rating", "desc", ["B", "C", "A"]),
        ("price", "asc", ["C", "A", "B"]),
        ("price", "desc", ["A", "C", "B"]),
        ("response_time", "asc", ["A", "B", "C"]),
    ],
)
def test_sorting_puts_missing_values_last(client, sortable, sort_by, sort_order, expected):
    assert _names(client, sort_by=sort_by, sort_order=sort_order) == expected


def test_category_and_service_filters_together(client, make_artisan, plumbing):
    make_artisan("Both")
    body = _search(client, category_id=plumbing.category_id, service_ids=str(plumbing.id))
    assert body["total"] == 1


def test_malformed_service_ids_is_a_validation_error(client):
    response = client.get(SEARCH, params={"latitude": LAT, "longitude": LNG, "service_ids": "a,b"})
    assert response.status_code == 422


# ------------------------------------------------------------------ booking creation


def _book(client, customer, artisan, service):
    return client.post(
        "/api/v1/bookings",
        headers=auth(customer),
        json={
            "artisan_id": str(artisan.id),
            "service_ids": [service.id],
            "job_date": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            "job_address": "12 Placeholder Close, Ikeja",
            "job_latitude": LAT,
            "job_longitude": LNG,
            "budget_min": 0,
            "budget_max": 0,
        },
    )


@pytest.mark.parametrize("status", [AvailabilityStatus.BUSY, AvailabilityStatus.OFFLINE])
def test_booking_an_unavailable_artisan_is_refused(client, db, make_artisan, plumbing, status):
    customer = make_user(db)
    artisan = make_artisan("Away", availability_status=status)

    response = _book(client, customer, artisan, plumbing)

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "artisan_unavailable",
        "message": "This artisan isn't taking new bookings right now. "
        "Please choose another artisan.",
    }


def test_booking_an_available_artisan_keeps_the_typed_address(client, db, make_artisan, plumbing):
    customer = make_user(db)
    artisan = make_artisan("Here")

    response = _book(client, customer, artisan, plumbing)

    assert response.status_code == 201, response.text
    assert response.json()["job_address"] == "12 Placeholder Close, Ikeja"


def test_existing_bookings_survive_the_artisan_going_unavailable(
    client, db, make_artisan, plumbing
):
    customer = make_user(db)
    artisan = make_artisan("Away", availability_status=AvailabilityStatus.OFFLINE)
    booking = make_booking(
        db,
        plumbing,
        customer,
        artisan,
        status=BookingStatus.PENDING,
        payment_status=None,
        disputed=False,
    )

    response = client.patch(
        f"/api/v1/bookings/{booking.id}/accept",
        json={"agreed_amount": 6000},
        headers=auth(artisan),
    )

    assert response.status_code == 200, response.text
