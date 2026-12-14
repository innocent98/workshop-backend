"""Editing name, phone and bio through the customer and artisan profile endpoints."""

import pytest

from app.api.v1.endpoints import auth as auth_endpoints
from app.api.v1.endpoints import profiles as profile_endpoints
from app.core.security import create_access_token
from app.db.models.artisan_profile import ArtisanProfile
from app.db.models.user import User, UserType
from tests.factories import make_user

CUSTOMER = "/api/v1/profiles/customers/me"
ARTISAN = "/api/v1/profiles/artisans/me"


def auth(user) -> dict:
    return {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}


def stored(db, user) -> User:
    db.expire_all()
    return db.get(User, user.id)


@pytest.fixture(params=[(CUSTOMER, UserType.CLIENT), (ARTISAN, UserType.ARTISAN)])
def account(request, db):
    url, user_type = request.param
    user = make_user(db, user_type)
    db.commit()
    return url, user


def test_name_phone_and_bio_are_saved(client, db, account):
    url, user = account
    res = client.put(
        url,
        headers=auth(user),
        json={"full_name": "  Ada Obi  ", "phone_number": "+234 803 123 4567", "bio": " Hi "},
    )

    assert res.status_code == 200, res.text
    assert res.json()["full_name"] == "Ada Obi"
    row = stored(db, user)
    assert (row.full_name, row.phone_number, row.bio) == ("Ada Obi", "+234 803 123 4567", "Hi")


def test_empty_bio_clears_it(client, db, account):
    url, user = account
    user.bio = "Old bio"
    db.commit()

    res = client.put(url, headers=auth(user), json={"bio": "   "})

    assert res.status_code == 200, res.text
    assert res.json()["bio"] is None
    assert stored(db, user).bio is None


@pytest.mark.parametrize("name", ["", " ", "A", "x" * 256])
def test_bad_name_is_refused(client, db, account, name):
    url, user = account
    before = user.full_name

    res = client.put(url, headers=auth(user), json={"full_name": name})

    assert res.status_code == 422, res.text
    assert stored(db, user).full_name == before


@pytest.mark.parametrize("phone", ["not-a-number", "del_0123456789", "080-123", "++++++++++"])
def test_badly_formed_phone_is_refused(client, db, account, phone):
    url, user = account
    before = user.phone_number

    res = client.put(url, headers=auth(user), json={"phone_number": phone})

    assert res.status_code in (400, 422), res.text
    assert stored(db, user).phone_number == before


def test_phone_already_used_is_refused(client, db, account):
    url, user = account
    other = make_user(db)
    db.commit()

    res = client.put(url, headers=auth(user), json={"phone_number": other.phone_number})

    assert res.status_code == 400
    assert res.json()["detail"] == "Phone number already registered"


def test_phone_taken_between_check_and_save_is_the_same_refusal(client, db, account, monkeypatch):
    url, user = account
    other = make_user(db)
    db.commit()
    monkeypatch.setattr(profile_endpoints, "_phone_taken", lambda *args: False)

    res = client.put(url, headers=auth(user), json={"phone_number": other.phone_number})

    assert res.status_code == 400, res.text
    assert res.json()["detail"] == "Phone number already registered"


def test_unchanged_placeholder_phone_does_not_block_other_edits(client, db, account):
    """Google accounts carry a placeholder until the user adds a number."""
    url, user = account
    user.phone_number = "g0123456789"
    db.commit()

    res = client.put(
        url, headers=auth(user), json={"full_name": "New Name", "phone_number": "g0123456789"}
    )

    assert res.status_code == 200, res.text
    assert stored(db, user).full_name == "New Name"


def test_email_cannot_be_changed_through_the_profile(client, db, account):
    url, user = account
    before = user.email

    res = client.put(url, headers=auth(user), json={"email": "other@example.com"})

    assert res.status_code == 200, res.text
    assert stored(db, user).email == before


def verified_artisan(db, method="dojah") -> User:
    user = make_user(db, UserType.ARTISAN)
    db.add(
        ArtisanProfile(
            user_id=user.id,
            is_verified=True,
            verification_status="verified",
            verification_method=method,
        )
    )
    db.commit()
    return user


@pytest.mark.parametrize("method", ["dojah", "admin", "legacy"])
@pytest.mark.parametrize("url", [CUSTOMER, ARTISAN])
def test_a_verified_artisan_cannot_change_their_name(client, db, url, method):
    user = verified_artisan(db, method)
    before = user.full_name

    res = client.put(url, headers=auth(user), json={"full_name": "Another Name", "bio": "Hi"})

    assert res.status_code == 409, res.text
    assert res.json()["detail"] == profile_endpoints.NAME_LOCKED
    row = stored(db, user)
    assert (row.full_name, row.bio) == (before, None)


@pytest.mark.parametrize("url", [CUSTOMER, ARTISAN])
def test_a_verified_artisan_can_still_edit_the_rest(client, db, url):
    """Released apps send the name back unchanged with every save."""
    user = verified_artisan(db)
    user.full_name = "Stored With Spaces "
    db.commit()

    res = client.put(
        url,
        headers=auth(user),
        json={"full_name": "Stored With Spaces", "phone_number": "08031234599", "bio": "New"},
    )

    assert res.status_code == 200, res.text
    row = stored(db, user)
    assert (row.full_name, row.phone_number, row.bio) == (
        "Stored With Spaces ",
        "08031234599",
        "New",
    )


@pytest.mark.parametrize("state", ["unverified", "pending", "failed"])
def test_an_artisan_without_verification_can_rename(client, db, state):
    user = make_user(db, UserType.ARTISAN)
    db.add(ArtisanProfile(user_id=user.id, verification_status=state))
    db.commit()

    res = client.put(ARTISAN, headers=auth(user), json={"full_name": "Another Name"})

    assert res.status_code == 200, res.text
    assert stored(db, user).full_name == "Another Name"


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "linking-by-email"])
def test_google_sign_in_does_not_rename_a_verified_artisan(client, db, monkeypatch, linked):
    user = verified_artisan(db)
    user.email = "verified.artisan@example.com"
    user.google_id = "uid-verified" if linked else None
    db.commit()
    before = user.full_name
    monkeypatch.setattr(
        auth_endpoints,
        "verify_google_claims",
        lambda token: {
            "uid": "uid-verified",
            "email": "verified.artisan@example.com",
            "email_verified": True,
            "name": "A Different Google Name",
        },
    )

    res = client.post("/api/v1/auth/google", json={"google_token": "anything"})

    assert res.status_code == 200, res.text
    assert stored(db, user).full_name == before
