# FE integration guide: account editing and email change

Every body and status below is copied from a real response of the running app. The captures are in
`docs/fe-captures/account-editing/` (`capture_server.py` runs the app, `capture.py` walks it). Two
things were stand-ins: **outgoing mail** (the SMTP send is recorded, not sent) and **Google token
verification**. IDs, emails and phone numbers are fake demo data;
tokens and passwords are replaced by `<... redacted>` markers. All paths are under `/api/v1`.

## What this covers

| Screen | Endpoint |
|---|---|
| Client "Edit Profile" (name, phone, bio) | `PUT /profiles/customers/me` |
| Artisan "Edit Profile" (name, phone, bio, work details) | `PUT /profiles/artisans/me` |
| "Change email", step 1 | `POST /auth/me/email/change-request` |
| "Change email", step 2 | `POST /auth/me/email/change-confirm` |
| Change password | `POST /auth/change-password` |
| Forgot password | `POST /auth/forgot-password/...` |

All but the forgot-password calls need `Authorization: Bearer <token>`.

## Profile editing

Send only what changes. `full_name`: 2 to 255 characters after trimming. `phone_number`: 10 to 20
characters; a **changed** number must be digits with an optional leading `+`, spaces, brackets or
hyphens, with at least 10 digits, and not used by another account. `bio`: up to 1000 characters;
send `""` to clear it (omitting it or sending `null` leaves it as it is). `email` in the body is
ignored. There is no SMS verification of phone numbers.

Update:

`PUT /profiles/customers/me` -> **200** (`03-customer-update.json`)

```json
// request
{"full_name": "  Ada Obi  ", "phone_number": "+234 803 123 4567", "bio": "Hello"}
// response
{
  "id": "7d9ce877-7364-40c4-9385-5a8444f664d0",
  "full_name": "Ada Obi",
  "email": "customer@example.com",
  "phone_number": "+234 803 123 4567",
  "profile_picture_url": null,
  "bio": "Hello",
  "location_address": null,
  "location_latitude": null,
  "location_longitude": null,
  "is_email_verified": true,
  "is_active": true,
  "created_at": "2026-12-14T18:59:31.845818Z"
}
```

Clearing the bio:

`PUT /profiles/customers/me` -> **200** (`04-customer-clear-bio.json`)

```json
// request
{"bio": ""}
// response
{
  "id": "7d9ce877-7364-40c4-9385-5a8444f664d0",
  "full_name": "Ada Obi",
  "email": "customer@example.com",
  "phone_number": "+234 803 123 4567",
  "profile_picture_url": null,
  "bio": null,
  "location_address": null,
  "location_latitude": null,
  "location_longitude": null,
  "is_email_verified": true,
  "is_active": true,
  "created_at": "2026-12-14T18:59:31.845818Z"
}
```

`email` in the body changes nothing:

`PUT /profiles/customers/me` -> **200** (`08-email-in-profile-body-is-ignored.json`)

```json
// request
{"email": "x@example.com"}
// response
{
  "id": "7d9ce877-7364-40c4-9385-5a8444f664d0",
  "full_name": "Ada Obi",
  "email": "customer@example.com",
  "phone_number": "+234 803 123 4567",
  "profile_picture_url": null,
  "bio": null,
  "location_address": null,
  "location_latitude": null,
  "location_longitude": null,
  "is_email_verified": true,
  "is_active": true,
  "created_at": "2026-12-14T18:59:31.845818Z"
}
```

Artisan update (same three fields, plus the work details that already existed; `service_radius_km`
may be `null`, meaning no limit):

`PUT /profiles/artisans/me` -> **200** (`09-artisan-update.json`)

```json
// request
{"full_name": "Chidi Eze", "phone_number": "08031234568", "bio": "Plumber"}
// response
{
  "id": "79ce8e29-55fc-4bef-8903-1d93b8ab2d00",
  "full_name": "Chidi Eze",
  "email": "artisan@example.com",
  "phone_number": "08031234568",
  "profile_picture_url": null,
  "bio": "Plumber",
  "user_type": "artisan",
  "location_address": null,
  "service_radius_km": null,
  "hourly_rate_min": null,
  "hourly_rate_max": null,
  "years_of_experience": null,
  "specialization": "Plumbing",
  "is_verified": false,
  "verified_at": null,
  "verification_status": "unverified",
  "availability_status": "available",
  "average_rating": 0.0,
  "total_ratings": 0,
  "total_jobs_completed": 0,
  "response_time_avg_minutes": null,
  "acceptance_rate": 0.0,
  "created_at": "2026-12-14T18:59:31.873022Z"
}
```

Errors. Note the three different shapes of `detail`:

`PUT /profiles/customers/me` -> **400** (`05-phone-bad-format.json`)

```json
// request
{"phone_number": "not-a-number"}
// response
{
  "detail": "Enter a valid phone number"
}
```

`PUT /profiles/customers/me` -> **400** (`06-phone-taken.json`)

```json
// request
{"phone_number": "+2348000000003"}
// response
{
  "detail": "Phone number already registered"
}
```

`PUT /profiles/customers/me` -> **422** (`07-name-too-short.json`)

```json
// request
{"full_name": "A"}
// response
{
  "detail": [
    {
      "type": "string_too_short",
      "loc": [
        "body",
        "full_name"
      ],
      "msg": "String should have at least 2 characters",
      "input": "A",
      "ctx": {
        "min_length": 2
      }
    }
  ]
}
```

### Trap: placeholder phone numbers

An account created with Google has a generated `phone_number` (`g` followed by 10 hex characters)
until the user adds one. Show it as "not added", start the phone field empty, and do not require a
number on that account. Sending the unchanged placeholder back is accepted.

`GET /profiles/customers/me` -> **200** (`10-google-account-placeholder-phone.json`)

```json
{
  "id": "0c7d80fb-1190-4f8a-96f8-1b584161fc7c",
  "full_name": "Google User",
  "email": "googler@example.com",
  "phone_number": "g0123456789",
  "profile_picture_url": null,
  "bio": null,
  "location_address": null,
  "location_latitude": null,
  "location_longitude": null,
  "is_email_verified": true,
  "is_active": true,
  "created_at": "2026-12-14T18:59:32.526844Z"
}
```

### Verified artisans cannot change their name

Once identity verification has passed (`is_verified` is `true` on the artisan profile, including
artisans verified before verification existed), a different `full_name` is refused on both profile
routes with `409` and a plain-string `detail`. Show the field read-only with "Contact support to
change your name" and leave `full_name` out. Sending the current name unchanged is accepted, and
phone and bio stay editable.

`PUT /profiles/artisans/me` -> **409** (`39-verified-artisan-rename.json`)

```json
// request
{"full_name": "Another Name"}
// response
{
  "detail": "Your name can't be changed after identity verification. Contact support to change your name."
}
```

`PUT /profiles/customers/me` -> **409** (`40-verified-artisan-rename-as-customer.json`)

```json
// request
{"full_name": "Another Name"}
// response
{
  "detail": "Your name can't be changed after identity verification. Contact support to change your name."
}
```

`PUT /profiles/artisans/me` -> **200** (`41-verified-artisan-same-name-and-bio.json`)

```json
// request
{"full_name": "Checked Artisan", "bio": "Electrician"}
// response
{
  "id": "60685cdd-93ad-43c8-a4fb-a88e95b34dd0",
  "full_name": "Checked Artisan",
  "email": "checked@example.com",
  "phone_number": "+2348000000008",
  "profile_picture_url": null,
  "bio": "Electrician",
  "user_type": "artisan",
  "location_address": null,
  "service_radius_km": null,
  "hourly_rate_min": null,
  "hourly_rate_max": null,
  "years_of_experience": null,
  "specialization": "Plumbing",
  "is_verified": true,
  "verified_at": null,
  "verification_status": "verified",
  "availability_status": "available",
  "average_rating": 0.0,
  "total_ratings": 0,
  "total_jobs_completed": 0,
  "response_time_avg_minutes": null,
  "acceptance_rate": 0.0,
  "created_at": "2026-12-14T18:59:33.775505Z"
}
```

## Change email

```
[new address + password or Google] --change-request--> code emailed to the NEW address
                                                            |
                                  [6-digit code] --change-confirm--> email changed
```

- Nothing changes until step 2 succeeds. A code lasts 10 minutes; asking again retires the previous
  one. There is no polling.
- **Re-authentication** matches account deletion: accounts with a password send `password`;
  Google-only accounts send a fresh Firebase ID token in `google_token` (signed in within 5
  minutes). Send neither first; `reauth_required` tells you it is a Google-only account.
- Changing or resetting the password cancels a pending change.

### Step 1

`POST /auth/me/email/change-request` -> **200** (`20-request-success.json`)

```json
// request
{"new_email": "New@Example.com", "password": "<password redacted>"}
// response
{
  "success": true,
  "message": "We sent a 6-digit code to your new email address.",
  "new_email": "new@example.com",
  "expires_in_seconds": 600,
  "retry_after": 60
}
```

Google-only account (Firebase verification stubbed):

`POST /auth/me/email/change-request` -> **400** (`28-google-reauth-required.json`)

```json
// request
{"new_email": "googler.new@example.com"}
// response
{
  "detail": {
    "code": "reauth_required",
    "message": "Sign in with Google again to change your email."
  }
}
```

`POST /auth/me/email/change-request` -> **403** (`29-google-stale-token.json`)

```json
// request
{"new_email": "googler.new@example.com", "google_token": "stale"}
// response
{
  "detail": {
    "code": "reauth_required",
    "message": "Sign in with Google again to change your email."
  }
}
```

`POST /auth/me/email/change-request` -> **403** (`30-google-wrong-account.json`)

```json
// request
{"new_email": "googler.new@example.com", "google_token": "other"}
// response
{
  "detail": {
    "code": "invalid_reauth",
    "message": "That Google account does not match this account."
  }
}
```

`POST /auth/me/email/change-request` -> **200** (`31-google-request-success.json`)

```json
// request
{"new_email": "googler.new@example.com", "google_token": "fresh"}
// response
{
  "success": true,
  "message": "We sent a 6-digit code to your new email address.",
  "new_email": "googler.new@example.com",
  "expires_in_seconds": 600,
  "retry_after": 60
}
```

Refusals:

`POST /auth/me/email/change-request` -> **403** (`11-request-no-auth.json`)

```json
// request
{"new_email": "new@example.com"}
// response
{
  "detail": "Not authenticated"
}
```

`POST /auth/me/email/change-request` -> **400** (`12-request-password-required.json`)

```json
// request
{"new_email": "new@example.com"}
// response
{
  "detail": {
    "code": "password_required",
    "message": "Enter your password to change your email."
  }
}
```

`POST /auth/me/email/change-request` -> **403** (`13-request-wrong-password.json`)

```json
// request
{"new_email": "new@example.com", "password": "<password redacted>"}
// response
{
  "detail": {
    "code": "invalid_password",
    "message": "The password is incorrect."
  }
}
```

`POST /auth/me/email/change-request` -> **400** (`14-request-same-email.json`)

```json
// request
{"new_email": "Customer@example.com", "password": "<password redacted>"}
// response
{
  "detail": {
    "code": "same_email",
    "message": "That is already your email address."
  }
}
```

`POST /auth/me/email/change-request` -> **409** (`15-request-email-unavailable.json`)

```json
// request
{"new_email": "taken@example.com", "password": "<password redacted>"}
// response
{
  "detail": {
    "code": "email_unavailable",
    "message": "That email address can't be used. Please try a different one."
  }
}
```

`POST /auth/me/email/change-request` -> **422** (`16-request-invalid-email.json`)

```json
// request
{"new_email": "nope", "password": "<password redacted>"}
// response
{
  "detail": [
    {
      "type": "value_error",
      "loc": [
        "body",
        "new_email"
      ],
      "msg": "value is not a valid email address: An email address must have an @-sign.",
      "input": "nope",
      "ctx": {
        "reason": "An email address must have an @-sign."
      }
    }
  ]
}
```

`POST /auth/me/email/change-request` -> **409** (`17-request-admin.json`)

```json
// request
{"new_email": "a2@example.com", "password": "<password redacted>"}
// response
{
  "detail": {
    "code": "admin_account",
    "message": "Admin accounts cannot change email in the app."
  }
}
```

`POST /auth/me/email/change-request` -> **409** (`18-request-registration-incomplete.json`)

```json
// request
{"new_email": "u2@example.com", "password": "<password redacted>"}
// response
{
  "detail": {
    "code": "registration_incomplete",
    "message": "Please finish signing up first."
  }
}
```

`POST /auth/me/email/change-request` -> **503** (`19-request-send-failed.json`)

```json
// request
{"new_email": "new@example.com", "password": "<password redacted>"}
// response
{
  "detail": {
    "code": "email_send_failed",
    "message": "We couldn't send the code. Your email is unchanged. Please try again."
  }
}
```

Limits. **Three different 429 shapes**:

`POST /auth/me/email/change-request` -> **429** (`36-request-too-many-codes.json`)

```json
// request
{"new_email": "spare.new@example.com", "password": "<password redacted>"}
// response
{
  "detail": "Too many codes requested. Please try again later."
}
```

`POST /auth/me/email/change-request` -> **429** (`37-request-too-many-attempts.json`)

```json
// request
{"new_email": "spare.other@example.com", "password": "<password redacted>"}
// response
{
  "detail": {
    "code": "too_many_attempts",
    "message": "Too many incorrect attempts. Please try again in a few minutes."
  }
}
```

`POST /auth/me/email/change-request` -> **429** (`38-request-ip-rate-limit.json`)

```json
{
  "error": "Rate limit exceeded",
  "message": "Too many email change attempts. Please wait a few minutes before trying again.",
  "details": {
    "limit": "5 per 10 minute",
    "endpoint": "/api/v1/auth/me/email/change-request"
  }
}
```

### Step 2

`POST /auth/me/email/change-confirm` -> **200** (`23-confirm-success.json`)

```json
// request
{"code": "214734"}
// response
{
  "success": true,
  "message": "Your email address has been changed.",
  "token": "<jwt redacted>",
  "user": {
    "id": "7d9ce877-7364-40c4-9385-5a8444f664d0",
    "full_name": "Ada Obi",
    "email": "new@example.com",
    "phone_number": "+234 803 123 4567",
    "user_type": "client",
    "profile_picture_url": null,
    "bio": null
  },
  "google_sign_in_removed": false
}
```

Google-only account keeps its Google sign-in:

`POST /auth/me/email/change-confirm` -> **200** (`32-google-confirm-success.json`)

```json
// request
{"code": "997036"}
// response
{
  "success": true,
  "message": "Your email address has been changed.",
  "token": "<jwt redacted>",
  "user": {
    "id": "0c7d80fb-1190-4f8a-96f8-1b584161fc7c",
    "full_name": "Google User",
    "email": "googler.new@example.com",
    "phone_number": "g0123456789",
    "user_type": "client",
    "profile_picture_url": null,
    "bio": null
  },
  "google_sign_in_removed": false
}
```

An account with a password that also had Google sign-in linked loses the link:

`POST /auth/me/email/change-confirm` -> **200** (`34-linked-confirm-removes-google.json`)

```json
// request
{"code": "254643"}
// response
{
  "success": true,
  "message": "Your email address has been changed.",
  "token": "<jwt redacted>",
  "user": {
    "id": "8850cff5-4fc2-4396-872e-77ac7ecade07",
    "full_name": "Linked User",
    "email": "linked.new@example.com",
    "phone_number": "+2348000000004",
    "user_type": "client",
    "profile_picture_url": null,
    "bio": null
  },
  "google_sign_in_removed": true
}
```

Refusals:

`POST /auth/me/email/change-confirm` -> **400** (`21-confirm-wrong-code.json`)

```json
// request
{"code": "000000"}
// response
{
  "detail": {
    "code": "invalid_code",
    "message": "That code is not correct."
  }
}
```

`POST /auth/me/email/change-confirm` -> **422** (`22-confirm-badly-formed-code.json`)

```json
// request
{"code": "12"}
// response
{
  "detail": [
    {
      "type": "string_too_short",
      "loc": [
        "body",
        "code"
      ],
      "msg": "String should have at least 6 characters",
      "input": "12",
      "ctx": {
        "min_length": 6
      }
    }
  ]
}
```

`POST /auth/me/email/change-confirm` -> **400** (`35-confirm-expired-code.json`)

```json
// request
{"code": "590605"}
// response
{
  "detail": {
    "code": "code_expired",
    "message": "That code has expired. Please request a new one."
  }
}
```

Also possible at this step, covered by tests but not captured live: `409 email_unavailable` (the
address was taken after step 1) and `429` with the string `detail`
`"Too many incorrect attempts. Please try again later."`. After five wrong tries a code stops
working and every further try answers `invalid_code`.

## What the app must do

1. **Store the new `token` from step 2 before making any other request.** Every token issued before
   the change is rejected afterwards, on this device and all others:

`GET /profiles/customers/me` -> **401** (`24-old-token-after-change.json`)

```json
{
  "detail": "Could not validate credentials"
}
```

`GET /profiles/customers/me` -> **200** (`25-new-token-after-change.json`)

```json
{
  "id": "7d9ce877-7364-40c4-9385-5a8444f664d0",
  "full_name": "Ada Obi",
  "email": "new@example.com",
  "phone_number": "+234 803 123 4567",
  "profile_picture_url": null,
  "bio": null,
  "location_address": null,
  "location_latitude": null,
  "location_longitude": null,
  "is_email_verified": true,
  "is_active": true,
  "created_at": "2026-12-14T18:59:31.845818Z"
}
```

2. Update the cached user's email.
3. A 401 for a request that was sent with the old token must not sign the new session out. It can
   arrive before the new token does, so the app waits for the change call to finish and then
   compares the request's token with the stored one. The same applies to change password.
4. Tell the user their other devices are signed out.
5. If `google_sign_in_removed` is `true`, tell them Google sign-in with the old address is off and
   to use their password. "Continue with Google" using the **new** address links it again.
6. If the connection drops during step 2, say the outcome is unknown: if they are signed out, they
   sign in with the new address.
7. **Register this device for push again** with the new token
   (`POST /notifications/devices/register`). The change deactivates every push registration on the
   account, so no device gets notifications until it registers again.

Login afterwards:

`POST /auth/login` -> **401** (`26-login-old-email.json`)

```json
// request
{"email": "customer@example.com", "password": "<password redacted>"}
// response
{
  "detail": "Invalid email or password"
}
```

`POST /auth/login` -> **200** (`27-login-new-email.json`)

```json
// request
{"email": "new@example.com", "password": "<password redacted>"}
// response
{
  "success": true,
  "message": "Login successful",
  "token": "<jwt redacted>",
  "user": {
    "id": "7d9ce877-7364-40c4-9385-5a8444f664d0",
    "full_name": "Ada Obi",
    "email": "new@example.com",
    "phone_number": "+234 803 123 4567",
    "user_type": "client",
    "profile_picture_url": null,
    "bio": null
  }
}
```

The previous address receives this mail (the send is stubbed; the text is what the app produced):

```
Subject: Your Workchop email was changed

Your Workchop email was changed

The email address on your Workchop account was changed to n***@example.com.

If you made this change, you don't need to do anything.
If you didn't, contact support@workchop.ng straight away.

---
Workchop Team
```

## Passwords end other sessions

A password change or a password reset signs the account out everywhere and deactivates its push
registrations. Every reset code and reset token issued earlier stops working too, so a user who
changes their password in the middle of "forgot password" starts that again.

- **Change password** returns a new `token`. Store it before any other request, then register this
  device for push again. Tell the user their other devices were signed out. Builds that ignore the
  field still change the password, but their next request is refused and they sign in again.
- **Reset** returns no token. Send the user to sign in; a session left on any device is refused.

`POST /auth/change-password` -> **400** (`42-change-password-wrong.json`)

```json
// request
{"current_password": "<password redacted>", "new_password": "<password redacted>", "confirm_password": "<password redacted>"}
// response
{
  "detail": "Current password is incorrect"
}
```

`POST /auth/change-password` -> **200** (`43-change-password.json`)

```json
// request
{"current_password": "<password redacted>", "new_password": "<password redacted>", "confirm_password": "<password redacted>"}
// response
{
  "success": true,
  "message": "Password changed successfully",
  "token": "<jwt redacted>"
}
```

`GET /profiles/customers/me` -> **401** (`44-change-password-old-token.json`)

```json
{
  "detail": "Could not validate credentials"
}
```

`GET /profiles/customers/me` -> **401** (`45-change-password-other-device.json`)

```json
{
  "detail": "Could not validate credentials"
}
```

`GET /profiles/customers/me` -> **200** (`46-change-password-new-token.json`)

```json
{
  "id": "652ca20f-86d6-4f39-929a-0ac46c47d5ce",
  "full_name": "Keeper User",
  "email": "keeper@example.com",
  "phone_number": "+2348000000009",
  "profile_picture_url": null,
  "bio": null,
  "location_address": null,
  "location_latitude": null,
  "location_longitude": null,
  "is_email_verified": true,
  "is_active": true,
  "created_at": "2026-12-14T18:59:34.103677Z"
}
```

Forgot password:

`POST /auth/forgot-password/send-code` -> **200** (`47-reset-send-code.json`)

```json
// request
{"email": "keeper@example.com"}
// response
{
  "success": true,
  "message": "Password reset code sent to your email"
}
```

`POST /auth/forgot-password/verify-code` -> **200** (`48-reset-verify-code.json`)

```json
// request
{"email": "keeper@example.com", "code": "411917"}
// response
{
  "success": true,
  "message": "Code verified successfully",
  "reset_token": "<reset token redacted>"
}
```

`POST /auth/forgot-password/reset` -> **200** (`49-reset-password.json`)

```json
// request
{"email": "keeper@example.com", "reset_token": "<reset token redacted>", "new_password": "<password redacted>", "confirm_password": "<password redacted>"}
// response
{
  "success": true,
  "message": "Password reset successfully"
}
```

`GET /profiles/customers/me` -> **401** (`50-reset-old-token.json`)

```json
{
  "detail": "Could not validate credentials"
}
```

## Error codes

| Status | `detail` | Meaning |
|---|---|---|
| 400 | `password_required`, `reauth_required` | No credential sent |
| 403 | `invalid_password`, `invalid_reauth`, `reauth_required` | Wrong or stale credential |
| 400 | `same_email` | Already the account's address |
| 409 | `email_unavailable` | Address cannot be used |
| 409 | `admin_account`, `registration_incomplete` | Not allowed for this account |
| 409 | `request_superseded` | The password or sessions changed during step 1; start again |
| 503 | `email_send_failed`, `limiter_unavailable` | Try again; nothing changed |
| 400 | `invalid_code`, `code_expired` | Step 2 |
| 429 | `too_many_attempts` or a string | Back off |

Wrong passwords here and on change-password share one budget: 5 per 15 minutes.

## Verification

| Behaviour | Verified live | How else |
|---|---|---|
| Profile update, clear bio, validation errors, placeholder phone | Yes | tests |
| Change-request refusals, limits and send failure | Yes (send failure forced in the stub) | tests |
| Change-confirm success, wrong and expired code | Yes | tests |
| Old token rejected, new token accepted, old/new login | Yes | tests |
| Google re-auth and Google sign-in removal | **No: Firebase verification stubbed** | tests |
| Push registrations deactivated by a change | **No** | tests |
| Name lock; sessions ended by password change and reset | Yes | tests |
| Earlier reset codes and tokens voided by a change or reset | **No** | tests |
| Real mail delivery | **No: SMTP stubbed** | not exercised |
| `503 limiter_unavailable`, `409 request_superseded`, `409` at step 2, code-guess caps | **No** | tests |
