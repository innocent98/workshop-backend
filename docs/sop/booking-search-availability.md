# SOP: who customers can find and book (availability, coverage radius, search filters)

PR: `feature/booking-flow-gaps` into `develop`. FE contract:
[fe-integration-guide-booking-search.md](../fe-integration-guide-booking-search.md), captures in
`docs/fe-captures/booking-flow/`. App side: same branch name in the `workshop` repo.

## What shipped
| # | Change | Where |
|---|---|---|
| 1 | Customer lists show only `available` artisans | `app/api/v1/endpoints/search.py` (`_listable_artisans`) |
| 2 | Lists hide artisans whose own coverage radius does not reach the customer | same |
| 3 | `service_radius_km` is optional; `NULL` = no limit | migration `b7d2e9f4a1c6`, `artisan_profile.py`, schemas |
| 4 | `POST /bookings` refuses an unavailable artisan: 409 `artisan_unavailable` | `app/api/v1/endpoints/bookings.py` (`create_booking`) |
| 5 | Search filter and sort fixes | `search.py` |
| 6 | A coverage radius can be removed | `app/api/v1/endpoints/profiles.py`, `ArtisanProfileUpdate` |

## Why
The PRD asks customers to filter by availability, price, rating and verification, and artisans to set
a coverage radius. The radius was stored but never read, and several parameters did not behave:

| Parameter | Was | Now |
|---|---|---|
| `availability_status` | compared the raw value with the stored enum name, so it matched nothing | removed (unavailable artisans are never listed) |
| `category_id` + `service_ids` | joined the same table twice and errored | subqueries, can be combined |
| `sort_by=price&sort_order=desc` | artisans with no rate came first | missing values last for every sort; ties by distance, then id |
| `service_ids=a,b` | server error | 422 |

## Decisions
| Area | Decision | Rejected |
|---|---|---|
| Unavailable artisans | Hidden from lists and not bookable (owner decision 2026-12-14). Public profile still loads | Label only |
| Unset radius | Column made nullable and its default dropped. The migration also clears every stored 10 km, the old column default (owner decision 2026-12-14). A 10 an artisan did choose cannot be told apart and is cleared too | Keeping existing values (leaves a limit nobody chose); treating 10 as unset in code |
| Radius and booking | The radius filters lists only; `POST /bookings` does not enforce it | Refusing out-of-range bookings (not requested) |
| Availability check | Plain read, no lock: a toggle racing a booking is harmless | `FOR SHARE` on the profile |
| Removing a radius | Explicit `null` clears; an absent key changes nothing | A separate delete endpoint |
| Older app builds | They show 10 for an unset radius and always send it. A 10 without `service_radius_edited` is ignored while the radius is unset | Trusting it (any profile save would add a limit); ignoring every unflagged radius (old builds could never change one) |

## Operate / roll back
- Deploy runs `alembic upgrade head`, before the new code serves traffic.
- **The upgrade changes data:** `service_radius_km = 10` becomes `NULL` for every artisan.
- Downgrade fills every `NULL` radius with 10 and restores `NOT NULL DEFAULT 10`. That brings the
  cleared rows back, and also gives 10 to artisans who had no radius for any other reason.
- **Check `alembic heads` is single when merging beside another branch that adds a migration**; this
  one follows `a4c8e2f6b1d9`.

## Verification
`tests/api/test_artisan_search.py` (20 tests; 9 failed before the change), plus
`test_artisan_radius_update.py` (10 tests; 2 failed before the radius fix),
`test_booking_account_races.py` and `test_response_time.py`. Live captures as above.

Migration round trip on scratch PostGIS, single head:

| Step | chosen 10 | chosen 25 | untouched default | new artisan | column |
|---|---|---|---|---|---|
| before | 10 | 25 | 10 | - | `NOT NULL DEFAULT 10` |
| upgrade | NULL | 25 | NULL | NULL | nullable, no default |
| downgrade | 10 | 25 | 10 | 10 | `NOT NULL DEFAULT 10` |
| upgrade again | NULL | 25 | NULL | NULL | nullable, no default |

## Follow-ups
- Older app builds cannot remove a radius, and cannot set exactly 10 km on an unset one. Drop the
  `OLD_APP_RADIUS_PREFILL_KM` rule once those builds are gone.
- Search still runs one services, category and portfolio query per result.
