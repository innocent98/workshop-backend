# SOP: customer refund request on a paid job

PR: `feature/paid-refund-request` into `develop`, **stacked on #22 (`feature/booking-flow-gaps`); merge
after it**. FE contract: [fe-integration-guide-refund-request.md](../fe-integration-guide-refund-request.md),
captures in `docs/fe-captures/refund-request/`. App side: same branch name in the `workshop` repo.

## What shipped
`PATCH /bookings/{id}/request-refund`: a customer asks for a refund on a `paid` or `in_progress`
booking. It enters the existing dispute queue; an admin refunds or releases with the unchanged
`resolve-dispute`. No new Paystack call, no automatic money movement, no migration.

## Why
Owner rule: a customer with a paid job that is going wrong needed a way to ask for money back
short of waiting for the artisan to mark it complete. Before, `cancel` was refused for paid jobs
("Contact support").

## How
| Decision | Why | Rejected |
|---|---|---|
| Reuse status `disputed` and the `completion_disputed_at` / `completion_dispute_reason` columns | Every reader already treats `disputed` as "no payout, no auto-confirm, active for account deletion", and `resolve-dispute` already accepts it | A new status or table (migration, every status reader to audit) |
| A dispute is a refund request when the job was never completed (`Booking.job_completed`: `completed_at` or `completion_marked_by_artisan_at` set) | Only `complete_booking` sets them, so no flag column is needed. Pre-migration completed rows keep `completion_dispute` | A boolean column |
| Allowed only with a `SUCCESS` payment | Nothing to refund otherwise | Status check alone |
| No counterparty-active check | An unavailable artisan must not trap the customer's money | Copying `dispute-completion` |
| Artisan `start` / `complete` / progress log return 409 `refund_under_review` | The old 400 said "payment must be completed first": false and confusing | Leaving the generic 400 |
| Admin release does **not** set `completed_at` | Keeps "never completed" recorded and the classifier stable after release | Stamping `completed_at` |
| Admin dispute list gains `dispute_type`, `job_completed`, `started_at` | The admin must see the job was not completed | Overloading `completion_notes` |
| Resolution notifications reworded for refund requests | "You will not be refunded" must be said plainly | Reusing the dispute wording |

Transitions allowed: `paid` / `in_progress` -> `disputed` (customer, payment `success`).
Refused (409 `refund_not_available`): `pending`, `accepted`, `completed`, `cancelled`, `rejected`, any
booking without a held payment. Refused (409 `refund_already_requested`): an open refund request.
A `disputed` completion dispute gets `refund_not_available`. The request takes the booking row
`FOR UPDATE`, the same lock as every other writer, then reads the payment: it loses cleanly to a
concurrent complete, and start loses to it.

## What's involved
`app/api/v1/endpoints/bookings.py` (`request_refund`, `_ensure_no_open_refund_request`),
`app/db/models/booking.py` (`job_completed`, `dispute_type`), `app/schemas/booking.py`
(`RefundRequest`, `dispute_type`), `app/schemas/admin.py` and `endpoints/admin.py` (queue fields),
`app/services/admin.py` (release and refund notification copy only).
Checked and unchanged: auto-confirm, withdrawal eligibility, reviews, cancel, payment settlement,
refund webhook events, account deletion (all key on `completed` or treat `disputed` as active).

## Verification
`tests/api/test_refund_request.py` (31 tests): both allowed states, every refused state, no held
payment, twice, ownership, inactive artisan, artisan and customer actions blocked, auto-confirm and
balance and review and deletion, admin queue, release (no Paystack, balance 7200), refund then
`refund.failed` reopen, legacy classification, two lock races. Existing admin, refund safety, race,
deletion, response-time and auto-confirm files still pass. Live captures as in the guide.
An independent review of the diff found no money-path issue; its legacy-row finding is fixed.

## Operate / roll back
No migration and no config. Revert the commit. Open requests would remain `disputed` rows and stay
in the admin queue.

## Follow-ups
- Admins get no alert for a new request; they must watch `GET /admin/disputes`.
- No admin outcome that rejects the request and lets the job resume (only refund or release).
- The customer's reason is visible to the artisan.
- Artisans cannot see jobs under a completion dispute in their app lists (not changed here).
