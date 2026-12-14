# SOP: server-side "reviewed" state on bookings

PR: `feature/reviews-badge-onboarding` into `develop`; merge after #23 (`feature/account-editing`).
FE contract: [fe-integration-guide-booking-has-review.md](../fe-integration-guide-booking-has-review.md),
captures in `docs/fe-captures/booking-has-review/`. App side: same branch name in the `workshop` repo.

## What shipped
Booking responses carry `has_review`: the signed-in customer has reviewed this job.

## Why
The app remembered "Reviewed" in memory only, so it was lost on restart and the customer was offered
"Rate Artisan" again, then refused.

## How
| Decision | Why | Rejected |
|---|---|---|
| A boolean on the booking response | The bookings list already drives the button; no extra request | `GET /reviews/booking/{id}` per completed job (N requests, 404 as control flow) |
| Always `false` for the artisan | A hidden review must stay invisible to the artisan | Filtering on `is_flagged` for artisans (more states, no artisan use) |
| `true` for the author when hidden | The author was told it was accepted and cannot post a second one | Matching public listings |
| Computed on list, get and confirm only | The only responses that can carry a reviewed job | Passing the viewer through every state-changing endpoint |

## What's involved
`app/api/v1/endpoints/bookings.py` (`_booking_to_response` takes `viewer_id`; the list loads
`Booking.review` with `selectinload`), `app/schemas/booking.py`. No migration, no config.

## Verification
`tests/api/test_booking_has_review.py` (5 tests), plus the review-request, review-moderation,
refund-request and response-time files. Live captures as in the guide.

## Operate / roll back
Revert the commit. The app reads a missing field as not reviewed.

## Follow-ups
- No endpoint edits or deletes a review.
- Artisan replies (`PATCH /reviews/{id}/respond`) have no screen in the app.
