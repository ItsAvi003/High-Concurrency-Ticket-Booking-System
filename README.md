# High-Concurrency Ticket Booking System

Django + DRF + PostgreSQL + Redis + Celery backend that sells the last seat exactly once.
See [PROJECT_SPEC.md](PROJECT_SPEC.md) for the goals and [LEARNING_NOTES.md](LEARNING_NOTES.md)
for per-phase design notes.

## Quick start

Requires Docker Desktop.

```bash
cp .env.example .env
docker compose up --build          # web on http://localhost:8000
curl http://localhost:8000/health/ready/
docker compose run --rm web pytest # test suite against real Postgres + Redis
docker compose exec web python manage.py createsuperuser   # gets role=admin
```

Roles: `user` books tickets, `organizer` manages events, `admin` manages the platform.
Send the access token as `Authorization: Bearer <token>`.

**Docker on Windows:** if a build fails with `additional privileges requested: pass
"--allow=fs.read=docker\\django\\Dockerfile"`, that's a buildx 0.38 issue with Windows paths,
not this project. Set `BUILDX_BAKE_ENTITLEMENTS_FS=0` in your environment before building
(`$env:BUILDX_BAKE_ENTITLEMENTS_FS="0"` in PowerShell, `export BUILDX_BAKE_ENTITLEMENTS_FS=0` in Git Bash).

## Endpoints so far

| Method | Path             | Purpose                                         |
|--------|------------------|-------------------------------------------------|
| GET    | `/health/live/`  | Liveness: process is up, no dependency checks   |
| GET    | `/health/ready/` | Readiness: 503 if Postgres is down; 200 "degraded" if only Redis is |
| -      | `/admin/`        | Django admin                                    |
| POST   | `/api/v1/auth/register/`      | Sign up (always role `user`)        |
| POST   | `/api/v1/auth/token/`         | Login: email + password -> access + refresh JWT |
| POST   | `/api/v1/auth/token/refresh/` | New access + rotated refresh token  |
| POST   | `/api/v1/auth/logout/`        | Blacklist a refresh token           |
| GET    | `/api/v1/auth/me/`            | Current user (any role)             |
| GET    | `/api/v1/users/`              | List users (admin role)             |
| PATCH  | `/api/v1/users/<id>/role/`    | Change a user's role (admin role)   |
| GET    | `/api/v1/venues/`             | List venues (public); POST/PATCH/DELETE admin role |
| GET    | `/api/v1/events/`             | Published upcoming events (public, cached). Filters: `city`, `starts_after`, `starts_before`. Keyset-paginated: follow `next` |
| GET    | `/api/v1/events/<id>/`        | Event detail (public)               |
| GET    | `/api/v1/events/<id>/seats/`  | Seat map (public). Filter: `status`; `page_size` up to 1000 |
| CRUD   | `/api/v1/organizer/events/`   | Organizer's own events (admin sees all). Only drafts can be deleted |
| POST   | `/api/v1/bookings/`           | `{"seat": id}` -> 201 and a 10-minute hold, 409 if taken, 400 if event not bookable |
| GET    | `/api/v1/bookings/`           | Your bookings, newest first, with `payment_status` and `ticket_ready` (admin: all). Keyset-paginated |
| POST   | `/api/v1/bookings/<id>/cancel/` | Cancel a pending booking, freeing the seat (idempotent) |
| GET    | `/api/v1/bookings/<id>/ticket/` | The PDF ticket of a paid booking (404 until generated) |
| POST   | `/api/v1/payments/`           | `{"booking": id}` -> Razorpay order for Checkout (201 new, 200 existing) |
| GET    | `/api/v1/payments/<id>/`      | Your payment's status               |
| POST   | `/api/v1/payments/verify/`    | Checkout's signed result -> confirms the booking |
| POST   | `/api/v1/payments/webhooks/razorpay/` | Razorpay server-to-server events (signature-checked) |
| GET    | `/api/v1/payments/checkout/`  | DEBUG only: a page that opens real test-mode Checkout |

`POST /bookings/` and `POST /payments/` accept an `Idempotency-Key` header: a retry with the
same key replays the first response (`Idempotent-Replayed: true`) instead of acting again.

## Concurrency: selling the last seat exactly once

Two strategies in [apps/bookings/services.py](apps/bookings/services.py), chosen by
`BOOKING_LOCK_STRATEGY`:

- **pessimistic** (default): `SELECT ... FOR UPDATE OF "events_seat"`, then check and write.
- **optimistic**: read `version`, then `UPDATE ... WHERE version = <read>`; on 0 rows re-read
  (up to 3 attempts).

Underneath both, a partial unique index (`seat_id WHERE status IN ('pending','confirmed')`)
makes a double booking impossible even if the application logic were wrong.

Proof: `test_100_parallel_requests_for_10_seats_sell_exactly_10` fires 100 parallel HTTP
requests (100 threads, 100 DB connections) at 10 seats: exactly 10 x 201 and 90 x 409, for both
strategies. A deliberately naive check-then-act version in the same file lets 19 of 20
requests pass the availability check for a single seat; only the DB index stops it.

`python manage.py compare_locking --requests 100 --rounds 5` (median of 5, local Docker).
`redis+db` is the real entry point: the Redis filter in front of the default strategy.

| scenario      | strategy    | booked | 409s | retries | wall ms | p50 ms | p95 ms |
|---------------|-------------|-------:|-----:|--------:|--------:|-------:|-------:|
| hot seat      | pessimistic |      1 |   99 |       0 |    1035 |    655 |    942 |
| hot seat      | optimistic  |      1 |   99 |      99 |     947 |    655 |    849 |
| hot seat      | redis+db    |      1 |   99 |       0 |     119 |     27 |     42 |
| 10 seats      | pessimistic |     10 |   90 |       0 |     718 |    526 |    655 |
| 10 seats      | optimistic  |     10 |   90 |      90 |     985 |    719 |    901 |
| 10 seats      | redis+db    |     10 |   90 |       0 |     174 |     36 |    135 |
| no contention | pessimistic |    100 |    0 |       0 |     817 |    715 |    761 |
| no contention | optimistic  |    100 |    0 |       0 |     870 |    691 |    796 |
| no contention | redis+db    |    100 |    0 |       0 |     892 |    799 |    850 |

The filter makes rejections about 20x faster and costs about 10% when there is nothing to
reject. Latencies include 100 Python threads opening fresh connections at once, so compare
rows, not absolutes.

## Holds: what each component is responsible for

A booking starts `pending` and holds its seat for 10 minutes (`hold_expires_at`).

| Component | Job | If it is down |
|-----------|-----|---------------|
| Postgres  | Decides whether a seat is held. Row lock, version check, partial unique index | No bookings: `/health/ready/` returns 503 |
| Redis     | `seat_hold:<id>` key with a TTL: rejects doomed requests early | Bookings work through Postgres, about 20x slower to reject. Readiness says "degraded" |
| Celery    | Every 60s, returns expired holds' seats to sale, so the seat map is accurate | Seats stay sellable: a buyer retires an expired hold on the spot. The seat map shows them as held until someone tries |

`test_100_parallel_requests_for_10_seats_with_redis_down` proves exactly 10 sell with no
Redis at all, and `test_buyers_and_sweepers_racing_for_one_expired_hold` races 20 buyers
against 5 sweepers.

## Data model

```
Venue (rows x seats_per_row)
  └── Event (organizer, status: draft -> published -> cancelled)
        └── Seat (row_number, number, price, status)   one row per seat per event
              └── Booking (user, status, amount)        at most one active booking per seat
```

## Payments (Razorpay)

```
POST /bookings/  ->  pending booking, seat held 10 min
POST /payments/  ->  Razorpay order (one per booking, however many clicks)
   Checkout in the browser
     |-> POST /payments/verify/            (browser: HMAC of order_id|payment_id)
     '-> POST /payments/webhooks/razorpay/ (Razorpay: HMAC of the raw body)
            both -> record_capture(): lock seat, booking, payment; repeats are no-ops
   confirmed, seat booked    |   or   refund owed -> Celery refund task
```

- Webhooks are processed exactly once: the event id is stored under a unique constraint in
  the same transaction as its effects. Duplicates get `200 {"status": "duplicate"}`.
- Out-of-order events are safe: a `payment.failed` arriving after a capture changes nothing.
- Money that arrives after the hold ended: if nobody took the seat, the payer gets it; if
  someone did, or the booking was cancelled, or the event was, the payment is refunded.

**Without a Razorpay account** (`PAYMENTS_GATEWAY=fake`, the default): create the payment as
normal, then pretend to be Razorpay:

```bash
docker compose exec web python manage.py simulate_payment <booking_id>            # capture
docker compose exec web python manage.py simulate_payment <booking_id> --repeat 3 # retries
docker compose exec web python manage.py simulate_payment <booking_id> --event payment.failed
```

**Real test mode**: in `.env`, set `PAYMENTS_GATEWAY=razorpay`, `RAZORPAY_KEY_ID`,
`RAZORPAY_KEY_SECRET` (Dashboard, Test Mode, API Keys) and `RAZORPAY_WEBHOOK_SECRET`. Open
http://localhost:8000/api/v1/payments/checkout/ and pay with card 4111 1111 1111 1111. For
webhooks, expose port 8000 (for example `ngrok http 8000`), add
`https://<tunnel>/api/v1/payments/webhooks/razorpay/` in Dashboard, Webhooks, with the same
secret, and subscribe to `payment.captured`, `order.paid`, `payment.failed` and `refund.processed`.
Automatic capture must be on (the test-mode default), since bookings are confirmed on capture.

## Background work and reliability

| Task | Runs | On failure |
|------|------|------------|
| `generate_ticket_pdf`, then `send_booking_confirmation` | After a payment is confirmed (`on_commit`, as a chain) | Retried with exponential backoff and jitter (up to 8 times, waits capped at 5 min); then `send_missing_confirmations` picks it up |
| `refund_payment` | When money must go back | Temporary Razorpay errors (network, 5xx, 429) retried with backoff; permanent ones (other 4xx) set `refund_failed` and log CRITICAL; `retry_stuck_refunds` re-queues anything left pending |
| `release_expired_holds` | Every minute | Next run picks up where it left off |
| `send_missing_confirmations`, `retry_stuck_refunds` | Every 15 minutes | Safety nets for lost or exhausted tasks |
| `purge_idempotency_keys`, `flush_expired_tokens` | Daily | Housekeeping |

A worker killed mid-task loses nothing: `acks_late` + `reject_on_worker_lost` + prefetch 1 mean
the message is acknowledged only after the task finishes, so it's delivered again, and every
task is safe to repeat. Emails are at-least-once: a crash between sending and recording can
send one twice, never zero times. The web request id is carried into task logs.

**Limits.** `POST /bookings/`: 10/minute per user. Payments: 20/minute per user. Login and
signup: 10/minute per IP. Each is an atomic sliding window in Redis (a 429 comes with
`Retry-After`), and it fails open if Redis is down. Independently, at most 6 tickets (live holds
plus paid) per user per event, enforced in Postgres with an advisory lock. Under 50
simultaneous requests with a limit of 10, this limiter allowed exactly 10; DRF's built-in
throttle allowed 50.

## Performance

Measured with EXPLAIN ANALYZE on 1,000,000 seats and 200,000 bookings; method, plans and
rejected indexes in [docs/performance.md](docs/performance.md).

| | Before | After | Change |
|-|-------:|------:|--------|
| Event list, page 1 | 1,268 ms | 13.6 ms | seat counts as subqueries, not `COUNT ... GROUP BY` |
| Event list, page 100 | 1,589 ms | 13.4 ms | keyset pagination, not `OFFSET` |
| Hold sweep | 37.0 ms | 0.49 ms | partial index on pending holds |
| `GET /events/` | 33.5 ms | 4.8 ms | Redis response cache |

- **No N+1s:** `apps/core/tests/test_query_counts.py` checks that every list endpoint runs the
  same number of queries for 1 row and for 5. The event list is 1 query; "my bookings" is 2.
- **Keyset pagination** on the event list and bookings: `(starts_at, id) > cursor`, no `COUNT(*)`,
  stable while rows are added. The seat map keeps page numbers, since it needs a total.
- **Cache:** event list and detail in Redis for 30s (`EVENT_LISTING_CACHE_SECONDS`). Any event or
  venue save invalidates at once (a version key, bumped on commit); seat counts may lag by up to
  the TTL. Fails open if Redis is down.
- **Indexes** are built with `CREATE INDEX CONCURRENTLY`, so migrations don't block writes.

## Progress

- [x] Phase 0: Project foundation
- [x] Phase 1: Auth and roles
- [x] Phase 2: Core domain models and read APIs
- [x] Phase 3: Concurrency-safe booking
- [x] Phase 4: Seat hold with expiry
- [x] Phase 5: Idempotent payment flow (Razorpay)
- [x] Phase 6: Async work and reliability
- [x] Phase 7: Performance
- [ ] Phase 8: Production readiness
