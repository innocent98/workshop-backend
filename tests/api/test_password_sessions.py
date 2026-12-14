"""A password change or reset ends the account's other sessions."""

import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.core.rate_limit import limiter
from app.core.token_blacklist import redis_client
from app.db.models.password_reset import PasswordResetToken
from tests.api.test_email_change import BASE, PW, account, auth, device, wait_for_a_lock_waiter
from tests.conftest import engine

NEW_PW = "Another-password-3"
ME = "/api/v1/profiles/customers/me"


@pytest.fixture(autouse=True)
def no_rate_limit():
    limiter.enabled = False
    for key in redis_client.scan_iter("attempts:*"):
        redis_client.delete(key)
    yield
    limiter.enabled = True


def change_password(client, user, current=PW, token=None):
    return client.post(
        f"{BASE}/change-password",
        headers=auth(user, token),
        json={"current_password": current, "new_password": NEW_PW, "confirm_password": NEW_PW},
    )


def reset_password(client, db, user):
    db.add(
        PasswordResetToken(
            user_id=user.id,
            reset_token="reset-me",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
        )
    )
    db.commit()
    return client.post(
        f"{BASE}/forgot-password/reset",
        json={
            "email": user.email,
            "reset_token": "reset-me",
            "new_password": NEW_PW,
            "confirm_password": NEW_PW,
        },
    )


def login(client, user, password) -> str:
    res = client.post(f"{BASE}/login", json={"email": user.email, "password": password})
    assert res.status_code == 200, res.text
    return res.json()["token"]


def test_a_password_change_ends_other_sessions_and_keeps_this_one(client, db):
    user = account(db)
    here, elsewhere = login(client, user, PW), login(client, user, PW)
    phone = device(db, user, "fcm-mine")

    res = change_password(client, user, token=here)

    assert res.status_code == 200, res.text
    assert client.get(ME, headers=auth(user, here)).status_code == 401
    assert client.get(ME, headers=auth(user, elsewhere)).status_code == 401
    assert client.get(ME, headers=auth(user, res.json()["token"])).status_code == 200
    db.refresh(phone)
    assert not phone.is_active


def test_a_refused_change_ends_nothing_and_releases_the_row(client, db):
    user = account(db)
    here = login(client, user, PW)
    phone = device(db, user, "fcm-mine")

    assert change_password(client, user, current="not-it", token=here).status_code == 400

    with engine.begin() as other:
        other.execute(text("SELECT id FROM users WHERE id = :u FOR UPDATE NOWAIT"), {"u": user.id})
    assert client.get(ME, headers=auth(user, here)).status_code == 200
    db.refresh(phone)
    assert phone.is_active


def test_a_password_reset_ends_every_session(client, db):
    user = account(db)
    before = login(client, user, PW)
    phone = device(db, user, "fcm-mine")

    res = reset_password(client, db, user)

    assert res.status_code == 200, res.text
    assert client.get(ME, headers=auth(user, before)).status_code == 401
    db.refresh(phone)
    assert not phone.is_active
    assert client.get(ME, headers=auth(user, login(client, user, NEW_PW))).status_code == 200


def test_a_session_ended_while_waiting_cannot_change_the_password(client, db):
    user = account(db)
    user_id, old_hash = user.id, user.hashed_password
    here = login(client, user, PW)
    results = []

    with engine.connect() as other:
        with other.begin():
            other.execute(
                text("UPDATE users SET token_version = token_version + 1 WHERE id = :u"),
                {"u": user_id},
            )
            thread = threading.Thread(
                target=lambda: results.append(change_password(client, user, token=here))
            )
            thread.start()
            wait_for_a_lock_waiter()
    thread.join(timeout=10)

    assert results[0].status_code == 401
    db.expire_all()
    assert user.hashed_password == old_hash
