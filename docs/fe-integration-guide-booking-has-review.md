# FE integration guide: reviewed state on bookings, review prompt, artisan's own reviews

Base path `/api/v1`. Every body below is copied from
[`docs/fe-captures/booking-has-review/`](fe-captures/booking-has-review/), produced by `capture.py`
against the real app (`capture_server.py`) on a scratch Postgres migrated with alembic. All names,
ids and e-mails are throwaway placeholders. Bearer tokens were minted with the app's signer, Celery
tasks ran inline (so the notification row is stored without a worker) and FCM was off.

## 1. `has_review` on booking responses (new field)

A boolean on every booking body. `true` only when **the signed-in customer** has reviewed that job.

- Always `false` for the artisan, whatever exists, so a hidden review cannot be probed for.
- `true` for the author even when the word filter has hidden the review.
- Computed on `GET /bookings`, `GET /bookings/{id}` and `PATCH /bookings/{id}/confirm-completion`.
  Other booking endpoints return `false`; none of them returns a job that can already be reviewed, but
  do not use their body to clear a `true` you already hold.
- An older backend omits the field: read it as `false` and handle the duplicate error below.

Use it for the "Reviewed" state. Offer rating only when `status == "completed"`,
`completion_confirmed_by_client_at != null`, `completion_disputed_at == null` and `has_review == false`.

`PATCH /bookings/1/confirm-completion`, status 200 (trimmed, full body in capture 01):

```json
{
  "id": 1,
  "status": "completed",
  "completion_confirmed_by_client_at": "2026-12-14T19:20:09.708890Z",
  "has_review": false
}
```

`GET /bookings` before the review, status 200 (bookings trimmed, capture 03):

```json
{
  "bookings": [
    {
      "id": 1,
      "status": "completed",
      "completion_confirmed_by_client_at": "2026-12-14T19:20:09.708890Z",
      "has_review": false
    }
  ],
  "total": 1,
  "page": 1,
  "page_size": 20
}
```

`GET /bookings` after the review, status 200 (capture 05):

```json
{
  "bookings": [
    {
      "id": 1,
      "status": "completed",
      "completion_confirmed_by_client_at": "2026-12-14T19:20:09.708890Z",
      "has_review": true
    }
  ],
  "total": 1,
  "page": 1,
  "page_size": 20
}
```

The artisan reading the same reviewed job, status 200 (trimmed, capture 07):

```json
{
  "id": 1,
  "status": "completed",
  "completion_confirmed_by_client_at": "2026-12-14T19:20:09.708890Z",
  "has_review": false
}
```

## 2. Rating a job (existing endpoint, unchanged)

`POST /reviews`

```json
{
  "booking_id": 1,
  "rating": 4.5,
  "review_text": "Neat work and on time.",
  "is_anonymous": false
}
```

Status 201 (capture 04):

```json
{
  "id": 1,
  "booking_id": 1,
  "customer_id": "c1ad9534-346d-40a4-8313-9fdc6f0d1a20",
  "artisan_id": "1e6c5823-2c8c-43a0-bd8e-49ca82b392fc",
  "rating": 4.5,
  "review_text": "Neat work and on time.",
  "is_anonymous": false,
  "is_flagged": false,
  "artisan_response": null,
  "artisan_responded_at": null,
  "created_at": "2026-12-14T19:20:09.948079Z",
  "updated_at": "2026-12-14T19:20:09.948079Z",
  "customer_name": "Capture Customer",
  "artisan_name": "Capture Artisan"
}
```

`rating` is 1.0 to 5.0 in steps of 0.5; `review_text` is optional, at most 1000 characters.

A second review of the same job, status 400 (capture 08). Treat it as "already reviewed":

```json
{
  "detail": "Review already exists for this booking"
}
```

## 3. The review prompt

A first confirmation sends one `review_request` push; auto-confirmation does the same. The same event
is in `GET /notifications` (capture 02). `booking_id` is a **string** in `payload`. Open the rating
screen for that booking and check `has_review` first, because the customer may have rated in the app
before tapping.

```json
{
  "notifications": [
    {
      "id": 2,
      "title": "How did your job go?",
      "body": "Rate your artisan to help other customers choose.",
      "event_type": "review_request",
      "payload": {
        "event": "review_request",
        "booking_id": "1"
      },
      "is_read": false,
      "read_at": null,
      "created_at": "2026-12-14T19:20:09.870019Z"
    }
  ],
  "total": 1,
  "unread_count": 1,
  "page": 1,
  "page_size": 20
}
```

## 4. The artisan's own reviews (existing endpoint, unchanged)

`GET /reviews/artisan/{the artisan's user id}?page=1&page_size=20`, newest first (capture 10):

```json
{
  "reviews": [
    {
      "id": 1,
      "booking_id": 1,
      "customer_id": "c1ad9534-346d-40a4-8313-9fdc6f0d1a20",
      "artisan_id": "1e6c5823-2c8c-43a0-bd8e-49ca82b392fc",
      "rating": 4.5,
      "review_text": "Neat work and on time.",
      "is_anonymous": false,
      "is_flagged": false,
      "artisan_response": "Thank you, it was a pleasure to help.",
      "artisan_responded_at": "2026-12-14T19:20:10.047630Z",
      "created_at": "2026-12-14T19:20:09.948079Z",
      "updated_at": "2026-12-14T19:20:10.044557Z",
      "customer_name": "Capture Customer",
      "artisan_name": "Capture Artisan"
    }
  ],
  "total": 1,
  "average_rating": 4.5,
  "rating_distribution": {
    "1": 0,
    "2": 0,
    "3": 0,
    "4": 1,
    "5": 0
  }
}
```

- Hidden (flagged) reviews are absent, and are not counted in `total`, the average or the distribution.
- `customer_name` is `null` for an anonymous review; `review_text` and `artisan_response` can be `null`.
- `rating_distribution` keys are strings; a 4.5 counts under `"4"`.
- `page_size` is at most 100. Page until you hold `total` reviews.

## Verification

| Behaviour | Verified live |
|---|---|
| `has_review` false before, true after, on list | yes (03, 05) |
| `has_review` true on a single booking for the customer, false for the artisan | yes (06, 07) |
| `has_review` for a hidden review | no, covered by `tests/api/test_booking_has_review.py` |
| Duplicate review error | yes (08) |
| `review_request` stored as a notification | yes (02); **push delivery to a device not verified** (FCM off) |
| Artisan review list with a response | yes (09, 10) |
| Auto-confirm sends `review_request` | no, existing behaviour covered by `tests/tasks/test_auto_confirm.py` |
