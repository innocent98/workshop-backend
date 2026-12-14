"""Sign-up and recovery steps: the normal sequences work, out-of-state calls are refused.

The sequences mirror the mobile app's call order, including its retries and back navigation.
"""

import time
import uuid

import pytest

from app.api.v1.endpoints import auth as auth_endpoints
from app.core import attempt_limit
from app.core.rate_limit import limiter
from app.core.security import create_access_token, get_password_hash, verify_password
from app.core.token_blacklist import redis_client
from app.db.models.otp import OTP
from app.db.models.service import UserService
from app.db.models.user import User, UserType
from tests.factories import make_service, make_user

BASE = "/api/v1/auth"
PW = "First-password-1"
OTHER_PW = "Other-password-2"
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
    """Requests may name the address they come from; the default is the owner's."""
    monkeypatch.setattr(
        auth_endpoints,
        "get_remote_address",
        lambda request: request.headers.get("x-test-client", OWNER_IP),
        raising=False,
    )


@pytest.fixture(autouse=True)
def mail(monkeypatch):
    sent = []

    async def fake_otp(email, code, purpose="verification"):
        sent.append({"email": email, "code": code, "purpose": purpose})
        return True

    async def fake_welcome(email, name):
        return True

    monkeypatch.setattr("app.services.auth.send_otp_email", fake_otp)
    monkeypatch.setattr("app.services.auth.send_welcome_email", fake_welcome)
    return sent


@pytest.fixture(autouse=True)
def uploads(monkeypatch):
    saved = []

    async def fake_save(file, user_id):
        saved.append(user_id)
        return f"https://img.example.test/{user_id}.jpg"

    monkeypatch.setattr("app.services.auth.save_profile_picture", fake_save)
    return saved


@pytest.fixture
def google(monkeypatch):
    """Set the claims the next Google sign-in will carry."""

    def use(email, uid="google-uid-1", email_verified=True):
        claims = {"uid": uid, "email": email, "name": "G User", "email_verified": email_verified}
        monkeypatch.setattr(auth_endpoints, "verify_google_claims", lambda token: claims)

    return use


@pytest.fixture
def services(db):
    rows = [make_service(db), make_service(db)]
    db.commit()
    return [row.name for row in rows]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def personal_info(client, user_type="client", email="new@example.com", phone="08011112222"):
    res = client.post(
        f"{BASE}/register/personal-info",
        json={
            "full_name": "New Person",
            "email": email,
            "phone_number": phone,
            "user_type": user_type,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["user_id"]


def set_password(client, user_id, password=PW):
    return client.post(
        f"{BASE}/register/password",
        json={"user_id": str(user_id), "password": password, "confirm_password": password},
    )


def send_otp(client, user_id, email="new@example.com"):
    return client.post(f"{BASE}/register/send-otp", json={"user_id": str(user_id), "email": email})


def verify_otp(client, user_id, code):
    return client.post(
        f"{BASE}/register/verify-otp", json={"user_id": str(user_id), "otp_code": code}
    )


def select(client, user_id, names, user_type="client", headers=None):
    return client.post(
        f"{BASE}/register/services",
        json={"user_id": str(user_id), "user_type": user_type, "services": names},
        headers=headers,
    )


def profile(client, user_id, bio="Hello", picture=False, headers=None):
    files = {"profile_picture": ("a.jpg", b"x", "image/jpeg")} if picture else None
    return client.post(
        f"{BASE}/register/profile",
        data={"user_id": str(user_id), "bio": bio},
        files=files,
        headers=headers,
    )


def bearer(user_id):
    return {"Authorization": f"Bearer {create_access_token(data={'sub': str(user_id)})}"}


def wrong(code):
    return "000000" if code != "000000" else "111111"


def load(db, user_id):
    db.expire_all()
    return db.query(User).filter(User.id == uuid.UUID(str(user_id))).one()


def selected(db, user_id):
    db.expire_all()
    rows = db.query(UserService).filter(UserService.user_id == uuid.UUID(str(user_id))).all()
    return sorted(row.service.name for row in rows)


def account(db, *, verified=True, completed=True, password=PW, user_type=UserType.ARTISAN, **kw):
    user = make_user(db, user_type)
    # Request bodies are validated, and the factory's reserved domain is rejected there.
    user.email = f"account-{user.id.hex[:8]}@example.com"
    user.is_email_verified = verified
    user.registration_completed = completed
    user.hashed_password = get_password_hash(password) if password else None
    for key, value in kw.items():
        setattr(user, key, value)
    db.commit()
    return user


def signed_up_to_verified(client, mail, user_type="client"):
    user_id = personal_info(client, user_type)
    assert set_password(client, user_id).status_code == 200
    assert send_otp(client, user_id).status_code == 200
    assert verify_otp(client, user_id, mail[-1]["code"]).status_code == 200
    return user_id


# ---------------------------------------------------------------------------
# normal sequences
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("user_type", ["client", "artisan"])
def test_email_sign_up_sequence(client, db, mail, services, uploads, user_type):
    user_id = signed_up_to_verified(client, mail, user_type)
    assert select(client, user_id, services, user_type).status_code == 200
    done = profile(client, user_id, picture=True)
    assert done.status_code == 200, done.text
    assert done.json()["user"]["profile_picture_url"].endswith(f"{user_id}.jpg")

    again = profile(client, user_id, picture=True)  # the button tapped a second time
    assert again.status_code == 400 and "sign in" in again.json()["detail"]
    assert "user" not in again.json()

    login = client.post(f"{BASE}/login", json={"email": "new@example.com", "password": PW})
    assert login.status_code == 200, login.text
    assert selected(db, user_id) == sorted(services)
    assert load(db, user_id).registration_completed is True


@pytest.mark.parametrize("user_type", ["client", "artisan"])
def test_google_sign_up_sequence(client, db, google, services, user_type):
    google("g@example.com")
    res = client.post(f"{BASE}/google", json={"google_token": "t", "user_type": user_type})
    assert res.status_code == 200, res.text
    assert res.json()["is_new_user"] is True
    user_id = res.json()["user"]["id"]
    headers = {"Authorization": f"Bearer {res.json()['token']}"}

    assert select(client, user_id, services, user_type, headers).status_code == 200
    done = profile(client, user_id, picture=True, headers=headers)
    assert done.status_code == 200, done.text
    assert done.json()["user"]["email"] == "g@example.com"
    assert load(db, user_id).registration_completed is True


def test_retries_and_back_navigation(client, db, mail, services):
    user_id = personal_info(client)
    assert set_password(client, user_id, OTHER_PW).status_code == 200
    # Back to the password page before verifying: a different password is accepted.
    assert set_password(client, user_id, PW).status_code == 200
    assert send_otp(client, user_id).status_code == 200
    assert send_otp(client, user_id).status_code == 200  # resend
    assert verify_otp(client, user_id, mail[-1]["code"]).status_code == 200

    # Back to the password page after verifying: the same password is a no-op success.
    before = load(db, user_id).hashed_password
    assert set_password(client, user_id, PW).status_code == 200
    assert load(db, user_id).hashed_password == before
    # ...and the app then asks for a new code on the verification page.
    assert send_otp(client, user_id).status_code == 200
    assert verify_otp(client, user_id, mail[-1]["code"]).status_code == 200

    assert select(client, user_id, services[:1]).status_code == 200
    assert select(client, user_id, services).status_code == 200
    assert selected(db, user_id) == sorted(services)


# ---------------------------------------------------------------------------
# password step
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"verified": False},
        {"completed": False},
        {"verified": False, "completed": False, "is_active": False},
        {"completed": False, "password": None, "google_id": "g-1"},
    ],
    ids=["completed", "completed-unverified", "verified", "inactive", "google"],
)
def test_password_step_refused(client, db, state):
    user = account(db, **state)
    before = user.hashed_password
    res = set_password(client, user.id, OTHER_PW)
    assert res.status_code == 400, res.text
    assert load(db, user.id).hashed_password == before


def test_refusals_look_the_same_for_unknown_and_existing_accounts(client, db):
    user = account(db)
    unknown = uuid.uuid4()
    for call in (
        lambda uid: set_password(client, uid, OTHER_PW),
        lambda uid: select(client, uid, ["x"], "artisan"),
        lambda uid: profile(client, uid),
        lambda uid: send_otp(client, uid, user.email),
        lambda uid: verify_otp(client, uid, "123456"),
    ):
        existing, missing = call(user.id), call(unknown)
        assert (existing.status_code, existing.json()) == (missing.status_code, missing.json())


@pytest.mark.parametrize("verified", [True, False], ids=["verified", "unverified"])
def test_no_sign_up_step_touches_or_describes_a_finished_account(
    client, db, mail, services, uploads, verified
):
    user = account(db, verified=verified, bio="Original")
    before = (user.hashed_password, user.bio, user.is_email_verified, user.updated_at)

    for res in (
        set_password(client, user.id, PW),
        send_otp(client, user.id, user.email),
        verify_otp(client, user.id, "123456"),
        select(client, user.id, services, "artisan"),
        profile(client, user.id, picture=True),
        client.post(f"{BASE}/register/profile", data={"user_id": str(user.id)}),
    ):
        assert res.status_code == 400, res.text
        assert set(res.json()) == {"detail"}
        assert "sign in" in res.json()["detail"]

    after = load(db, user.id)
    assert (after.hashed_password, after.bio, after.is_email_verified, after.updated_at) == before
    assert selected(db, user.id) == []
    assert db.query(OTP).count() == 0
    assert mail == [] and uploads == []


def test_password_retry_after_verification_is_attempt_limited(client, db):
    user = account(db, completed=False)
    for _ in range(5):
        assert set_password(client, user.id, OTHER_PW).status_code == 400
    assert set_password(client, user.id, PW).status_code == 429


# ---------------------------------------------------------------------------
# services and profile steps
# ---------------------------------------------------------------------------


def _keep_one(db, user, name):
    from app.db.models.service import Service

    service = db.query(Service).filter(Service.name == name).one()
    db.add(UserService(user_id=user.id, service_id=service.id))
    db.commit()


@pytest.mark.parametrize(
    "state",
    [{}, {"verified": False, "completed": False}, {"completed": False, "is_active": False}],
    ids=["completed", "unverified", "inactive"],
)
def test_services_and_profile_refused(client, db, services, uploads, state):
    user = account(db, bio="Original", **state)
    _keep_one(db, user, services[0])

    assert select(client, user.id, services[1:], "artisan").status_code == 400
    assert profile(client, user.id, bio="Changed", picture=True).status_code == 400

    assert selected(db, user.id) == services[:1]
    assert load(db, user.id).bio == "Original"
    assert load(db, user.id).registration_completed is state.get("completed", True)
    assert uploads == []


@pytest.mark.parametrize("who", ["nobody", "someone-else", "junk", "signed-out"])
def test_google_account_steps_need_its_own_token(client, db, services, monkeypatch, who):
    user = account(db, completed=False, password=None, google_id="g-9", bio="Original")
    other = account(db)
    headers = {
        "nobody": None,
        "someone-else": bearer(other.id),
        "junk": {"Authorization": "Bearer not-a-token"},
        "signed-out": bearer(user.id),
    }[who]
    if who == "signed-out":
        monkeypatch.setattr("app.api.deps.is_token_blacklisted", lambda token: True)

    assert select(client, user.id, services, "artisan", headers).status_code == 400
    assert profile(client, user.id, bio="Changed", headers=headers).status_code == 400
    assert selected(db, user.id) == []
    assert load(db, user.id).bio == "Original"


def test_profile_contact_details_are_masked_without_a_token(client, db):
    user = account(db, completed=False, user_type=UserType.CLIENT)
    res = profile(client, user.id)
    assert res.status_code == 200, res.text
    body = res.json()["user"]
    assert body["email"] != user.email and body["email"].endswith("@example.com")
    assert body["phone_number"] != user.phone_number
    assert body["phone_number"].endswith(user.phone_number[-2:])


def test_unknown_service_name_is_rejected_and_selection_kept(client, db, services):
    user = account(db, completed=False)
    _keep_one(db, user, services[0])

    res = select(client, user.id, [services[1], "No such service"], "artisan")
    assert res.status_code == 400, res.text
    assert selected(db, user.id) == services[:1]

    res = client.put(f"{BASE}/me/services", json={"services": ["17"]}, headers=bearer(user.id))
    assert res.status_code == 400, res.text
    assert selected(db, user.id) == services[:1]


def test_repeated_service_names_are_stored_once(client, db, services):
    user = account(db, completed=False)
    assert select(client, user.id, services[:1] * 2, "artisan").status_code == 200
    assert selected(db, user.id) == services[:1]


def test_signed_in_user_can_still_replace_services(client, db, services):
    user = account(db)
    res = client.put(f"{BASE}/me/services", json={"services": services}, headers=bearer(user.id))
    assert res.status_code == 200, res.text
    assert selected(db, user.id) == sorted(services)


# ---------------------------------------------------------------------------
# verification codes
# ---------------------------------------------------------------------------


def test_send_and_resend_do_nothing_for_a_finished_account(client, db, mail):
    user = account(db)
    assert send_otp(client, user.id, user.email).status_code == 400

    res = client.post(
        f"{BASE}/resend-otp", json={"email": user.email, "type": "phone_verification"}
    )
    assert res.status_code == 200, res.text  # same answer as for an unknown address
    assert mail == []
    assert db.query(OTP).count() == 0


def test_resend_still_works_during_sign_up(client, db, mail):
    user = account(db, verified=False, completed=False)
    res = client.post(
        f"{BASE}/resend-otp", json={"email": user.email, "type": "phone_verification"}
    )
    assert res.status_code == 200
    assert len(mail) == 1


def test_email_mismatch_looks_like_any_other_refusal(client, db, mail):
    user = account(db, verified=False, completed=False)
    mismatch = send_otp(client, user.id, "someone@example.com")
    missing = send_otp(client, uuid.uuid4(), "someone@example.com")
    assert (mismatch.status_code, mismatch.json()) == (missing.status_code, missing.json())
    assert mail == []


def test_sign_up_code_guesses_are_capped_per_code(client, db, mail):
    user_id = personal_info(client)
    assert send_otp(client, user_id).status_code == 200
    code = mail[-1]["code"]
    for _ in range(5):
        assert verify_otp(client, user_id, wrong(code)).status_code == 400
    assert verify_otp(client, user_id, code).status_code == 400
    assert load(db, user_id).is_email_verified is False
    # A new code starts a new budget.
    assert send_otp(client, user_id).status_code == 200
    assert verify_otp(client, user_id, mail[-1]["code"]).status_code == 200


# ---------------------------------------------------------------------------
# password recovery
# ---------------------------------------------------------------------------


def _request_reset(client, email):
    res = client.post(f"{BASE}/forgot-password/send-code", json={"email": email})
    assert res.status_code == 200


def _from(ip):
    return {"x-test-client": ip}


def _other_clients(count):
    return [f"192.0.2.{n}" for n in range(1, count + 1)]


def _check_code(client, email, code, ip=OWNER_IP):
    return client.post(
        f"{BASE}/forgot-password/verify-code",
        json={"email": email, "code": code},
        headers=_from(ip),
    )


def test_password_recovery_sequence(client, db, mail):
    user = account(db)
    _request_reset(client, user.email)
    code = mail[-1]["code"]
    assert _check_code(client, user.email, wrong(code)).status_code == 400
    res = _check_code(client, user.email, code)
    assert res.status_code == 200, res.text
    res = client.post(
        f"{BASE}/forgot-password/reset",
        json={
            "email": user.email,
            "reset_token": res.json()["reset_token"],
            "new_password": OTHER_PW,
            "confirm_password": OTHER_PW,
        },
    )
    assert res.status_code == 200, res.text
    assert verify_password(OTHER_PW, load(db, user.id).hashed_password)


def test_guessing_one_reset_code_stays_capped(client, db, mail):
    user = account(db)
    _request_reset(client, user.email)
    code = mail[-1]["code"]
    for _ in range(5):
        assert _check_code(client, user.email, wrong(code)).status_code == 400
    for _ in range(3):
        assert _check_code(client, user.email, code).status_code == 400
    assert db.query(OTP).filter(OTP.user_id == user.id, OTP.is_used).count() == 0


def test_a_new_reset_code_does_not_restore_the_guess_budget(client, db, mail):
    user = account(db)
    for _ in range(4):
        _request_reset(client, user.email)
        for _ in range(5):
            assert _check_code(client, user.email, wrong(mail[-1]["code"])).status_code == 400
    _request_reset(client, user.email)
    assert _check_code(client, user.email, mail[-1]["code"]).status_code == 429
    assert db.query(OTP).filter(OTP.user_id == user.id, OTP.is_used.is_(False)).count() == 1


def test_a_new_sign_up_code_does_not_restore_the_guess_budget(client, db, mail):
    user_id = personal_info(client)
    for _ in range(4):
        assert send_otp(client, user_id).status_code == 200
        for _ in range(5):
            assert verify_otp(client, user_id, wrong(mail[-1]["code"])).status_code == 400
    assert send_otp(client, user_id).status_code == 200
    assert verify_otp(client, user_id, mail[-1]["code"]).status_code == 429
    assert load(db, user_id).is_email_verified is False


def _resend(client, email, otp_type):
    return client.post(f"{BASE}/resend-otp", json={"email": email, "type": otp_type})


def _send_code(client, email, ip=OWNER_IP):
    return client.post(
        f"{BASE}/forgot-password/send-code", json={"email": email}, headers=_from(ip)
    )


def test_reset_codes_are_capped_alike_for_any_address(client, db, mail):
    user = account(db)

    def answers(email):
        replies = [_send_code(client, email) for _ in range(10)]
        replies.append(_send_code(client, email))
        replies.append(_resend(client, email, "password_reset"))  # shares the same cap
        return [(res.status_code, res.json()) for res in replies]

    known = answers(user.email)
    assert [code for code, _ in known] == [200] * 10 + [429, 429]
    assert answers("nobody@example.com") == known
    assert len(mail) == 10
    # The refused requests left the last code usable.
    assert _check_code(client, user.email, mail[-1]["code"]).status_code == 200


def test_sign_up_codes_are_capped_across_both_routes(client, db, mail):
    user_id = personal_info(client)
    for _ in range(6):
        assert send_otp(client, user_id).status_code == 200
    for _ in range(4):
        assert _resend(client, "new@example.com", "phone_verification").status_code == 200
    assert send_otp(client, user_id).status_code == 429
    assert _resend(client, "new@example.com", "phone_verification").status_code == 429
    assert len(mail) == 10
    assert verify_otp(client, user_id, mail[-1]["code"]).status_code == 200


def test_a_code_that_was_not_sent_does_not_count(client, db, mail, monkeypatch):
    user_id = personal_info(client)

    async def undeliverable(email, code, purpose="verification"):
        return False

    with monkeypatch.context() as patch:
        patch.setattr("app.services.auth.send_otp_email", undeliverable)
        for _ in range(11):
            assert send_otp(client, user_id).status_code == 500
    assert send_otp(client, user_id).status_code == 200


def _let_the_window_pass():
    keys = list(redis_client.scan_iter("attempts:*"))
    assert keys and all(0 < redis_client.ttl(key) <= 24 * 3600 for key in keys)
    for key in keys:
        redis_client.pexpire(key, 1)
    time.sleep(0.05)


def test_the_owner_can_recover_after_the_window(client, db, mail):
    user = account(db)
    for _ in range(10):
        _request_reset(client, user.email)
    for _ in range(21):
        _check_code(client, user.email, wrong(mail[-1]["code"]))
    assert _check_code(client, user.email, mail[-1]["code"]).status_code == 429
    assert _send_code(client, user.email).status_code == 429

    _let_the_window_pass()

    _request_reset(client, user.email)
    assert _check_code(client, user.email, mail[-1]["code"]).status_code == 200


def test_reset_code_answers_match_for_unregistered_addresses(client, db, mail):
    user = account(db)
    _request_reset(client, user.email)
    guess = wrong(mail[-1]["code"])

    def answers(email):
        replies = [_check_code(client, email, guess) for _ in range(22)]
        return [(res.status_code, res.json()) for res in replies]

    known = answers(user.email)
    assert [code for code, _ in known] == [400] * 20 + [429, 429]
    assert answers("nobody@example.com") == known


def test_one_client_cannot_block_the_owners_code_checks(client, db, mail):
    user = account(db)
    _request_reset(client, user.email)
    for _ in range(40):
        _check_code(client, user.email, wrong(mail[-1]["code"]), ip=ATTACKER_IP)
    assert _check_code(client, user.email, "000000", ip=ATTACKER_IP).status_code == 429

    _request_reset(client, user.email)
    assert _check_code(client, user.email, mail[-1]["code"]).status_code == 200


def test_one_client_cannot_block_the_owners_code_requests(client, db, mail):
    user = account(db)
    replies = [_send_code(client, user.email, ip=ATTACKER_IP).status_code for _ in range(30)]
    assert replies == [200] * 10 + [429] * 20
    assert _send_code(client, user.email).status_code == 200


def test_guesses_against_an_address_are_capped_across_clients(client, db, mail):
    email = "nobody@example.com"
    first, *rest, last = _other_clients(11)
    # A refused client stops counting against the address.
    replies = [_check_code(client, email, "123456", ip=first).status_code for _ in range(50)]
    assert replies == [400] * 20 + [429] * 30
    for ip in rest:
        for _ in range(20):
            assert _check_code(client, email, "123456", ip=ip).status_code == 400
    assert _check_code(client, email, "123456", ip=last).status_code == 429


def test_codes_for_an_address_are_capped_across_clients(client, db, mail):
    user = account(db)
    first, *rest, last = _other_clients(11)
    for ip in [first, *rest]:
        for _ in range(10):
            assert _send_code(client, user.email, ip=ip).status_code == 200
    assert _send_code(client, user.email, ip=last).status_code == 429
    assert len(mail) == 100


def test_addresses_in_one_ipv6_site_share_a_budget(client, db, mail):
    for n in range(10):
        ip = f"2001:db8:1:{n:x}::1"  # a different /64 each time, all in one /48
        assert _send_code(client, "nobody@example.com", ip=ip).status_code == 200
    assert _send_code(client, "nobody@example.com", ip="2001:db8:1:ffff::1").status_code == 429
    assert _send_code(client, "nobody@example.com", ip="2001:db8:2::1").status_code == 200


def test_code_checks_refuse_alike_when_attempts_cannot_be_counted(client, db, mail, monkeypatch):
    user = account(db)
    _request_reset(client, user.email)
    monkeypatch.setattr(attempt_limit, "redis_client", None)
    known = _check_code(client, user.email, mail[-1]["code"])
    unknown = _check_code(client, "nobody@example.com", "123456")
    assert known.status_code == unknown.status_code == 503
    assert known.json() == unknown.json()
    known, unknown = _send_code(client, user.email), _send_code(client, "nobody@example.com")
    assert known.status_code == unknown.status_code == 503
    assert len(mail) == 1


def test_reset_code_checks_are_limited_per_client(client, db):
    limiter.enabled = True
    limiter.reset()
    try:
        for n in range(10):
            res = _check_code(client, f"nobody{n}@example.com", "123456")
            assert res.status_code == 400, res.text
        assert _check_code(client, "another@example.com", "123456").status_code == 429
    finally:
        limiter.reset()


def test_recovery_does_not_reveal_whether_an_email_is_registered(client, db):
    user = account(db)
    known = _check_code(client, user.email, "123456")
    unknown = _check_code(client, "nobody@example.com", "123456")
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())

    def reset(email):
        return client.post(
            f"{BASE}/forgot-password/reset",
            json={
                "email": email,
                "reset_token": "nope",
                "new_password": OTHER_PW,
                "confirm_password": OTHER_PW,
            },
        )

    known, unknown = reset(user.email), reset("nobody@example.com")
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())


# ---------------------------------------------------------------------------
# Google sign-in
# ---------------------------------------------------------------------------


def test_google_sign_in_needs_a_verified_email_claim(client, db, google):
    user = account(db)
    google(user.email, email_verified=False)
    res = client.post(f"{BASE}/google", json={"google_token": "t"})
    assert res.status_code == 401, res.text
    assert "token" not in res.json()
    assert load(db, user.id).google_id is None


def test_google_linking_an_unconfirmed_sign_up_discards_its_password(client, db, google):
    user = account(db, verified=False, completed=False)
    google(user.email)
    assert client.post(f"{BASE}/google", json={"google_token": "t"}).status_code == 200
    linked = load(db, user.id)
    assert linked.google_id == "google-uid-1"
    assert linked.is_email_verified is True
    assert linked.hashed_password is None


def test_google_linking_a_confirmed_account_keeps_its_password(client, db, google):
    user = account(db)
    google(user.email)
    assert client.post(f"{BASE}/google", json={"google_token": "t"}).status_code == 200
    assert verify_password(PW, load(db, user.id).hashed_password)
