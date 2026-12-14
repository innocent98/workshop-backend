# FE integration guide: customer refund request on a paid job

Base path `/api/v1`. Every body below is copied from the capture files in
[`fe-captures/refund-request/`](fe-captures/refund-request/), produced by `capture.py` against the
running app (uvicorn) on a scratch PostGIS database migrated with Alembic. Names, ids and phone
numbers are fake placeholders. Bearer tokens were minted with the app's own signer instead of
calling `POST /auth/login`. Notification copy is read from the source, not captured (no push worker
ran): see the verification table.

## What it is

On a booking the customer has **paid** and that the artisan has **not marked complete** (status
`paid` or `in_progress`), the customer can ask for a refund. It does **not** refund anything. It
puts the booking into the dispute queue, and an admin then either refunds the customer or releases
the payment to the artisan. Jobs the artisan already marked complete keep using
`PATCH /bookings/{id}/dispute-completion` (unchanged).

## `PATCH /bookings/{id}/request-refund` (customer only)

Body: `{"reason": "..."}`. The reason is trimmed, then must be 10 to 500 characters.

Success (**200**, capture 04) returns the normal booking object with these fields changed:

```json
{
  "status": "disputed",
  "completed_at": null,
  "completion_marked_by_artisan_at": null,
  "completion_disputed_at": "2026-12-14T18:04:39.747645Z",
  "completion_dispute_reason": "The artisan has not turned up to do the job.",
  "dispute_type": "refund_request"
}
```

The reason is stored in the existing `completion_dispute_reason` field and the time in
`completion_disputed_at`. **The `completion_` names are historical: for a refund request they hold
the refund request.**

### Errors (exact strings)

| When | Status | Body | Capture |
|---|---|---|---|
| Reason under 10 chars | 422 | `{"detail": [{"type": "string_too_short", "loc": ["body", "reason"], "msg": "String should have at least 10 characters", ...}]}` | 01 |
| Booking not `paid` / `in_progress`, or no held payment | 409 | `{"detail": {"code": "refund_not_available", "message": "A refund can only be requested on a paid job that has not been marked complete."}}` | 02, 15 |
| Caller is not a customer | 403 | `{"detail": "Only customers can request a refund"}` | 03 |
| Already requested | 409 | `{"detail": {"code": "refund_already_requested", "message": "You already asked for a refund on this booking. Our team is reviewing it."}}` | 05 |

Also returned, not captured: 403 `{"detail": "You don't own this booking"}`, 404
`{"detail": "Booking not found"}`, 422 for a reason over 500 chars or whitespace only.
A completed (unconfirmed) job gets `refund_not_available`: the customer must use dispute-completion.

## What the artisan sees

While the request is open, `PATCH /bookings/{id}/start`, `PATCH /bookings/{id}/complete` and
`POST /bookings/{id}/progress-logs` all return **409** (captures 06, 10, 11):

```json
{"detail": {"code": "refund_under_review", "message": "The customer asked for a refund and our team is reviewing it. This job cannot continue for now."}}
```

The customer cannot cancel either: `PATCH /bookings/{id}/cancel` returns **400**
`{"detail": "Cannot cancel booking in disputed status. Contact support for paid bookings."}` (07).
`confirm-completion` and `dispute-completion` are also refused (400) because the booking is not
`completed`.

## State machine

| State | `status` | `dispute_type` | FE shows |
|---|---|---|---|
| Paid or working | `paid` / `in_progress` | `null` | customer: "Request refund" |
| Under review | `disputed` | `refund_request` | both: "Refund under review". No actions |
| Admin released | `completed` | `null` | normal completed job (see traps) |
| Admin refunded | `cancelled` | `refund_request` | cancelled; payment `refunded` |
| Refund failed at Paystack | `disputed` | `refund_request` | under review again |

There is no way for the customer to withdraw a request. Refresh the booking (`GET /bookings/{id}`)
after the artisan or customer gets a push; no polling needed.

## Field traps

- **Show "under review" only when `status == "disputed"` AND `dispute_type == "refund_request"`.**
  A refunded booking is `cancelled` but still reports `dispute_type: "refund_request"`.
- `dispute_type` is `"completion_dispute"` for the old dispute flow. Do not show refund wording there.
- After an admin **release** the booking is `completed` with `completed_at: null` and
  `completion_marked_by_artisan_at: null` (capture 14): the artisan never marked it done. Do not
  assume `completed_at` is set on a completed job.
- Artisans: `disputed` bookings were not listed in the jobs tabs. A refund request must be shown.

## Admin: `GET /admin/disputes`

Each item gains three fields (capture 12): `dispute_type`, `job_completed` (`false` for a refund
request), `started_at` (null if the artisan never started). `dispute_reason` carries the customer's
text. `POST /admin/bookings/{id}/resolve-dispute` is unchanged; release (capture 13) is verified
live.

## UX consequences to surface

- Tell the customer, before they send, that the team reviews it, that it may end in a refund **or**
  in the artisan being paid, that it cannot be withdrawn, and that the artisan sees the reason
  (`completion_dispute_reason` is returned to both parties).
- Tell the artisan not to continue the job, and that they are not being paid yet.
- On a network error the request may still have gone through: refresh before telling the customer
  it failed.

## Notifications (from source, not captured)

| To | Event | Title | Body |
|---|---|---|---|
| Customer | `refund_request_received` | Refund request received | Our team will review your request. Your payment is held while we do. |
| Artisan | `refund_requested` | Refund requested | The customer asked for a refund. Do not continue the job while our team reviews it. |
| Both, on release | `dispute_resolved` | Refund request reviewed | wording differs per side |
| Both, on refund | `dispute_refunded` | Refund issued / Dispute resolved | wording differs per side |

## Verification

| Behaviour | Verified |
|---|---|
| Request on paid and in-progress booking, errors, repeat, artisan blocked, admin list, admin release, request after release | live (captures 01 to 15) |
| Admin `refund_customer` on a refund request, refund-failed reopen | tests only (needs Paystack, a fake is used): `tests/api/test_refund_request.py` |
| Notification titles and bodies | read from source; queued in tests, not delivered |
| Account deletion blocked while open | tests only |
| Cancel/progress/complete races on the row lock | tests only |
