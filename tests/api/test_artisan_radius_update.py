"""Setting and removing an artisan's coverage radius through the profile update."""

import pytest

from app.db.models.artisan_profile import ArtisanProfile
from app.db.models.user import UserType
from tests.admin.conftest import auth, make_user

PROFILE = "/api/v1/profiles/artisans/me"


@pytest.fixture()
def artisan(db):
    return make_user(db, user_type=UserType.ARTISAN, full_name="Radius Artisan")


def _store(db, artisan, radius):
    profile = db.query(ArtisanProfile).filter(ArtisanProfile.user_id == artisan.id).one()
    profile.service_radius_km = radius
    db.commit()


def _update(client, db, artisan, **body):
    response = client.put(PROFILE, json=body, headers=auth(artisan))
    assert response.status_code == 200, response.text
    db.expire_all()
    stored = db.query(ArtisanProfile).filter(ArtisanProfile.user_id == artisan.id).one()
    assert response.json()["service_radius_km"] == stored.service_radius_km
    return stored.service_radius_km


def test_an_explicit_null_removes_the_limit(client, db, artisan):
    _store(db, artisan, 25)
    assert _update(client, db, artisan, service_radius_km=None, service_radius_edited=True) is None


@pytest.mark.parametrize("stored", [None, 25.0])
def test_a_save_without_the_radius_leaves_it_alone(client, db, artisan, stored):
    _store(db, artisan, stored)
    assert _update(client, db, artisan, bio="New bio") == stored


def test_the_old_app_prefill_does_not_set_a_radius(client, db, artisan):
    _store(db, artisan, None)
    assert _update(client, db, artisan, bio="New bio", service_radius_km=10) is None


def test_ten_km_chosen_in_the_current_app_is_saved(client, db, artisan):
    _store(db, artisan, None)
    body = {"service_radius_km": 10, "service_radius_edited": True}
    assert _update(client, db, artisan, **body) == 10


@pytest.mark.parametrize("stored, sent", [(None, 15), (25.0, 10), (10.0, 10)])
def test_other_numbers_from_the_old_app_still_apply(client, db, artisan, stored, sent):
    _store(db, artisan, stored)
    assert _update(client, db, artisan, service_radius_km=sent) == sent


@pytest.mark.parametrize("radius", [0, 101])
def test_out_of_range_radius_is_rejected(client, artisan, radius):
    response = client.put(PROFILE, json={"service_radius_km": radius}, headers=auth(artisan))
    assert response.status_code == 422
