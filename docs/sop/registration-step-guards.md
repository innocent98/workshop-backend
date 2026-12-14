# SOP: Registration step guards

**What shipped:** tighter preconditions on the sign-up, verification-code, password-recovery and Google
sign-in endpoints. **PR:** #19 (`fix/registration-step-guards` into `develop`).

## Why

Each step of sign-up should act only on an account that is at that point of sign-up, and guessable codes
should have a per-account limit.

## How

| Endpoint | Rule |
|---|---|
| All `/auth/register/{password,send-otp,verify-otp,services,profile}` | Account exists, is active and sign-up is not completed. Every refusal is the same 400. |
| `register/password` | Writes only while the email is unverified. Afterwards, the same password again is a no-op success (the app allows back navigation), limited to 5 wrong tries per 15 minutes. |
| `register/services`, `register/profile` | Verified email; a Google account must also send its own bearer token. |
| `register/profile` response | Email and phone are masked unless the caller presents the account's token. |
| `register/services`, `PUT /me/services` | An unknown service name rejects the request and keeps the current selection. |
| `register/verify-otp`, `forgot-password/verify-code` | Layered limits, below. |
| `register/send-otp`, `resend-otp`, `forgot-password/send-code` | Codes issued are capped, below. |
| `forgot-password/verify-code` | Also 10 requests per client per 10 minutes, on the same limiter and client IP as login. |
| `resend-otp` (verification type) | Sends nothing for a finished or inactive account, with the usual success answer. |
| `forgot-password/verify-code`, `reset` | Unknown email gets the same answer as a wrong code or token. |
| `/auth/google` | Needs a verified email claim. Linking an account whose email was never verified marks it verified and drops its password. |

Verification and recovery codes now come from `secrets`.

### Code limits

Both flows (sign-up verification and password recovery), counted in Redis; 503 if it cannot count.
A *client* is the caller's IP address (the whole /48 for IPv6), as the rate limiter sees it.

| Layer | Limit | Reset by a new code? | When used up |
|---|---|---|---|
| Per code | 5 guesses | yes (it is a new code) | Same answer as a wrong code |
| Per address (recovery) or account (sign-up), per client | 20 guesses per 24 hours | no | 429 |
| Per address or account, all clients | 200 guesses per 24 hours | no | 429 |
| Codes issued per address, per client | 10 per 24 hours | n/a | 429; the last code stays valid |
| Codes issued per address, all clients | 100 per 24 hours | n/a | 429; the last code stays valid |

The client layer is counted first, so a client that is refused stops counting against the address.
The per-client rate limits on the routes stay on top of these.

**Worst case for guessing:** 200 a day against one account (400 if a window boundary falls inside
the day). For a 6-digit code that is about 0.02% a day (1 in 5,000), or about 0.6% over 30 days of
uninterrupted attempts from ten or more addresses.

**Why two layers (2026-12-14):** PR #19 first capped each address alone (10 guesses and 5 codes an
hour), so a single caller could keep an owner's sign-up or recovery blocked for as long as it liked.
One caller can now use at most a tenth of either address budget.

**Accepted trade-off:** a caller with ten or more addresses can still use up an address budget, which
delays the owner for up to 24 hours. Capping guesses matters more than that delay. Addresses with and
without an account get the same answers, and each window is fixed: further requests do not extend it.
Owners sharing an IP address (mobile carrier NAT) share the client budget. Removing the trade-off
needs the code tied to the device that requested it, or a longer code; both need an app release.

The mobile app needs no change: it shows the server's message, and the rules follow its call order.

## What's involved

`app/services/auth.py`, `app/api/v1/endpoints/auth.py`, `app/api/deps.py` (`get_optional_user_id`),
`app/utils/otp.py`, `app/utils/masking.py`, `docs/frontend-api-documentation.md`. No migration, no new config.

## Verification

- `tests/api/test_registration_guards.py`: the email sequence (client and artisan), the Google sequence,
  retries and back navigation, and each rule above.
- Black, isort and flake8 clean; the account-deletion, attempt-limit, rate-limit and health tests pass.
- A local smoke run of the sign-up steps and limits against PostGIS and Redis. Google token verification is
  stubbed in tests.

## Operate / roll back

No deploy steps. Redis is now required for code verification. Roll back by reverting the merge commit.

## Follow-ups

- Bind the sign-up steps to a short-lived registration token (needs an app release).
- The app should call `register/profile` even when no photo is chosen, so that sign-up completes.
