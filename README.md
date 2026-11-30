# High-Concurrency Ticket Booking System

[![CI](https://github.com/ItsAvi003/High-Concurrency-Ticket-Booking-System/actions/workflows/ci.yml/badge.svg)](https://github.com/ItsAvi003/High-Concurrency-Ticket-Booking-System/actions/workflows/ci.yml)

A Django + DRF + PostgreSQL + Redis + Celery backend that sells the last seat exactly once:
under 100 simultaneous buyers, with Redis down, when a worker crashes, when a payment
webhook arrives five times or after the hold has expired.

**In numbers**

- 100 parallel requests for 10 seats: exactly 10 sold, 90 clean 409s, for both locking strategies.
- Load test, 300 users for 3 minutes through Nginx: 54,019 requests, 0 failures, p95 85 ms, and
  a post-run integrity check with 0 violations ([docs/load-test.md](docs/load-test.md)).
- Event list on 1,000,000 seats: 1,268 ms down to 13.6 ms; hold sweep 37 ms down to 0.49 ms
  ([docs/performance.md](docs/performance.md)).
- 433 tests, 97% coverage, CI on every push.

Per-phase design notes and interview Q&A: [LEARNING_NOTES.md](LEARNING_NOTES.md). Goals:
[PROJECT_SPEC.md](PROJECT_SPEC.md).

## Architecture

```mermaid
flowchart LR
    client([Browser or app]) -->|HTTPS| nginx
    razorpay([Razorpay]) -->|signed webhooks| nginx
    nginx["Nginx<br/>static files, request id,<br/>real client IP"] --> web
    web["gunicorn + Django/DRF<br/>3 workers x 4 threads"]
    web -->|"row locks, constraints<br/>(source of truth)"| pg[("PostgreSQL 17")]
    web -->|"hold filter, rate limits,<br/>response cache, task queue"| redis[("Redis 7")]
    web -->|orders| rzpapi([Razorpay API])
    beat["Celery beat<br/>(schedules)"] --> redis
    redis -->|broker| worker["Celery worker<br/>PDFs, email, refunds, sweeps"]
    worker --> pg
    worker -->|refunds| rzpapi
    worker -->|SMTP| mail([Mail server])
    worker --> media[("Ticket PDFs<br/>shared volume")]
    web --> media
```

**Who decides what.** Postgres is the only source of truth. Redis and Celery make things faster
and tidier, and the system stays correct without either:

| Component | Job | If it's down |
|-----------|-----|--------------|
| Postgres | Seat locks, version checks, unique and check constraints, all money state | No bookings; `/health/ready/` returns 503 |
| Redis | Rejects requests for held seats early, rate limits, caches the event list, Celery broker | Bookings go straight to Postgres (about 20x slower to reject); no rate limits or cache; readiness 200 "degraded" |
| Celery | Ticket PDFs, emails, refunds, expiring holds | Seats stay sellable (buyers retire expired holds themselves); emails and refunds wait for the sweeps |

### Buying a seat

```mermaid
sequenceDiagram
    autonumber
    participant U as Buyer
    participant A as Django
    participant R as Redis
    participant P as Postgres
    participant Z as Razorpay
    participant W as Celery worker
    U->>A: POST /bookings/ {seat} + Idempotency-Key
    A->>R: SET seat_hold:{id} NX EX 10 (claim)
    A->>P: SELECT seat FOR UPDATE, check, mark held, INSERT booking (pending)
    A->>R: key now lasts as long as the 10-minute hold
    A-->>U: 201 pending, hold_expires_at
    U->>A: POST /payments/ {booking}
    A->>Z: create order
    A-->>U: order for Razorpay Checkout
    U->>Z: pays
    Z->>A: webhook payment.captured (HMAC-signed, maybe repeated)
    A->>P: one transaction: store event id (unique), lock seat/booking/payment, confirm
    A-->>Z: 200 (a repeat gets 200 "duplicate")
    A->>W: on commit: generate ticket PDF, then email it
```

## Quick start

Requires Docker Desktop.

```bash
# Development: auto-reload, readable logs, emails printed by the worker
cp .env.example .env
docker compose up --build                          # http://localhost:8000/api/docs/
docker compose run --rm web pytest                 # 433 tests against real Postgres + Redis
docker compose run --rm web pytest -m "not concurrency"   # fast loop, skips threaded tests
docker compose exec web python manage.py createsuperuser  # gets role=admin

# Production-shaped: Nginx + gunicorn + prod settings + JSON logs, on http://localhost:8080
cp .env.prod.example .env.prod                     # set DJANGO_SECRET_KEY and passwords
docker compose -f docker-compose.prod.yml up -d --build
```

API docs: Swagger UI at `/api/docs/`, ReDoc at `/api/redoc/`, OpenAPI schema at `/api/schema/`.
Log in with `POST /api/v1/auth/token/`, then send `Authorization: Bearer <access>`.

**Docker on Windows:** if a build fails with `additional privileges requested: pass
"--allow=fs.read=docker\\django\\Dockerfile"`, that's a buildx 0.38 issue with Windows paths.
Set `BUILDX_BAKE_ENTITLEMENTS_FS=0` before building (`$env:BUILDX_BAKE_ENTITLEMENTS_FS="0"` in
PowerShell, `export BUILDX_BAKE_ENTITLEMENTS_FS=0` in Git Bash).

## API

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/health/live/`, `/health/ready/` | Liveness (no dependencies); readiness (503 if Postgres is down, 200 "degraded" if only Redis is) |
| POST | `/api/v1/auth/register/` | Sign up (always role `user`) |
| POST | `/api/v1/auth/token/`, `token/refresh/`, `logout/` | JWT login, rotation, refresh-token blacklist |
| GET | `/api/v1/auth/me/` | Current user |
| GET, PATCH | `/api/v1/users/`, `/users/<id>/role/` | Admin: list users, change roles |
| GET (+ admin writes) | `/api/v1/venues/` | Venues, each with its next 3 events |
| GET | `/api/v1/events/`, `/events/<id>/` | Published upcoming events: cached, keyset-paginated, filters `city`, `starts_after`, `starts_before` |
| GET | `/api/v1/events/<id>/seats/` | Live seat map, filter `status` |
| CRUD | `/api/v1/organizer/events/` | An organizer's own events (draft -> published -> cancelled) |
| POST | `/api/v1/bookings/` | Hold a seat for 10 minutes. 201, 409 taken or ticket limit, 429 rate limit |
| GET | `/api/v1/bookings/`, `/bookings/<id>/` | Your bookings with `payment_status`, `ticket_ready` |
| POST | `/api/v1/bookings/<id>/cancel/` | Release a pending hold (idempotent) |
| GET | `/api/v1/bookings/<id>/ticket/` | The PDF ticket, with a signed QR code |
| POST | `/api/v1/payments/` | Razorpay order for a held booking (one per booking) |
| POST | `/api/v1/payments/verify/` | Checkout's signed result |
| POST | `/api/v1/payments/webhooks/razorpay/` | Razorpay events, HMAC-verified, exactly-once |

`POST /bookings/` and `POST /payments/` take an optional `Idempotency-Key` header: a retry with
the same key replays the first response (`Idempotent-Replayed: true`) instead of acting again.

## How the hard parts work

**The last seat.** Two strategies in [apps/bookings/services.py](apps/bookings/services.py):
pessimistic (default, `SELECT ... FOR UPDATE OF "events_seat"`) and optimistic (version column,
compare-and-swap UPDATE, bounded retries). Beneath both, a partial unique index allows at most one
active booking per seat, so even a bug in the locking can't double-sell. A deliberately naive version
in the tests lets 19 of 20 parallel requests through its availability check; only the index stops it.

**Holds.** A booking starts `pending` and owns its seat until `hold_expires_at`. Redis keys
(`SET NX`, Lua compare-and-delete, a circuit breaker) reject doomed requests early but never
authorize anything. Expiry is decided by the timestamp: a buyer who finds an expired hold retires it
in the same transaction, and a Celery sweep (with `SKIP LOCKED`) tidies the rest.

**Payments.** Razorpay orders, Checkout signature verification, and webhooks (HMAC over the raw
body, constant-time compare, fail closed). A webhook's event id is stored under a unique constraint
in the same transaction as its effects: exactly-once processing. A state machine makes repeats and
out-of-order events no-ops. Money that arrives after the hold ended either gets the seat (if still
free) or is refunded by a Celery task. `PAYMENTS_GATEWAY=fake` plus `manage.py simulate_payment`
runs the whole flow without a Razorpay account.

**Background work.** Ticket PDF, then email, as a Celery chain queued on commit. `acks_late`,
`reject_on_worker_lost` and prefetch 1, so a worker killed mid-task loses nothing (tested live with
`SIGKILL`); every task is safe to run twice. Retries use exponential backoff with jitter, only for
errors that can go away; permanent refund failures become `refund_failed` for a person. Sweeps
every 15 minutes catch anything lost.

**Limits.** Atomic sliding-window rate limits in Redis (one Lua script; under 50 simultaneous
requests at a limit of 10 it allowed exactly 10, DRF's built-in throttle allowed 50). Per IP for
login and signup, per user for bookings and payments, and the trusted proxy count is set explicitly
so a fake `X-Forwarded-For` can't dodge a limit. At most 6 tickets per user per event, enforced in
Postgres with an advisory lock.

**Performance.** Seat counts as correlated subqueries (93x faster than `COUNT ... GROUP BY` on 1M
seats), keyset pagination (page 100 as fast as page 1), two partial indexes built concurrently, a
versioned Redis cache invalidated on commit, and a test that fails any list endpoint whose query
count grows with its rows. Two candidate indexes were measured and rejected.

## Design decisions and tradeoffs

| Decision | Instead of | Why |
|----------|-----------|-----|
| Postgres decides; Redis and Celery only help | Redis as the hold store | Redis can lose data and has no constraints. Being wrong in Redis costs speed, never a double sale |
| Pessimistic locking by default | Optimistic | Hot seats are the norm in ticketing; it was as fast or faster under contention and needs no retries |
| Lock only the seat row (`FOR UPDATE OF`) | Plain `FOR UPDATE` with a JOIN | Plain FOR UPDATE also locks the event row, serializing every booking for an event |
| Partial unique index as the last line | Trusting application code | Postgres refuses a second active booking whatever code path runs |
| Lazy expiry + periodic sweep | A delayed task per hold | Correct with Celery down; a sweep heals itself, a lost delayed task doesn't |
| Webhook dedupe in the same transaction as the effect | Dedupe first, process after | A crash between the two would mark an event done that never happened |
| At-least-once emails | At-most-once | A duplicate email beats a missing ticket; exactly-once needs the provider's help |
| Own sliding-window limiter | DRF throttling | DRF's read-modify-write lets concurrent requests through (measured 50 of 50) |
| Limiter fails open, signatures fail closed | One policy for both | A limiter protects capacity; a signature protects money |
| Subqueries for seat counts | Denormalized counter | 93x faster with no extra writes on the hottest rows |
| Keyset pagination | OFFSET / DRF CursorPagination | OFFSET does work for skipped rows; DRF's cursor positions on the first field only |
| Versioned cache keys, bump on commit | Deleting keys | One event appears in many cached pages; bumping before commit could re-cache old data |
| Migrations as a one-off job | `migrate` on container start | Replicas never race, and nothing serves an unmigrated schema |

## How to scale to 10x

Measured starting point ([docs/load-test.md](docs/load-test.md)): one web container with 3 workers
saturates at about 670 requests/s, **CPU-bound in Python** (340% CPU) while **Postgres sits at 16%**.
With 8 workers, the same laptop served 1,172 requests/s. In order:

1. **More web processes and containers.** The web tier is stateless (JWT auth, no sessions, shared
   Redis and Postgres), so put N containers behind a load balancer. This is the measured bottleneck.
2. **PgBouncer before scaling out.** Each gunicorn thread holds a Postgres connection: 3 x 4 = 12 per
   container, 120 for 10 containers, and every Postgres connection is a process. Transaction-mode
   pooling works with this code: row locks and `pg_advisory_xact_lock` are transaction-scoped. Session
   advisory locks or prepared statements would not survive it.
3. **Serve reads closer to users.** The public event list is identical for everyone: add
   `Cache-Control` and a CDN in front, so most reads never reach Django. Read replicas can serve the
   seat map and lists, never booking decisions (replication lag).
4. **Split Redis by job.** Broker (needs `noeviction` and persistence), cache (`allkeys-lru`), and holds
   plus rate limits: one instance has to compromise between those eviction policies today.
5. **Scale Celery separately**, with queues per task type, so a burst of emails can't delay refunds.
6. **Flash sales beyond that.** Contention is already per seat, not one counter, and Redis sheds
   doomed requests before Postgres. For a sale with 100x more buyers than seats, add a virtual waiting
   room at the edge that admits buyers in batches.
7. **Postgres last.** Vertical scaling first, then partitioning bookings by time and archiving past
   events. The partial indexes already keep hot indexes small as tables grow.
8. **Measure throughout.** Metrics (request rate, p95, pool usage, queue depth), tracing, and the
   integrity check after every load test.

## Testing and CI

- **433 tests, 97% coverage** of application code ([pyproject.toml](pyproject.toml) lists what is
  excluded and why). Real Postgres and Redis, no mocks for the database.
- **Concurrency tests** (marked `concurrency` automatically): real threads, each with its own
  Postgres connection, released together by a barrier.
- **Mutation-checked**: each safety rule was deliberately broken to confirm a test fails.
- **CI** ([.github/workflows/ci.yml](.github/workflows/ci.yml)): ruff, migrations up to date, OpenAPI schema
  with zero warnings, the full suite with a coverage threshold, `check --deploy`, and both production
  images built.
- **Operational commands**: `check_integrity` (booking invariants), `perf_report` and `seed_perf_data`
  (EXPLAIN ANALYZE at scale), `compare_locking` (locking benchmark), `seed_loadtest` (Locust data),
  `simulate_payment` (signed webhooks without Razorpay).

## Known limitations

- One booking is one seat (no multi-seat orders), one price per event, one currency.
- No refunds for paid bookings initiated by users, and cancelling an event doesn't refund its tickets.
- No payment reconciliation job against Razorpay's API (a webhook that never arrives and a closed tab
  leave a paid-but-unrecorded payment until support steps in).
- Ticket PDFs on a shared volume rather than object storage; no CDN.
- Sweeps rather than a transactional outbox for lost tasks; emails can be duplicated in a crash window.
- TLS is not terminated in the local production stack (`DJANGO_HTTPS=false`).

## Project layout

```
apps/
  accounts/       custom user, roles, JWT auth, permissions
  events/         venues, events, seats; public and organizer APIs; listing cache
  bookings/       locking strategies, holds (Redis), expiry, ticket limit
  payments/       Razorpay client, webhooks, payment state machine, refunds
  notifications/  ticket PDFs and confirmation emails
  core/           health, request ids, idempotency keys, rate limiting, pagination, ops commands
config/           settings (base/dev/prod/test), Celery, gunicorn, logging
docker/           Dockerfile (app and nginx targets), nginx.conf
docs/             performance.md, load-test.md
loadtests/        Locust scenario
```

## Progress

- [x] Phase 0: Project foundation
- [x] Phase 1: Auth and roles
- [x] Phase 2: Core domain models and read APIs
- [x] Phase 3: Concurrency-safe booking
- [x] Phase 4: Seat hold with expiry
- [x] Phase 5: Idempotent payment flow (Razorpay)
- [x] Phase 6: Async work and reliability
- [x] Phase 7: Performance
- [x] Phase 8: Production readiness
