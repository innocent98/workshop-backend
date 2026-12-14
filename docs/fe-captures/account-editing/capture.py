"""Walk the profile and email-change endpoints on the capture server and save every exchange."""

import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import httpx  # noqa: E402
import redis  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.security import create_access_token, get_password_hash  # noqa: E402
from app.db.base import import_models  # noqa: E402
from app.db.models.artisan_profile import ArtisanProfile  # noqa: E402
from app.db.models.otp import OTP  # noqa: E402
from app.db.models.user import User, UserType  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402

OUT = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:8027"
API = BASE + "/api/v1"
PW = "Placeholder-pw-1"
REQUEST = "/auth/me/email/change-request"
CONFIRM = "/auth/me/email/change-confirm"
n = 0
c = httpx.Client(timeout=30)


def redacted(data):
    if not isinstance(data, dict):
        return data
    hidden = {"token": "<jwt redacted>", "reset_token": "<reset token redacted>"}
    for field in ("password", "current_password", "new_password", "confirm_password"):
        hidden[field] = "<password redacted>"
    return {key: hidden.get(key, value) for key, value in data.items()}


def save(name, method, path, resp, req_body=None, note=None):
    global n
    n += 1
    try:
        body = resp.json()
    except Exception:
        body = resp.text
    shown = redacted(body)
    req_body = redacted(req_body)
    rec = {
        "request": {"method": method, "path": path, "body": req_body},
        "status": resp.status_code,
        "response": shown,
    }
    if note:
        rec["note"] = note
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps(rec, indent=2, default=str) + "\n")
    print(f"{n:02d} {method} {path} -> {resp.status_code} {name}")
    return body


def call(name, method, path, headers=None, body=None, note=None):
    resp = c.request(method, API + path, headers=headers, json=body)
    return save(name, method, path, resp, body, note)


def mk_user(db, name, email, phone, utype=UserType.CLIENT, password=PW, **fields):
    values = dict(
        full_name=name,
        email=email,
        phone_number=phone,
        user_type=utype,
        hashed_password=get_password_hash(password) if password else None,
        is_active=True,
        is_email_verified=True,
        registration_completed=True,
    )
    values.update(fields)
    user = User(**values)
    db.add(user)
    db.commit()
    if utype == UserType.ARTISAN:
        db.add(ArtisanProfile(user_id=user.id, specialization="Plumbing"))
        db.commit()
    return user.id


def bearer(user_id):
    return {"Authorization": "Bearer " + create_access_token({"sub": str(user_id)})}


def last_code():
    mail = c.get(BASE + "/__stub/mail").json()
    return re.search(r"Your code is: (\d{6})", mail[-1]["text"]).group(1)


def wrong(code):
    return "000000" if code != "000000" else "111111"


def reset_rate_limits():
    """Clear only the per-IP limiter keys, so the walk-through is not stopped by it."""
    r = redis.from_url(settings.REDIS_URL)
    for key in r.scan_iter("LIMITS:*"):
        r.delete(key)


def main():
    import_models()
    db = SessionLocal()
    mk_user(db, "Demo Customer", "customer@example.com", "+2348000000001")
    art = mk_user(db, "Demo Artisan", "artisan@example.com", "+2348000000002", UserType.ARTISAN)
    mk_user(db, "Other Person", "taken@example.com", "+2348000000003")
    googler = mk_user(
        db,
        "Google User",
        "googler@example.com",
        "g0123456789",
        password=None,
        google_id="g-demo-uid",
    )
    linked = mk_user(
        db, "Linked User", "linked@example.com", "+2348000000004", google_id="g-linked-uid"
    )
    admin = mk_user(db, "Demo Admin", "admin@example.com", "+2348000000005", is_admin=True)
    unfinished = mk_user(
        db,
        "Unfinished User",
        "unfinished@example.com",
        "+2348000000006",
        registration_completed=False,
    )
    spare = mk_user(db, "Spare User", "spare@example.com", "+2348000000007")
    checked = mk_user(
        db, "Checked Artisan", "checked@example.com", "+2348000000008", UserType.ARTISAN
    )
    db.query(ArtisanProfile).filter(ArtisanProfile.user_id == checked).update(
        {"is_verified": True, "verification_status": "verified", "verification_method": "dojah"}
    )
    mk_user(db, "Keeper User", "keeper@example.com", "+2348000000009")
    db.commit()
    db.close()

    login = call(
        "login",
        "POST",
        "/auth/login",
        body={"email": "customer@example.com", "password": PW},
    )
    h = {"Authorization": "Bearer " + login["token"]}

    # ---- profile editing ----
    me = "/profiles/customers/me"
    call("customer-get", "GET", me, h)
    call(
        "customer-update",
        "PUT",
        me,
        h,
        {"full_name": "  Ada Obi  ", "phone_number": "+234 803 123 4567", "bio": "Hello"},
    )
    call("customer-clear-bio", "PUT", me, h, {"bio": ""})
    call("phone-bad-format", "PUT", me, h, {"phone_number": "not-a-number"})
    call("phone-taken", "PUT", me, h, {"phone_number": "+2348000000003"})
    call("name-too-short", "PUT", me, h, {"full_name": "A"})
    call("email-in-profile-body-is-ignored", "PUT", me, h, {"email": "x@example.com"})
    call(
        "artisan-update",
        "PUT",
        "/profiles/artisans/me",
        bearer(art),
        {"full_name": "Chidi Eze", "phone_number": "08031234568", "bio": "Plumber"},
    )
    call(
        "google-account-placeholder-phone",
        "GET",
        me,
        bearer(googler),
        note="Google accounts hold a generated phone_number until the user adds one",
    )

    # ---- email change: refusals ----
    call("request-no-auth", "POST", REQUEST, body={"new_email": "new@example.com"})
    call("request-password-required", "POST", REQUEST, h, {"new_email": "new@example.com"})
    call(
        "request-wrong-password",
        "POST",
        REQUEST,
        h,
        {"new_email": "new@example.com", "password": "not-my-password"},
    )
    call(
        "request-same-email",
        "POST",
        REQUEST,
        h,
        {"new_email": "Customer@example.com", "password": PW},
    )
    call(
        "request-email-unavailable",
        "POST",
        REQUEST,
        h,
        {"new_email": "taken@example.com", "password": PW},
    )
    reset_rate_limits()
    call("request-invalid-email", "POST", REQUEST, h, {"new_email": "nope", "password": PW})
    call(
        "request-admin",
        "POST",
        REQUEST,
        bearer(admin),
        {"new_email": "a2@example.com", "password": PW},
    )
    call(
        "request-registration-incomplete",
        "POST",
        REQUEST,
        bearer(unfinished),
        {"new_email": "u2@example.com", "password": PW},
    )
    c.post(BASE + "/__stub/mail-fails", json={"fails": True})
    call(
        "request-send-failed",
        "POST",
        REQUEST,
        h,
        {"new_email": "new@example.com", "password": PW},
        "mail send forced to fail",
    )
    c.post(BASE + "/__stub/mail-fails", json={"fails": False})

    # ---- email change: happy path ----
    reset_rate_limits()
    call(
        "request-success",
        "POST",
        REQUEST,
        h,
        {"new_email": "New@Example.com", "password": PW},
    )
    code = last_code()
    call("confirm-wrong-code", "POST", CONFIRM, h, {"code": wrong(code)})
    call("confirm-badly-formed-code", "POST", CONFIRM, h, {"code": "12"})
    done = call("confirm-success", "POST", CONFIRM, h, {"code": code})
    call("old-token-after-change", "GET", me, h, note="token issued before the change")
    call("new-token-after-change", "GET", me, {"Authorization": "Bearer " + done["token"]})
    call(
        "login-old-email",
        "POST",
        "/auth/login",
        body={"email": "customer@example.com", "password": PW},
    )
    call(
        "login-new-email", "POST", "/auth/login", body={"email": "new@example.com", "password": PW}
    )
    notice = c.get(BASE + "/__stub/mail").json()[-1]
    n_mail = OUT / "mail-notice-to-old-address.json"
    n_mail.write_text(json.dumps(notice, indent=2) + "\n")

    # ---- Google-only account ----
    reset_rate_limits()
    g = bearer(googler)
    stub = BASE + "/__stub/google"
    now = int(time.time())
    target = {"new_email": "googler.new@example.com"}
    note = "Firebase verification STUBBED (not verified live against Firebase)"
    call("google-reauth-required", "POST", REQUEST, g, target)
    c.post(stub, json={"token": "stale", "claims": {"uid": "g-demo-uid", "auth_time": now - 3600}})
    call("google-stale-token", "POST", REQUEST, g, {**target, "google_token": "stale"}, note)
    c.post(stub, json={"token": "other", "claims": {"uid": "someone-else", "auth_time": now}})
    call("google-wrong-account", "POST", REQUEST, g, {**target, "google_token": "other"}, note)
    c.post(stub, json={"token": "fresh", "claims": {"uid": "g-demo-uid", "auth_time": now}})
    call("google-request-success", "POST", REQUEST, g, {**target, "google_token": "fresh"}, note)
    call("google-confirm-success", "POST", CONFIRM, g, {"code": last_code()}, note)

    # ---- password account with a Google link ----
    reset_rate_limits()
    hl = bearer(linked)
    call(
        "linked-request",
        "POST",
        REQUEST,
        hl,
        {"new_email": "linked.new@example.com", "password": PW},
    )
    call("linked-confirm-removes-google", "POST", CONFIRM, hl, {"code": last_code()})

    # ---- expiry and limits ----
    reset_rate_limits()
    hs = bearer(spare)
    body = {"new_email": "spare.new@example.com", "password": PW}
    c.post(API + REQUEST, headers=hs, json=body)
    code = last_code()
    db = SessionLocal()
    db.query(OTP).filter(OTP.user_id == spare, OTP.is_used.is_(False)).update(
        {"expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)}
    )
    db.commit()
    db.close()
    call("confirm-expired-code", "POST", CONFIRM, hs, {"code": code})

    for _ in range(12):
        reset_rate_limits()
        resp = c.post(API + REQUEST, headers=hs, json=body)
        if resp.status_code == 429:
            save("request-too-many-codes", "POST", REQUEST, resp, body, "per-account code budget")
            break

    reset_rate_limits()
    bad = {"new_email": "spare.other@example.com", "password": "not-my-password"}
    for _ in range(6):
        reset_rate_limits()
        resp = c.post(API + REQUEST, headers=hs, json=bad)
        if resp.status_code == 429:
            save("request-too-many-attempts", "POST", REQUEST, resp, bad, "after 5 wrong passwords")
            break

    reset_rate_limits()
    for _ in range(7):
        resp = c.post(API + REQUEST, headers=bearer(art), json={"new_email": "artisan@example.com"})
        if resp.status_code == 429:
            save("request-ip-rate-limit", "POST", REQUEST, resp, None, "per-IP limiter shape")
            break

    # ---- name lock ----
    hc = bearer(checked)
    art_me = "/profiles/artisans/me"
    call("verified-artisan-rename", "PUT", art_me, hc, {"full_name": "Another Name"})
    call("verified-artisan-rename-as-customer", "PUT", me, hc, {"full_name": "Another Name"})
    call(
        "verified-artisan-same-name-and-bio",
        "PUT",
        art_me,
        hc,
        {"full_name": "Checked Artisan", "bio": "Electrician"},
    )

    # ---- password change and reset ----
    reset_rate_limits()
    who = {"email": "keeper@example.com"}
    here = c.post(API + "/auth/login", json={**who, "password": PW}).json()["token"]
    elsewhere = c.post(API + "/auth/login", json={**who, "password": PW}).json()["token"]
    second = "Placeholder-pw-2"
    change = {"current_password": PW, "new_password": second, "confirm_password": second}
    path = "/auth/change-password"
    bh = {"Authorization": "Bearer " + here}
    call("change-password-wrong", "POST", path, bh, {**change, "current_password": "not-it-1"})
    changed = call("change-password", "POST", path, bh, change)
    call("change-password-old-token", "GET", me, bh)
    call("change-password-other-device", "GET", me, {"Authorization": "Bearer " + elsewhere})
    kept = {"Authorization": "Bearer " + changed["token"]}
    call("change-password-new-token", "GET", me, kept)

    call("reset-send-code", "POST", "/auth/forgot-password/send-code", body=who)
    verified = call(
        "reset-verify-code",
        "POST",
        "/auth/forgot-password/verify-code",
        body={**who, "code": last_code()},
    )
    third = "Placeholder-pw-3"
    reset = {
        **who,
        "reset_token": verified["reset_token"],
        "new_password": third,
        "confirm_password": third,
    }
    call("reset-password", "POST", "/auth/forgot-password/reset", body=reset)
    call("reset-old-token", "GET", me, kept)


if __name__ == "__main__":
    main()
