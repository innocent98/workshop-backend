# SOP: Customer payment confirmation and review request notifications

**What shipped:** the customer is now told when their payment is confirmed, and is asked once to
review a job after its completion is confirmed. Branch `feature/support-onboarding-push` into
`develop`.

## Why

Requirement gaps: only the artisan heard about a successful payment, and the PRD lists a review
request among the push notifications, which was never sent.

## How

| Notification | Sent from | Once because |
|---|---|---|
| `payment_confirmed` | `apply_charge_success` (`app/services/payment_service.py`), beside the artisan's `payment_success` | only the call that moves the booking `accepted -> paid` under the row locks reaches it; webhook and verify share the function |
| `review_request` (customer confirms) | `confirm_booking_completion` (`app/api/v1/endpoints/bookings.py`) | only the first confirmation, read under the booking row lock |
| `review_request` (auto-confirm) | `auto_confirm_due_bookings` (`app/tasks/booking_tasks.py`) | the task only claims unconfirmed bookings |

`request_review` (`app/services/notify.py`) skips bookings that already have a review, runs after the
commit and never raises. If the review lookup fails it logs, rolls back the read and sends nothing.

Decisions:

- A distinct event name, `payment_confirmed`: the app routes `payment_success` to the artisan's jobs.
- No payment confirmation when the money arrives for a booking that cannot move to `paid` (cancelled,
  rejected, deleted customer). Those are flagged `needs_refund`; "the artisan can start" would be false.
- No review request when support releases a disputed job: the customer has just lost the dispute.
- Delivery is at most once. A notification that cannot be queued is logged and dropped.

No migration, no config, no API shape change.

## Verification

`tests/services/test_payment_service.py`, `tests/api/test_payments_webhook.py`,
`tests/api/test_review_request.py`, `tests/tasks/test_auto_confirm.py`. Live walk with a real worker:
`docs/fe-captures/notifications/`. FE contract: `docs/fe-integration-guide-booking-notifications.md`.

## Operate / roll back

Needs the Celery worker (and beat for auto-confirm) that already runs. Revert the PR to remove; rows
already written stay in `user_notifications` and are harmless.

## Follow-ups

- Confirming an already confirmed booking still succeeds, rewrites
  `completion_confirmed_by_client_at` and repeats the artisan's `completion_confirmed` notification
  (existing behaviour, left alone).
- Push preferences are not built (deferred).
