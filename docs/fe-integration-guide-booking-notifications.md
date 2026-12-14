# FE integration guide: payment confirmation and review request notifications

Base path for every endpoint below is `/api/v1`. Every body here is copied from the capture files in
[`docs/fe-captures/notifications/`](fe-captures/notifications/), produced by `capture.py` against the
real app (`capture_server.py`) and a real Celery worker on a scratch Postgres and Redis with fake
data. The file number is shown next to each body. Long bodies are trimmed, never edited.

How the captures were made:

- Bearer tokens were minted with the app's own signer, not `POST /auth/login`.
- The booking and its pending payment were seeded directly; the Paystack webhook was signed with a
  local test secret.
- `FCM_ENABLED=false` and no device was registered, so **no push was delivered**. What is shown is the
  in-app notification list, which is written whether or not a push goes out.

## What is new

| `event_type` | Who gets it | When |
|---|---|---|
| `payment_confirmed` | customer | once, when a payment settles and the booking moves to `paid` (webhook or `GET /payments/verify/{reference}`, whichever is first) |
| `review_request` | customer | once, when a completion is confirmed: by the customer, or automatically after the dispute window. Not sent if the booking already has a review, nor when support resolves a dispute |

No endpoint, request or response shape changed. These are two new values in the existing list.

## `GET /notifications` (customer)

After payment (capture 03, status 200):

```json
{
  "notifications": [
    {
      "id": 2,
      "title": "Payment confirmed",
      "body": "We received your payment. The artisan can now start the job.",
      "event_type": "payment_confirmed",
      "payload": {
        "event": "payment_confirmed",
        "booking_id": "1"
      },
      "is_read": false,
      "read_at": null,
      "created_at": "2026-12-14T17:37:17.425337Z"
    }
  ],
  "total": 1,
  "unread_count": 1,
  "page": 1,
  "page_size": 20
}
```

The review request, first item after confirmation (capture 07, status 200, list trimmed):

```json
{
  "id": 7,
  "title": "How did your job go?",
  "body": "Rate your artisan to help other customers choose.",
  "event_type": "review_request",
  "payload": {
    "event": "review_request",
    "booking_id": "1"
  },
  "is_read": false,
  "read_at": null,
  "created_at": "2026-12-14T17:37:19.955793Z"
}
```

## Things to handle

- `payload.booking_id` is a **string**, while `id` on the booking itself is an integer.
- The artisan's payment notification is a different event, `payment_success` (capture 04). Do not
  treat the two as one: they belong to different home screens.
- A push carries the same `event` and `booking_id` keys in its data. Route `payment_confirmed` and
  `review_request` to the customer's bookings.
- `review_request` does not mean the review is still open: check before showing the form, since
  `POST /reviews` refuses a second review.

## Verification

| Behaviour | Verified live |
|---|---|
| `payment_confirmed` once across a redelivered webhook | yes (01, 02, 03) |
| `payment_confirmed` once when verify and webhook both run | **no**: verify needs Paystack. Covered by `tests/api/test_payments_webhook.py` with a stubbed provider |
| `review_request` once when completion is confirmed twice | yes (05, 06, 07) |
| `review_request` after automatic confirmation | **no**: needs the hourly beat task. Covered by `tests/tasks/test_auto_confirm.py` |
| No `review_request` when a review exists | **no**: the API only accepts a review after confirmation. Covered by `tests/api/test_review_request.py` |
| Delivery to a physical device | **no**: needs a real FCM project and device |
