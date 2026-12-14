"""Changing the email address on a signed-in account."""

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.api.v1.endpoints import auth as auth_endpoints
from app.core import attempt_limit
from app.core.rate_limit import limiter
from app.core.security import create_access_token, get_password_hash
from app.core.token_blacklist import redis_client
from app.db.models.otp import OTP, OTPType
from app.db.models.password_reset import PasswordResetToken
from app.db.models.push_device import PushDevice, PushPlatform
from app.db.models.user import User, UserType
from tests.conftest import engine
from tests.factories import make_user

BASE = "/api/v1/auth"
REQUEST = f"{BASE}/me/email/change-request"
CONFIRM = f"{BASE}/me/email/change-confirm"
PW = "First-password-1"
NEW = "new.address@example.com"
OWNER_IP = "203.0.113.10"
ATTACKER_IP = "198.51.100.66"


@pytest.fixture(autouse=True)
def no_rate_limit():
    """The per-IP limiter is not under test; per-account attempt counters start empty."""
    limiter.enabled = False
    for key in redis_client.scan_iter("attempts:*"):
        redis_client.delete(key)
    yield
    limiter.enabled = True


@pytest.fixture(autouse=True)
def client_address(monkeypatch):
    monkeypatch.setattr(
        auth_endpoints,
        "get_remote_address",
        lambda request: request.headers.get("x-test-client", OWNER_IP),
    )


@pytest.fixture(autouse=True)
def mail(monkeypatch):
    sent = {"codes": [], "notices": [], "fail": False}

    async def fake_otp(email, code, purpose="verification"):
        if sent["fail"]:
            return False
        sent["codes"].append({"email": email, "code": code, "purpose": purpose})
        return True

    def fake_notice(email, new_email_masked):
        sent["notices"].append({"email": email, "new": new_email_masked})
        return True

    monkeypatch.setattr("app.services.auth.send_otp_email", fake_otp)
    monkeypatch.setattr(auth_endpoints, "send_email_changed_notice", fake_notice)
    return sent


@pytest.fixture
def google(monkeypatch):
    """Set the claims the next Google token will carry."""

    def use(uid="google-uid-1", email="user@gmail.com", auth_time=None):
        claims = {
            "uid": uid,
            "email": email,
            "email_verified": True,
            "auth_time": int(time.time()) if auth_time is None else auth_time,
        }
        monkeypatch.setattr(auth_endpoints, "verify_google_claims", lambda token: claims)

    return use


def account(db, *, password=PW, google_id=None, user_type=UserType.CLIENT, **fields) -> User:
    user = make_user(db, user_type)
    user.hashed_password = get_password_hash(password) if password else None
    user.google_id = google_id
    # The factory's .test addresses are rejected by request validation.
    user.email = f"holder-{user.id.hex[:8]}@example.com"
    for key, value in fields.items():
        setattr(user, key, value)
    db.commit()
    return user


def auth(user, token=None, ip=None) -> dict:
    headers = {
        "Authorization": f"Bearer {token or create_access_token({'sub': str(user.id)})}",
    }
    if ip:
        headers["x-test-client"] = ip
    return headers


def request_change(client, user, new_email=NEW, ip=None, token=None, **body):
    body.setdefault("password", PW)
    return client.post(
        REQUEST, headers=auth(user, token, ip), json={"new_email": new_email, **body}
    )


def confirm(client, user, code, ip=None, token=None):
    return client.post(CONFIRM, headers=auth(user, token, ip), json={"code": code})


def stored(db, user) -> User:
    db.expire_all()
    return db.get(User, user.id)


def error_code(res):
    detail = res.json()["detail"]
    return detail.get("code") if isinstance(detail, dict) else None


def wrong(code: str) -> str:
    return "000000" if code != "000000" else "111111"


# ---------------------------------------------------------------------------
# requesting a change
# ---------------------------------------------------------------------------


def test_requires_sign_in(client, mail):
    assert client.post(REQUEST, json={"new_email": NEW, "password": PW}).status_code == 403
    assert client.post(CONFIRM, json={"code": "123456"}).status_code == 403
    assert not mail["codes"]


def test_code_goes_to_the_new_address_and_nothing_changes_yet(client, db, mail):
    user = account(db)
    old = user.email

    res = request_change(client, user, "  New.Address@Example.com ")

    assert res.status_code == 200, res.text
    assert [m["email"] for m in mail["codes"]] == [NEW]
    assert mail["codes"][0]["purpose"] == "email_change"
    assert not mail["notices"]
    assert stored(db, user).email == old


@pytest.mark.parametrize(
    "body,status_code,code",
    [
        ({"password": None}, 400, "password_required"),
        ({"password": "wrong-password"}, 403, "invalid_password"),
    ],
)
def test_password_is_required(client, db, mail, body, status_code, code):
    user = account(db)

    res = request_change(client, user, **body)

    assert (res.status_code, error_code(res)) == (status_code, code)
    assert not mail["codes"]


def test_wrong_passwords_are_capped_per_account(client, db, mail):
    user = account(db)
    for i in range(5):
        assert request_change(client, user, password="nope", ip=f"10.0.0.{i}").status_code == 403

    res = request_change(client, user)

    assert (res.status_code, error_code(res)) == (429, "too_many_attempts")
    assert not mail["codes"]


def test_google_account_needs_a_fresh_sign_in_of_the_same_user(client, db, mail, google):
    user = account(db, password=None, google_id="google-uid-1")

    res = request_change(client, user, password=None)
    assert (res.status_code, error_code(res)) == (400, "reauth_required")

    google(uid="someone-else")
    res = request_change(client, user, password=None, google_token="t")
    assert (res.status_code, error_code(res)) == (403, "invalid_reauth")

    google(auth_time=int(time.time()) - 3600)
    res = request_change(client, user, password=None, google_token="t")
    assert (res.status_code, error_code(res)) == (403, "reauth_required")
    assert not mail["codes"]

    google()
    res = request_change(client, user, password=None, google_token="t")
    assert res.status_code == 200, res.text


def test_current_address_is_refused(client, db, mail):
    user = account(db)

    res = request_change(client, user, user.email.upper())

    assert (res.status_code, error_code(res)) == (400, "same_email")
    assert not mail["codes"]


def test_address_in_use_is_refused_without_naming_the_holder(client, db, mail):
    user = account(db)
    holder = account(db, full_name="Holder Person")

    res = request_change(client, user, holder.email.upper())

    assert (res.status_code, error_code(res)) == (409, "email_unavailable")
    assert "Holder" not in res.text and holder.email not in res.text.lower()
    assert not mail["codes"]


def test_probing_addresses_is_capped(client, db):
    user = account(db)
    holder = account(db)
    for _ in range(10):
        assert request_change(client, user, holder.email).status_code == 409

    assert request_change(client, user, "free@example.com").status_code == 429


def test_codes_are_capped_per_caller_without_locking_out_the_owner(client, db):
    user = account(db)
    for _ in range(10):
        assert request_change(client, user, ip=ATTACKER_IP).status_code == 200

    assert request_change(client, user, ip=ATTACKER_IP).status_code == 429
    assert request_change(client, user, ip=OWNER_IP).status_code == 200


def test_admin_account_is_refused(client, db, mail):
    user = account(db, is_admin=True)

    res = request_change(client, user)

    assert (res.status_code, error_code(res)) == (409, "admin_account")
    assert not mail["codes"]


def test_unfinished_sign_up_is_refused(client, db, mail):
    user = account(db, registration_completed=False)

    res = request_change(client, user)

    assert (res.status_code, error_code(res)) == (409, "registration_incomplete")
    assert not mail["codes"]


def test_failed_send_leaves_no_code_and_costs_no_budget(client, db, mail):
    user = account(db)
    mail["fail"] = True
    for _ in range(12):
        res = request_change(client, user)
        assert (res.status_code, error_code(res)) == (503, "email_send_failed")

    assert db.query(OTP).count() == 0
    mail["fail"] = False
    assert request_change(client, user).status_code == 200


def test_refused_when_attempts_cannot_be_counted(client, db, mail, monkeypatch):
    user = account(db)
    monkeypatch.setattr(attempt_limit, "redis_client", None)

    res = request_change(client, user)

    assert res.status_code == 503
    assert not mail["codes"]


# ---------------------------------------------------------------------------
# confirming
# ---------------------------------------------------------------------------


def start_change(client, user, mail, new_email=NEW, **body) -> str:
    res = request_change(client, user, new_email, **body)
    assert res.status_code == 200, res.text
    return mail["codes"][-1]["code"]


def test_confirm_changes_the_address_and_notifies_the_old_one(client, db, mail):
    user = account(db)
    old = user.email
    code = start_change(client, user, mail)

    res = confirm(client, user, code)

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["user"]["email"] == NEW
    assert body["google_sign_in_removed"] is False
    assert stored(db, user).email == NEW
    assert mail["notices"] == [{"email": old, "new": "n***@example.com"}]
    login = client.post(f"{BASE}/login", json={"email": NEW, "password": PW})
    assert login.status_code == 200, login.text
    assert client.post(f"{BASE}/login", json={"email": old, "password": PW}).status_code == 401


def test_other_sessions_end_and_the_new_token_works(client, db, mail):
    user = account(db)
    other_device = create_access_token({"sub": str(user.id)})
    code = start_change(client, user, mail)

    new_token = confirm(client, user, code).json()["token"]

    assert client.get(f"{BASE}/me/services", headers=auth(user, other_device)).status_code == 401
    assert client.get(f"{BASE}/me/services", headers=auth(user, new_token)).status_code == 200
    login = client.post(f"{BASE}/login", json={"email": NEW, "password": PW})
    fresh = login.json()["token"]
    assert client.get(f"{BASE}/me/services", headers=auth(user, fresh)).status_code == 200


def test_code_works_only_once(client, db, mail):
    user = account(db)
    code = start_change(client, user, mail)
    token = confirm(client, user, code).json()["token"]

    res = confirm(client, user, code, token=token)

    assert (res.status_code, error_code(res)) == (400, "invalid_code")


def test_wrong_code_is_refused_and_the_code_dies_after_five(client, db, mail):
    user = account(db)
    old = user.email
    code = start_change(client, user, mail)

    for _ in range(5):
        res = confirm(client, user, wrong(code))
        assert (res.status_code, error_code(res)) == (400, "invalid_code")
    res = confirm(client, user, code)

    assert (res.status_code, error_code(res)) == (400, "invalid_code")
    assert stored(db, user).email == old


def test_guesses_are_capped_per_caller_across_codes(client, db, mail):
    user = account(db)
    for _ in range(4):
        code = start_change(client, user, mail)
        for _ in range(5):
            assert confirm(client, user, wrong(code), ip=ATTACKER_IP).status_code == 400
    code = start_change(client, user, mail)

    assert confirm(client, user, code, ip=ATTACKER_IP).status_code == 429
    assert confirm(client, user, code, ip=OWNER_IP).status_code == 200


def test_expired_code_is_refused(client, db, mail):
    user = account(db)
    old = user.email
    code = start_change(client, user, mail)
    db.query(OTP).update({"expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)})
    db.commit()

    res = confirm(client, user, code)

    assert (res.status_code, error_code(res)) == (400, "code_expired")
    assert stored(db, user).email == old


def test_a_new_request_retires_the_previous_code(client, db, mail):
    user = account(db)
    first = start_change(client, user, mail, "first@example.com")
    second = start_change(client, user, mail, "second@example.com")

    if first != second:
        assert confirm(client, user, first).status_code == 400
    assert confirm(client, user, second).status_code == 200
    assert stored(db, user).email == "second@example.com"


def test_address_taken_before_confirming_is_refused(client, db, mail):
    user = account(db)
    old = user.email
    code = start_change(client, user, mail)
    account(db, email=NEW)

    res = confirm(client, user, code)

    assert (res.status_code, error_code(res)) == (409, "email_unavailable")
    assert stored(db, user).email == old
    assert not mail["notices"]


def test_linked_google_sign_in_is_removed_when_there_is_a_password(client, db, mail, google):
    user = account(db, google_id="google-uid-1")
    old = user.email
    code = start_change(client, user, mail)

    res = confirm(client, user, code)

    assert res.json()["google_sign_in_removed"] is True
    assert stored(db, user).google_id is None
    google(uid="google-uid-1", email=old)
    again = client.post(f"{BASE}/google", json={"google_token": "t"})
    assert again.status_code == 400, again.text  # no account: a new sign-up needs a user type


def test_google_only_account_keeps_its_google_sign_in(client, db, mail, google):
    user = account(db, password=None, google_id="google-uid-1")
    google()
    code = start_change(client, user, mail, password=None, google_token="t")

    res = confirm(client, user, code)

    assert res.json()["google_sign_in_removed"] is False
    again = client.post(f"{BASE}/google", json={"google_token": "t"})
    assert again.status_code == 200, again.text
    assert again.json()["user"]["id"] == str(user.id)
    token = again.json()["token"]
    assert client.get(f"{BASE}/me/services", headers=auth(user, token)).status_code == 200


def test_outstanding_recovery_tokens_stop_working(client, db, mail):
    user = account(db)
    db.add(
        PasswordResetToken(
            user_id=user.id,
            reset_token="issued-to-the-old-address",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
        )
    )
    db.commit()
    code = start_change(client, user, mail)
    assert confirm(client, user, code).status_code == 200

    res = client.post(
        f"{BASE}/forgot-password/reset",
        json={
            "email": NEW,
            "reset_token": "issued-to-the-old-address",
            "new_password": "Another-password-3",
            "confirm_password": "Another-password-3",
        },
    )

    assert res.status_code == 400


def test_changing_the_password_cancels_a_pending_change(client, db, mail):
    user = account(db)
    old = user.email
    code = start_change(client, user, mail)
    res = client.post(
        f"{BASE}/change-password",
        headers=auth(user),
        json={
            "current_password": PW,
            "new_password": "Another-password-3",
            "confirm_password": "Another-password-3",
        },
    )
    assert res.status_code == 200, res.text

    res = confirm(client, user, code, token=res.json()["token"])

    assert (res.status_code, error_code(res)) == (400, "invalid_code")
    assert stored(db, user).email == old


def test_other_accounts_codes_do_not_work(client, db, mail):
    user = account(db)
    other = account(db)
    code = start_change(client, user, mail)

    assert confirm(client, other, code).status_code == 400
    live = db.query(OTP).filter(OTP.otp_type == OTPType.EMAIL_CHANGE, OTP.is_used.is_(False))
    assert live.count() == 1


def test_no_row_is_locked_while_the_mail_is_sending(client, db, mail, monkeypatch):
    """A second request must not be able to wait on a row held across the send."""
    user = account(db)
    start_change(client, user, mail)

    async def send_and_probe(email, code, purpose="verification"):
        with engine.begin() as other:
            other.execute(
                text("SELECT id FROM otps WHERE user_id = :u FOR UPDATE NOWAIT"), {"u": user.id}
            )
        return True

    monkeypatch.setattr("app.services.auth.send_otp_email", send_and_probe)

    assert request_change(client, user, "second@example.com").status_code == 200


def test_password_guesses_share_one_budget_with_change_password(client, db, mail):
    """Adding this endpoint must not give a token holder more guesses."""
    user = account(db)
    for _ in range(5):
        client.post(
            f"{BASE}/change-password",
            headers=auth(user),
            json={
                "current_password": "wrong-password",
                "new_password": "Another-password-3",
                "confirm_password": "Another-password-3",
            },
        )

    res = request_change(client, user)

    assert (res.status_code, error_code(res)) == (429, "too_many_attempts")
    assert not mail["codes"]


def test_a_refused_confirmation_releases_the_row_at_once(client, db, mail):
    """Waiting for request teardown would let an async write stall the worker."""
    user = account(db)
    code = start_change(client, user, mail)

    assert confirm(client, user, wrong(code)).status_code == 400

    with engine.begin() as other:
        other.execute(text("SELECT id FROM users WHERE id = :u FOR UPDATE NOWAIT"), {"u": user.id})


def test_a_password_change_during_the_send_voids_the_request(client, db, mail, monkeypatch):
    user = account(db)

    async def send_while_the_password_changes(email, code, purpose="verification"):
        with engine.begin() as other:
            other.execute(
                text("UPDATE users SET hashed_password = :h WHERE id = :u"),
                {"h": get_password_hash("Changed-password-9"), "u": user.id},
            )
        return True

    monkeypatch.setattr("app.services.auth.send_otp_email", send_while_the_password_changes)

    res = request_change(client, user)

    assert (res.status_code, error_code(res)) == (409, "request_superseded")
    assert db.query(OTP).count() == 0


def device(db, user, token) -> PushDevice:
    row = PushDevice(user_id=user.id, fcm_token=token, platform=PushPlatform.ANDROID)
    db.add(row)
    db.commit()
    return row


def test_the_change_deactivates_this_accounts_push_devices(client, db, mail):
    user, other = account(db), account(db)
    mine, theirs = device(db, user, "fcm-mine"), device(db, other, "fcm-theirs")
    code = start_change(client, user, mail)

    assert confirm(client, user, wrong(code)).status_code == 400
    db.refresh(mine)
    assert mine.is_active

    assert confirm(client, user, code).status_code == 200
    db.refresh(mine)
    db.refresh(theirs)
    assert (mine.is_active, theirs.is_active) == (False, True)


@pytest.mark.parametrize(
    "committed_meanwhile",
    [
        "UPDATE users SET email = 'moved@example.com' WHERE id = :u",
        "UPDATE password_reset_tokens SET is_used = true WHERE user_id = :u",
    ],
    ids=["email-changed", "token-retired"],
)
def test_a_reset_waits_for_a_change_in_progress_and_then_rechecks(client, db, committed_meanwhile):
    user = account(db)
    user_id, email, old_hash = user.id, user.email, user.hashed_password
    db.add(
        PasswordResetToken(
            user_id=user_id,
            reset_token="issued-before",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
        )
    )
    db.commit()
    results = []

    def reset():
        results.append(
            client.post(
                f"{BASE}/forgot-password/reset",
                json={
                    "email": email,
                    "reset_token": "issued-before",
                    "new_password": "Another-password-3",
                    "confirm_password": "Another-password-3",
                },
            )
        )

    with engine.connect() as change:
        with change.begin():
            change.execute(text("SELECT id FROM users WHERE id = :u FOR UPDATE"), {"u": user_id})
            change.execute(text(committed_meanwhile), {"u": user_id})
            thread = threading.Thread(target=reset)
            thread.start()
            wait_for_a_lock_waiter()
    thread.join(timeout=10)

    assert results[0].status_code == 400
    db.expire_all()
    assert db.get(User, user_id).hashed_password == old_hash


def wait_for_a_lock_waiter():
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    deadline = time.time() + 10
    while time.time() < deadline:
        with engine.connect() as probe:
            if probe.execute(waiting).scalar():
                return
        time.sleep(0.05)
    raise AssertionError("the reset never reached the locked row")


def test_a_refused_reset_releases_the_row_at_once(client, db):
    user = account(db)

    res = client.post(
        f"{BASE}/forgot-password/reset",
        json={
            "email": user.email,
            "reset_token": "never-issued",
            "new_password": "Another-password-3",
            "confirm_password": "Another-password-3",
        },
    )

    assert res.status_code == 400
    with engine.begin() as other:
        other.execute(text("SELECT id FROM users WHERE id = :u FOR UPDATE NOWAIT"), {"u": user.id})
