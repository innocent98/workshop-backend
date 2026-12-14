# Account editing and email change (2026-12-14)

**What shipped:** name, phone and bio edits for customers and artisans are validated properly, and a
signed-in user can change their email address. Branch `feature/account-editing`. App side: same
branch in the `workshop` repository. FE contract: `docs/fe-integration-guide-account-editing.md`.

## Why

PRD "Profile Management": editable name, phone and bio, and "update contact info". The customer
update accepted a one-character or blank name and any 10-character phone; a number taken between the
check and the save returned 500; there was no way to change email.

## How

| Area | Decision |
|---|---|
| Re-auth | Same helper as account deletion: password, or a Google sign-in under 5 minutes old for Google-only accounts |
| Password guesses | One budget shared with change-password (5 per 15 min, fails closed) |
| Code | Existing `otps` table with a new `email_change` type and `target_email`; 10 minutes, 5 tries |
| Code budgets | The existing layered caller/owner limits, counted per account and per target address, before the in-use lookup |
| Address in use | `409 email_unavailable`, never says who holds it |
| Sessions | `users.token_version`; tokens carry `ver`. A change signs out every earlier token and returns a new one. Tokens without `ver` count as 0, so nothing is signed out at deploy |
| Recovery | An email change, password change or reset voids every unused code and reset token (`_end_sessions`). The code-check and reset steps lock the user row first, so neither can overlap a change |
| Push | A change deactivates the account's push registrations in the same commit; the confirming app registers again |
| Google link | Removed if the account has a password (it was tied to the old address); kept for Google-only accounts |
| Notice | Sent to the old address after the change, new address masked |
| Refused | Admin accounts, unfinished sign-ups |
| Password change and reset | Both end every session and deactivate push registrations, like an email change. Change returns a new token; reset returns none. Released apps can still change a password and are then signed out |
| Name lock | A verified artisan (`is_verified`, legacy ones included) cannot change `full_name` on either profile route: `409`, plain string. An unchanged name is accepted because released apps send it with every save |

Two ordering rules to keep: nothing is written before the code mail is sent (a row lock held across
an `await` can stall the worker), and the user row is locked before its codes. A refusal made
while holding that lock rolls back at once rather than at request teardown.

Lock strength matters too. Sending a code takes `FOR KEY SHARE` on the user before touching old
codes. The password, code-check and reset paths take `FOR NO KEY UPDATE`, so a new code row can
still be inserted beside them; the email change takes `FOR UPDATE` because `email` is unique.

Rejected: a separate pending-change table (the OTP table already has the lifecycle); revoking only
the presented token (other devices would stay signed in).

## What's involved

`app/services/auth.py` (`_end_sessions`), `app/api/v1/endpoints/auth.py`, `app/api/v1/endpoints/profiles.py`,
`app/api/deps.py`, `app/core/security.py`, `app/schemas/{auth,profile}.py`,
`app/db/models/{user,otp}.py`, `app/utils/email.py`,
`app/templates/emails/email_changed.html`, `app/main.py` (rate-limit message), migration
`alembic/versions/79f7213461e8_add_email_change.py`.

## Verification

`tests/api/test_email_change.py`, `tests/api/test_profile_editing.py`,
`tests/api/test_password_sessions.py`, plus the existing
registration, deletion and admin tests. Migration upgrade, downgrade and upgrade on a scratch
PostGIS database. Live captures in `docs/fe-captures/account-editing/`. Real Firebase and SMTP were
not exercised.

## Operate / roll back

The migration follows `b7d2e9f4a1c6` (optional service radius).

Run `alembic upgrade head` before serving the new code (two new columns, one enum value). No new
settings. To roll back, redeploy the previous image; the columns can stay. `alembic downgrade -1`
removes them and deletes `email_change` codes; afterwards, tokens issued before an email change are
accepted again until they expire.

## Follow-ups

- No admin endpoint changes a name yet, so a support request for one needs database access.
- Confirm that `support@workchop.ng`, named in the notice mail, is monitored.
