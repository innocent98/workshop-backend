# FE integration guide: artisan search, availability and booking creation

Base path `/api/v1`. Every body below is copied from the capture files in
[`docs/fe-captures/booking-flow/`](fe-captures/booking-flow/), produced by `capture.py` against the
running app (uvicorn) on a scratch PostGIS database migrated with Alembic (15 onwards by
`capture_radius.py`). All names, ids and phone
numbers are fake placeholders. Bearer tokens were minted with the app's own signer instead of calling
`POST /auth/login` (login is not part of this feature).

## Who appears in customer lists

`GET /search/artisans`, `GET /search/artisans/nearby/summary` and `GET /search/services/availability`
only include an artisan who is **all** of:

- active, with a saved location;
- `availability_status` = `available` (`busy` and `offline` are hidden);
- within the customer's `radius_km`;
- within the artisan's own `service_radius_km`. **`null` means the artisan set no limit.**

Only the first of the three endpoints was walked for filters; the summary was captured once (09) and
`/search/services/availability` is **not captured** (covered by tests only).

## `GET /search/artisans` (no auth)

| Param | Meaning |
|---|---|
| `latitude`, `longitude` | required |
| `radius_km` | 0.1 to 100, default 10 |
| `service_ids` | comma-separated ids; artisan offers any of them |
| `category_id` | artisan offers a service in the category; can be combined with `service_ids` |
| `verified_only` | default `false` |
| `min_hourly_rate`, `max_hourly_rate` | keeps artisans whose rate range overlaps. **Artisans with no rate are dropped when either is set** |
| `min_rating` | 0 to 5. Unrated artisans are `0.0`, so any minimum drops them |
| `min_years_experience` | artisans with none recorded are dropped |
| `sort_by` | `distance` (default), `rating`, `price`, `response_time`, `experience`, `jobs_completed` |
| `sort_order` | `asc` (default) or `desc`. **Send `desc` for rating** |
| `page`, `page_size` | 1 and 20 by default, `page_size` up to 100. `limit` and `offset` are ignored |

Artisans missing the sorted value come last in both directions. Ties break on distance.
`availability_status` is no longer a parameter (it is ignored if sent).

Default search, 200 (capture 03; `results` shortened to the first item):

```json
{
  "results": [
    {
      "id": "ee8fece9-2492-4d8e-b0c7-60ce16e1f2df",
      "full_name": "Ada Nearby",
      "profile_picture": null,
      "location_address": "Placeholder area, Lagos",
      "service_radius_km": null,
      "hourly_rate_min": "3000.00",
      "hourly_rate_max": "6000.00",
      "years_of_experience": null,
      "specialization": null,
      "is_verified": true,
      "availability_status": "available",
      "average_rating": 4.6,
      "total_ratings": 12,
      "total_jobs_completed": 0,
      "response_time_avg_minutes": 12,
      "acceptance_rate": 0.0,
      "distance_km": 1.0,
      "services": [
        "Plumbing"
      ],
      "category_name": "Home repairs",
      "portfolio_sample": null
    }
  ],
  "total": 2,
  "page": 1,
  "page_size": 20,
  "total_pages": 1,
  "search_location": {
    "latitude": 6.5,
    "longitude": 3.35
  },
  "filters_applied": {
    "radius_km": 100.0,
    "verified_only": false
  }
}
```

Filtered and sorted, 200 (capture 04). Request:
`/api/v1/search/artisans?latitude=6.5&longitude=3.35&radius_km=100&verified_only=true&min_rating=4&min_hourly_rate=2000&max_hourly_rate=5000&sort_by=rating&sort_order=desc&service_ids=1&page_size=100`

`filters_applied` echoes what was used:

```json
{
  "radius_km": 100.0,
  "verified_only": true,
  "service_ids": [
    1
  ],
  "min_hourly_rate": 2000.0,
  "max_hourly_rate": 5000.0,
  "min_rating": 4.0
}
```

No match, 200 (capture 06):

```json
{
  "results": [],
  "total": 0,
  "page": 1,
  "page_size": 20,
  "total_pages": 0,
  "search_location": {
    "latitude": 6.5,
    "longitude": 3.35
  },
  "filters_applied": {
    "radius_km": 100.0,
    "verified_only": false,
    "min_rating": 5.0
  }
}
```

Errors. Note the two different `detail` shapes (string vs list):

`service_ids=a,b`, 422 (capture 07):

```json
{
  "detail": "service_ids must be a comma-separated list of numbers"
}
```

`min_rating=9`, 422 (capture 08):

```json
{
  "detail": [
    {
      "type": "less_than_equal",
      "loc": [
        "query",
        "min_rating"
      ],
      "msg": "Input should be less than or equal to 5",
      "input": "9",
      "ctx": {
        "le": 5.0
      }
    }
  ]
}
```

## `service_radius_km` is nullable

It is `null` for artisans who never set one, on search results, `GET /profiles/artisans/{id}`,
`GET/PUT /profiles/artisans/me` and the availability toggle response. Do not render `null` as `0` or
prefill a number into the edit form: saving that number would add a limit the artisan did not choose.
New artisans have no radius, and the migration clears existing 10 km values (the old default).

### Setting and removing it: `PUT /profiles/artisans/me`

Send the two fields **only when the artisan changed the radius field**:

| Body | Effect | Capture |
|---|---|---|
| `{"service_radius_km": 25, "service_radius_edited": true}` | set (1 to 100) | 15 |
| neither key | unchanged | 16 |
| `{"service_radius_km": null, "service_radius_edited": true}` | limit removed | 17 |
| `{"service_radius_km": 10}` while unset, no `service_radius_edited` | ignored | 18 |

The last row protects against older app builds, which show 10 when no radius is set and send it back
with every save. Without `service_radius_edited`, any other number still applies, and `null` still
clears.

Cleared, 200 (capture 17, shortened):

```json
{
  "id": "58b8e17d-2dd7-4a73-97bb-94160901883a",
  "full_name": "Emeka Radius",
  "service_radius_km": null
}
```

Out of range, 422 (capture 19):

```json
{
  "detail": [
    {
      "type": "less_than_equal",
      "loc": [
        "body",
        "service_radius_km"
      ],
      "msg": "Input should be less than or equal to 100",
      "input": 101,
      "ctx": {
        "le": 100.0
      }
    }
  ]
}
```

`PATCH /profiles/artisans/me/availability`, 200 (capture 02):

```json
{
  "id": "9ab2965e-4105-428a-bd3b-caa49f2c4412",
  "full_name": "Dayo Away",
  "email": "capture5@example.test",
  "phone_number": "+2348000000005",
  "profile_picture_url": null,
  "bio": null,
  "user_type": "artisan",
  "location_address": "Placeholder area, Lagos",
  "service_radius_km": null,
  "hourly_rate_min": null,
  "hourly_rate_max": null,
  "years_of_experience": null,
  "specialization": null,
  "is_verified": false,
  "verified_at": null,
  "verification_status": "unverified",
  "availability_status": "offline",
  "average_rating": 0.0,
  "total_ratings": 0,
  "total_jobs_completed": 0,
  "response_time_avg_minutes": null,
  "acceptance_rate": 0.0,
  "created_at": "2026-12-14T17:40:39.771429Z"
}
```

## Public profile of an unavailable artisan

`GET /profiles/artisans/{id}` still returns 200, so a profile reached from a booking or a deep link
loads. Read `availability_status`; anything other than `available` should disable booking (capture 10):

```json
{
  "id": "9ab2965e-4105-428a-bd3b-caa49f2c4412",
  "full_name": "Dayo Away",
  "profile_picture_url": null,
  "bio": null,
  "location_address": "Placeholder area, Lagos",
  "service_radius_km": null,
  "hourly_rate_min": null,
  "hourly_rate_max": null,
  "years_of_experience": null,
  "specialization": null,
  "is_verified": false,
  "availability_status": "offline",
  "average_rating": 0.0,
  "total_ratings": 0,
  "total_jobs_completed": 0,
  "response_time_avg_minutes": null
}
```

## `POST /bookings`

New refusal, 409, when the artisan is `busy` or `offline` (capture 12). Show `detail.message`:

```json
{
  "detail": {
    "code": "artisan_unavailable",
    "message": "This artisan isn't taking new bookings right now. Please choose another artisan."
  }
}
```

`job_address` is what the customer typed (5 to 500 characters). Success, 201 (capture 13, shortened):

```json
{
  "id": 1,
  "booking_reference": "BK-2026-000001",
  "artisan_id": "ee8fece9-2492-4d8e-b0c7-60ce16e1f2df",
  "job_date": "2026-12-15T17:40:40.172096Z",
  "job_address": "12 Placeholder Close, Ikeja, Lagos",
  "job_latitude": 6.5,
  "job_longitude": 3.35,
  "budget_min": "0.00",
  "budget_max": "0.00",
  "status": "pending"
}
```

Too short, 422 (capture 14):

```json
{
  "detail": [
    {
      "type": "string_too_short",
      "loc": [
        "body",
        "job_address"
      ],
      "msg": "String should have at least 5 characters",
      "input": "Home",
      "ctx": {
        "min_length": 5
      }
    }
  ]
}
```

Existing bookings are not affected: an artisan who goes offline can still accept, start and complete
them. That is covered by a test, not captured.

## UX the app must handle

- An artisan can go offline between the list loading and the tap. Expect the 409 and offer another artisan.
- Re-sending an edited request (create new, then cancel old) is a new booking, so it can get the 409;
  keep the old booking when it does.

## Verification

| Behaviour | Captured live | Tests |
|---|---|---|
| Offline artisan hidden from search and summary | yes (03, 09) | yes (busy and offline) |
| Artisan radius shorter than distance hidden; `null` shown | yes (03) | yes |
| Filters and `filters_applied` | yes (04, 06) | yes |
| Sorting with missing values last | price only (05) | yes |
| `category_id` + `service_ids` together | no | yes |
| 422 shapes | yes (07, 08, 14) | 07 |
| 409 `artisan_unavailable` | yes (12) | yes |
| Radius set, left alone, cleared, old-app 10 ignored | yes (15 to 19) | yes |
| `/search/services/availability` | no | yes |
