# Learning Notes

Condensed revision notes, one section per phase.

---

## Phase 0: Project foundation

### What exists
- Docker Compose stack: `web` (Django dev server), `db` (Postgres 17), `redis` (Redis 7).
  `web` starts only after the `db` and `redis` healthchecks pass.
- Settings split: `base.py` (shared, reads env vars) -> `dev.py` / `prod.py` / `test.py`.
- Custom `accounts.User`: email login, no username, emails stored lowercase.
- `/health/live/` (process up) and `/health/ready/` (Postgres + Redis reachable, else 503).
- `RequestIdMiddleware` + `RequestIdFilter`: every log line and response carries `X-Request-ID`.
- Logs go to stdout; JSON in prod (`LOG_JSON=true`), readable text in dev.

### Concepts
- **12-factor config**: code is the same everywhere; environment variables change behaviour.
  Secrets never live in git (`.env` is gitignored, `.env.example` is the template).
- **Settings inheritance**: `from .base import *`, then override. Which file loads is chosen by
  `DJANGO_SETTINGS_MODULE`. `manage.py` defaults to dev, `wsgi.py` defaults to prod.
- **Custom user model first**: `AUTH_USER_MODEL` must be set before the first migration. Every
  FK to users points at that table; switching later means hand-written migrations on live data.
- **Manager vs model**: the manager (`User.objects`) owns table-level operations like
  `create_user`; the model owns row behaviour like `save()`.
- **`get_by_natural_key`**: what Django's auth backend calls at login. Overridden so login is
  case-insensitive.
- **Liveness vs readiness**: liveness failure means "restart me"; readiness failure means "stop
  sending me traffic". Liveness must not check dependencies, or a Redis blip restarts every pod.
- **ContextVar**: like a global, but each thread / async task sees its own value. Used to
  carry the request id to every log call without passing it around.
- **Logging filter vs formatter**: a filter can modify a record (we add `request_id`); a
  formatter turns the record into text or JSON.
- **Structured logging**: one JSON object per line, so you can query `status=503` instead of grepping.

### Decisions and tradeoffs
- Email-only login (custom manager) rather than keeping `username`: one identifier, no confusion.
- Lowercase the whole email, not just the domain. The RFC technically allows case-sensitive
  local parts, but no real provider uses that, and duplicate accounts are worse.
- Plain Django views for health checks, not DRF: probes should skip auth, throttling and content negotiation.
- Health checks have short timeouts: a hanging probe is worse than a failed one.
- Health response hides error details; full traceback goes to logs only.
- Request id is reset on the `request_finished` signal, not in the middleware, because Django
  writes its 4xx/5xx log lines after the middleware chain returns.
- Incoming `X-Request-ID` is accepted only if it matches `[A-Za-z0-9-_.]{1,64}` (prevents log injection).
- Django 5.2 LTS (security support to April 2028) over 6.0.

### Shortcuts (and the real-world version)
- Dev container runs `migrate` on start. In production, migrations run as a separate one-off
  job before the rollout, so several replicas don't race to migrate.
- Dev server (`runserver`) is used; gunicorn behind Nginx comes in Phase 8.
- Postgres/Redis passwords are trivial and in `.env`. Real deployments use a secrets manager.
- Redis readiness check opens a new connection per probe. Fine at probe frequency; app code
  will use a shared pool.
- Known gap: the Redis socket timeout (1s) does not cover DNS lookup. With the Redis container
  stopped, `/health/ready/` took ~4s to fail. Orchestrator probe timeouts must allow for it.

### Interview Q&A
1. **Why a custom user model on day one?** Changing `AUTH_USER_MODEL` after migrations exist
   breaks every FK to the user table and needs manual data migration. Django's docs recommend
   it for every new project, even if it starts identical to the default.
2. **Liveness vs readiness?** Liveness asks "is the process alive" and triggers a restart on
   failure; it must not depend on Postgres/Redis or an outage restarts everything in a loop.
   Readiness asks "can I serve traffic"; failure removes the instance from the load balancer.
3. **How do you trace one request through logs?** A request id is generated (or accepted from
   Nginx), stored in a ContextVar, added to every record by a logging filter, and returned in
   `X-Request-ID`. A user can quote that id and you search logs for it.
4. **Why ContextVar, not a global or thread-local?** A global is shared by all threads, so concurrent
   requests overwrite each other. Thread-locals break under async. ContextVar works for both.
5. **How are secrets handled?** Read from environment variables via django-environ. `.env` is
   gitignored and dockerignored; `.env.example` documents the keys. `DJANGO_SECRET_KEY` has no
   default, so a misconfigured deploy fails at startup instead of running with a weak key.

---

## Phase 1: Auth and roles

### What exists
- `User.role`: `user` | `organizer` | `admin` (TextChoices, default `user`). Migration 0002 adds
  it; data migration 0003 promotes existing superusers to `admin` (reversible).
- SimpleJWT: login `/auth/token/`, refresh `/auth/token/refresh/` (rotation + blacklist),
  logout `/auth/logout/` (blacklists refresh). Access 15 min, refresh 7 days.
- `/auth/register/` (always role `user`), `/auth/me/`, admin-only `/users/` and `/users/<id>/role/`.
- Permissions in `apps/accounts/permissions.py`: `HasRole` base, `IsOrganizer` (organizer or
  admin), `IsAdminRole`, object-level `IsOwnerOrAdminRole` (for bookings later).
- DRF defaults: JWT auth only, `IsAuthenticated` everywhere unless a view opts out, JSON only,
  page-number pagination (20).

### Concepts
- **Authentication vs authorization**: authN = who are you (JWT check, 401 if it fails);
  authZ = what may you do (permission classes, 403 if denied).
- **401 vs 403**: 401 = no or invalid credentials (with `WWW-Authenticate: Bearer`); 403 = we know
  who you are, and the answer is no.
- **JWT**: `header.payload.signature`, base64url-encoded. The payload is *readable by anyone*,
  only *tamper-proof* (HMAC-SHA256 with SECRET_KEY). Never put secrets in it.
- **Access vs refresh token**: access is short-lived and sent on every request; refresh is
  long-lived and only sent to `/token/refresh/` to get new access tokens.
- **Stateless vs stateful**: access tokens are verified without a DB lookup of the token
  (stateless), so they can't be revoked before expiry. Refresh tokens are tracked in the
  `token_blacklist` tables (stateful), which is what makes logout possible.
- **Rotation**: each refresh issues a new refresh token and blacklists the old one. A stolen
  refresh token dies as soon as either party uses it, and replay is detectable.
- **Permission classes**: `has_permission` runs for every request; `has_object_permission`
  runs only when the view calls `get_object()`. All listed classes must pass (AND).
- **Secure by default**: global `IsAuthenticated`; public views opt out with `AllowAny`.
- **Mass assignment / privilege escalation**: `RegisterSerializer.fields` omits `role`, so
  `{"role": "admin"}` in the body is silently ignored.
- **Data migration**: `RunPython` with `apps.get_model()` (the historical model), plus a
  reverse function so the migration can be rolled back.
- **HS256 key length**: the HMAC key must be at least 32 bytes (RFC 7518). pytest turns
  `InsecureKeyLengthWarning` into an error.

### Decisions and tradeoffs
- Role is **not** in the JWT. `JWTAuthentication` loads the user from the DB on each request,
  and permissions read `request.user.role`, so demotion is immediate (tested). Cost: one
  indexed PK lookup per request. A claim would only save that lookup, and it would go stale
  for up to 15 minutes.
- Role separate from `is_staff`: the API admin role and Django-admin-site access are different
  concerns. `createsuperuser` sets both.
- Admins can't change their own role, to avoid locking out the last admin.
- Admin implies organizer (`IsOrganizer` allows admin), so there's no separate admin-only copy of organizer views.
- Registration returns the user, not tokens; the client logs in next. Simpler, and the
  signup and login flows stay separate (e.g. to add email verification later).
- The duplicate-email race is handled by the DB unique index + `IntegrityError` -> 400 inside
  `transaction.atomic()` (savepoint). The `exists()` check alone is not enough.
- Same 401 message for wrong password and unknown email (no user enumeration via login).

### Shortcuts (and the real-world version)
- **No rate limiting on login/register yet**, so brute force is possible. Added in Phase 6
  (Redis-backed throttling, stricter scope on auth endpoints).
- Blacklist tables grow forever. Real: run `manage.py flushexpiredtokens` daily (Celery beat, Phase 6).
- Tokens are returned in the JSON body. A browser SPA would ideally keep the refresh token in
  an httpOnly, Secure, SameSite cookie to protect it from XSS. That brings CSRF back into scope.
- HS256 with SECRET_KEY. With many services verifying tokens, use RS256 (private key signs,
  public key verifies) so verifiers can't mint tokens.
- No email verification or password reset yet.
- Registration still reveals that an email exists ("already exists"). Real systems often return
  the same response either way and send an email instead.

### Interview Q&A
1. **How does JWT auth work in your project?** Login posts email + password to `/auth/token/`;
   Django's ModelBackend checks the PBKDF2 hash and SimpleJWT returns a 15-min access and 7-day
   refresh token signed with HS256. Clients send `Authorization: Bearer <access>`.
   `JWTAuthentication` verifies the signature and expiry, then loads the user by id.
2. **How do you log out with stateless JWTs?** You can't revoke the access token. It expires in
   15 minutes, which is why it's short. Logout blacklists the *refresh* token in the DB, so no
   new access tokens can be minted. Rotation also blacklists every used refresh token.
3. **Why not put the role in the token?** Because permission checks would trust a value that
   can be up to 15 minutes stale. A demoted admin would keep admin powers. We read role from the
   DB-loaded user, and a test proves a demotion takes effect on the very next request with the
   old token.
4. **401 vs 403?** 401: authentication missing or failed (no token, expired, tampered), with a
   `WWW-Authenticate` header. 403: authenticated, but the permission class says no
   (a `user` calling `/users/`).
5. **How do you stop someone registering as admin?** The serializer's `fields` doesn't include
   `role`, so the input is ignored and the model default (`user`) applies. Roles only change via
   `PATCH /users/<id>/role/`, guarded by `IsAdminRole`. There's a test that posts `role=admin,
   is_staff=true` and asserts a plain user is created.

---

## Phase 2: Core domain models and read APIs

### What exists
- `Venue` (layout only: rows x seats_per_row), `Event` (organizer, venue, times, price,
  status), `Seat` (per-event inventory row), `Booking` (user, seat, status, amount).
- Creating an event generates its seats in the same transaction (`services.create_event_with_seats`,
  `bulk_create` in batches of 1000). 1000 seats ~120 ms.
- Public API: `/events/`, `/events/<id>/`, `/events/<id>/seats/` (AllowAny, read-only, only
  published + upcoming). Organizer API: `/organizer/events/` (ModelViewSet, scoped to own events).
  Venues: read public, write admin.
- `Conflict` (409) exception, and an exception handler mapping `ProtectedError` -> 409.

### Concepts
- **DB constraints vs serializer validation**: serializers give friendly 400s; constraints
  (`CheckConstraint`, `UniqueConstraint`) make Postgres reject bad data from *any* code path.
  Do both: the serializer for UX, the DB for truth.
- **Partial unique index**: `UniqueConstraint(fields=["seat"], condition=Q(status__in=[...]))`
  -> `CREATE UNIQUE INDEX ... WHERE status IN ('pending','confirmed')`. Uniqueness only among
  active bookings, so a seat can be re-booked after a cancellation.
- **on_delete**: CASCADE (seats die with their event), PROTECT (bookings, events' organizer/
  venue: refuse the delete, raising `ProtectedError`). The chain Event -CASCADE-> Seat
  <-PROTECT- Booking means an event with bookings can't be deleted at all.
- **Decimal for money**: floats can't represent 0.1 exactly. DRF serializes Decimal as a string
  ("499.00") so JSON clients don't turn it into a float.
- **N+1 queries**: a list of N events that touches `event.venue` lazily runs 1 + N queries.
  `select_related` (SQL JOIN, for FK/one-to-one) fixes it; `prefetch_related` (a second query
  + Python join) is for reverse FK / M2M. Aggregates via `annotate(Count(...))` run inside one
  GROUP BY query.
- **Custom QuerySet** (`EventQuerySet.publicly_visible()`, `.with_seat_counts()`): named,
  chainable, reusable query logic instead of repeating filters in views.
- **ViewSet + Router**: one class gives list/create/retrieve/update/destroy; the router builds
  the URLs. `@action(detail=True)` adds custom routes like `/events/<id>/seats/`.
- **Queryset scoping for ownership**: filter `get_queryset()` by owner, so others' objects are
  404 (no existence leak) and can't be edited or deleted.
- **Service layer**: multi-model writes (event + seats, price propagation) in `services.py`
  under `@transaction.atomic`, so views stay thin and the logic is testable without HTTP.
- **State machine**: `ALLOWED_TRANSITIONS` dict + `can_transition_to()`.

### Decisions and tradeoffs
- Seats are per-event rows generated from the venue layout. They're the lock target in
  Phase 3. Cost: 1000 rows per 1000-seat event (fine; Postgres handles millions).
- Venue is immutable on an event (seats came from its layout). Price changes reprice only
  *available* seats; `Booking.amount` keeps what was actually charged.
- Only drafts are deletable; published events get cancelled (audit trail, bookings intact).
- Events are always created as drafts; publishing requires a future start.
- Organizer ownership via queryset scoping (404). Admins see all (`IsOrganizer` admits admins).
- Seat status lives on `Seat` (fast filtering and the Phase 3 lock target), *and* the partial
  unique index on Booking is the final guarantee. Phase 3 updates both in one transaction.
- Seat map uses bigger pages (200, max 1000) than event lists (20).
- `row_number` stored as an int, `row_label` ("A".."AA") computed, so ordering is correct.
- Performance indexes (e.g. `Event(status, starts_at)`) deliberately left for Phase 7's
  EXPLAIN ANALYZE before/after.

### Shortcuts (and the real-world version)
- One booking = one seat. Real: an Order with many Tickets, paid together.
- Rectangular venue layout and a single price per event. Real: sections, price tiers, an
  accessible-seating flag, a seat map designer.
- Single currency (INR), implied. Real: a currency field and amounts in minor units (paise).
- Sequential integer IDs are public (they leak counts like "event #1"). Real: UUIDs or slugs.
- Public list counts seats with COUNT over a join. At large scale: a denormalized
  `available_seats` counter or a cache (Phase 7).
- Cancelling an event doesn't yet cancel or refund its bookings (needs Phase 5/6).

### Interview Q&A
1. **How do you guarantee a seat is never sold twice, even with a bug in your code?** A partial
   unique index: one row per seat where status is pending or confirmed. Postgres rejects the
   second INSERT with IntegrityError no matter which code path runs. Phase 3's locking keeps it
   from ever being hit in normal operation, but it's the last line of defence.
2. **Why per-event Seat rows instead of seats on the venue?** Inventory is per event: seat A1 can
   be booked for Friday's show and free on Saturday. Per-event rows give one row to lock and
   update per (event, seat), which is exactly what Phase 3's `select_for_update` needs.
3. **What's an N+1 and how did you avoid it?** Listing N events and reading `event.venue` in the
   serializer fires one venue query per event. I `select_related("venue")` and annotate seat
   counts with `Count(..., filter=Q(...))`, so the list is exactly 2 queries (COUNT + page) for
   any page size. A test with `django_assert_num_queries(2)` enforces it; removing
   `select_related` makes it fail with 10 queries.
4. **Why 404 instead of 403 for another organizer's event?** 403 confirms the ID exists. Scoping
   `get_queryset()` to the owner makes other events invisible, and it also blocks update and
   delete, because those go through the same `get_object()`.
5. **CASCADE vs PROTECT, where and why?** Seats CASCADE from events (meaningless alone). Bookings
   PROTECT seats and users: they're financial records. Because of that, deleting an event with
   bookings raises ProtectedError, which my exception handler turns into 409 instead of a 500.

---

## Phase 3: Concurrency-safe booking

### What exists
- `POST /bookings/ {"seat": id}`, `GET /bookings/`, `GET /bookings/<id>/`,
  `POST /bookings/<id>/cancel/`. Bookings are created `pending`; the seat becomes `booked`.
- `apps/bookings/services.py`: `book_seat_pessimistic`, `book_seat_optimistic`, `cancel_booking`;
  `book_seat` dispatches on `settings.BOOKING_LOCK_STRATEGY`.
- `Seat.version` (optimistic counter). Every seat write bumps it, including repricing.
- Tests: 100 parallel HTTP requests vs 10 seats (both strategies), a naive race demo, 50-vs-1
  hot seat, deterministic retry tests, and isolation-level demos (RC vs RR).
- `manage.py compare_locking`: a benchmark table. Postgres `max_connections=200` in compose.

### Concepts
- **Race condition / check-then-act**: two transactions both read "available" before either
  writes. Naive demo: 19 of 20 parallel requests passed the check for one seat.
- **Pessimistic locking**: `select_for_update()` -> `SELECT ... FOR UPDATE`. Holds a row lock
  until COMMIT/ROLLBACK; others wanting the same lock wait in a queue. Must run inside
  `transaction.atomic()` (Django raises an error otherwise).
- **`of=("self",)`**: with `select_related`, plain FOR UPDATE also locks the joined rows (the
  event!), which would serialize all bookings for an event. `FOR UPDATE OF "events_seat"` locks
  only the seat. A test asserts the exact SQL.
- **Optimistic locking**: a version column + conditional UPDATE (compare-and-swap):
  `UPDATE ... SET version=version+1 WHERE id=? AND version=?`. Rowcount 0 = conflict -> re-read.
  Every writer must bump version, or conflicts go undetected.
- **Isolation levels** (Postgres): READ COMMITTED (default; each *statement* sees data
  committed before it started), REPEATABLE READ (one snapshot per transaction; a concurrent
  update of a row you then write -> serialization failure), SERIALIZABLE (as if transactions ran
  one at a time; may abort with serialization failures, so the app must retry). READ UNCOMMITTED
  behaves like READ COMMITTED in Postgres: dirty reads never happen.
- **Anomalies still possible at READ COMMITTED**: non-repeatable reads, phantom reads, lost
  updates (read-modify-write races), write skew. Demonstrated: a lost update at RC; the same
  interleaving aborts at RR; a conditional UPDATE at RC is safe.
- **Postgres UPDATE at RC**: if the row is being updated by another transaction, the UPDATE waits,
  then re-evaluates its WHERE on the newly committed version (that's why the
  compare-and-swap works without explicit locks).
- **Deadlock**: T1 holds A and wants B, T2 holds B and wants A. Prevent it by taking locks in
  one global order (we always lock the seat before the booking). Postgres detects deadlocks and
  aborts one transaction after `deadlock_timeout` (1s).
- **Savepoint**: `atomic()` nested inside `atomic()`; an IntegrityError rolls back only the
  savepoint, so we can turn it into a clean 409.
- **transaction=True tests**: normal tests run inside one uncommitted transaction that other
  connections can't see; threaded tests need real commits (the tables are truncated afterwards).
- **Connections**: one per thread. 100 threads = 100 Postgres connections (each a server process,
  ~5-10 MB). Production uses a pooler (PgBouncer) rather than raising max_connections.

### Decisions and tradeoffs
- Pessimistic is the default: under contention it was faster in the benchmark (fewer round
  trips, no retries), simpler, and hot seats (front row, last seat) are the norm for ticketing.
- Optimistic loses under contention in Postgres because a loser's UPDATE still waits for the
  winner's row lock, then must re-read. It shines when the gap between read and write is long
  (user think time, across HTTP requests via ETag/If-Match, across services), where holding a
  DB lock is impossible.
- Both strategies end in the same partial unique index (defence in depth). The index hit is
  logged at ERROR, because reaching it means a bug.
- `BookingCreateSerializer` uses IntegerField, not PrimaryKeyRelatedField (which would do an
  unlocked SELECT before the locked one).
- Cancel locks seat -> booking (the same order as booking: seat -> new booking) to avoid deadlocks.
  Cancel is idempotent.
- Only pending bookings are cancellable until refunds exist (Phase 5).

### Shortcuts (and the real-world version)
- No idempotency key on POST /bookings/, so a double-click could book two different seats
  (each for the same user). Phase 5 adds idempotency keys.
- No per-user limit (one user could book every seat). Real: max tickets per user per event,
  plus rate limiting (Phase 6).
- `max_connections=200` instead of PgBouncer. Real: transaction-mode PgBouncer in front of Postgres.
- The benchmark runs in one Python process (GIL, fresh connections), so absolutes are inflated;
  the comparison between rows is what's meaningful.
- Pending bookings never expire yet; Phase 4 adds 10-minute holds with expiry.

### Interview Q&A
1. **Pessimistic vs optimistic: when would you use each?** Pessimistic (`SELECT FOR UPDATE`) when
   conflicts are likely and the critical section is short: hot seats. Optimistic (version check +
   retry) when conflicts are rare or the read-to-write gap is long (a user editing a form), where
   holding a lock is impossible. My benchmark: 100 requests at 1 seat, pessimistic p50 394 ms vs
   optimistic 526 ms with 99 retries; with no contention they're about equal.
2. **What isolation level does Postgres use by default, and what can still go wrong?** READ
   COMMITTED. No dirty reads, but non-repeatable reads, phantoms, lost updates and write skew
   are possible. My test shows two transactions both reading "available" and both UPDATEs
   succeeding at RC. Under REPEATABLE READ the second one gets a serialization failure.
3. **Why not just use SERIALIZABLE everywhere?** It's correct but pushes the cost onto the app:
   any transaction may abort with a serialization failure and must be retried, and aborts get
   frequent under contention. Targeted row locks or conditional updates at READ COMMITTED are
   cheaper and more predictable for a known hot spot.
4. **How do you prove your booking is safe?** A test with 100 threads, each its own DB connection,
   released by a barrier, sending real HTTP requests for 10 seats: exactly 10 x 201, 90 x 409, no
   errors, 10 bookings, all seats booked, for both strategies, stable over repeated runs. Plus a
   naive version that lets 19 of 20 requests through the check, to show the test can catch the bug.
5. **What happens if the app crashes after locking the seat?** The lock lives inside the
   transaction. If the process dies or the connection drops, Postgres rolls back and releases
   it. No seat is left half-booked: the seat UPDATE and booking INSERT commit together or not at all.

---

## Phase 4: Seat hold with expiry

### What exists
- A pending booking is a 10-minute hold: `Booking.hold_expires_at`, `Seat.Status.HELD`,
  `Booking.Status.EXPIRED`. `booked` now means paid (Phase 5).
- `apps/bookings/holds.py`: Redis key `seat_hold:<seat_id>`. Claim (SET NX, 10s), promote (after
  commit, value `booking:<id>`, EXAT the hold's end), release (compare-and-delete in Lua), and a
  10-second circuit breaker.
- Lazy expiry in `services.py`: a buyer who finds an expired hold retires it in their transaction.
- `release_expired_holds` Celery task, run by beat every 60s. Worker and beat containers in compose.
- `/health/ready/`: 503 only for Postgres; Redis down is 200 "degraded".
- Tests use Redis database 15, flushed before each test.

### Concepts
- **Source of truth vs cache**: Redis can only say "no" early. Every "yes" goes through Postgres.
  Ask of any cache: what happens when it is wrong in each direction? Missing key: slower.
  Stale key: a false 409 bounded by the TTL. Neither can double-sell.
- **Why Redis at all, then?** Rejections don't use a DB connection or queue on a row lock.
  Benchmark, hot seat: p50 655 ms without it, 27 ms with it.
- **TTL**: Redis deletes the key itself, with no job needed. `EX` is relative seconds, `EXAT` an
  absolute timestamp; EXAT makes the key end when the database hold ends.
- **SET NX**: set only if absent, atomically. The classic Redis lock primitive.
- **Compare-and-delete in Lua**: Redis runs a script atomically. GET then DEL from Python has a gap
  in which your key can expire and someone else's can appear, and you would delete theirs.
- **Lazy expiry vs active expiry**: lazy checks a timestamp when someone asks, so correctness never
  depends on a background job. Active (the sweeper) keeps displayed data accurate. Use both.
- **Celery pieces**: broker (Redis queue) holds messages, worker runs them, beat is the clock that
  enqueues scheduled tasks. Run exactly one beat.
- **Periodic sweep vs a task per hold**: a sweep is simple and self-healing, since a lost run is
  picked up by the next one. A delayed task per hold can be lost, and each one must still re-check.
- **SKIP LOCKED**: don't wait for locked rows, just skip them. Right for background sweeps and
  queue consumers, so they never queue behind customers.
- **Re-check under the lock**: what you listed before locking may be out of date.
- **Circuit breaker**: after a failure, stop calling the dependency for a while, so one outage
  doesn't add its timeout to every request.
- **Critical vs optional dependency**: readiness should fail only for what this instance can't
  work without. Failing on a shared optional dependency takes down every instance at once.

### Decisions and tradeoffs
- Postgres decides; Redis and Celery are both optional. Proved live by stopping each one.
- Claim then promote, rather than a 10-minute key up front: a crash between claim and commit
  blocks the seat for 10 seconds, not 10 minutes.
- Key release happens after commit: a crash in between gives false 409s until the TTL, never a
  wrongly freed seat.
- Repricing now covers held seats too, so a hold that expires goes back on sale at the current
  price. Each booking's `amount` is unaffected.
- `hold_expires_at` has a callable default, so adding the column backfilled existing rows.
- Benchmark correction to Phase 3: pessimistic no longer beats optimistic on a hot seat (both p50
  655 ms this run). A loser now needs a second query, to read the hold and see if it expired, and
  this run also had the worker and beat containers competing for the machine. Treat single-run
  differences of this size as noise; the Redis filter's 20x is the signal. Pessimistic stays
  the default for its simplicity.

### Shortcuts (and the real-world version)
- Seat map staleness: an expired hold shows as held until swept (up to ~60s, or until someone
  tries to buy it if Celery is down). Real: compute availability from `hold_expires_at` when
  reading, and alert if beat stops.
- The app clock decides expiry. Servers with skewed clocks disagree slightly. Real: NTP, or use
  the database's `now()`.
- One Redis instance for hold keys, broker and cache. Real: separate instances, because a broker
  must never evict data while a cache should.
- With Redis stopped in compose, the first request took 3.9s (DNS lookup, which the socket timeout
  doesn't cover), and one request per cooldown pays it again. A real Redis address usually fails fast.
- The breaker is per process and simple (no half-open state with limited trial requests).
- The sweep query has no dedicated index yet: added in Phase 7 with EXPLAIN numbers.
- No limit on holds per user, so one account can hold every seat for 10 minutes (a denial of
  inventory). Rate limiting comes in Phase 6; a per-user hold cap is the real fix.
- Worker reliability settings (acks_late, retries) come in Phase 6.

### Interview Q&A
1. **Why Redis for holds but Postgres for final state?** Redis is fast and has TTLs, but it can lose
   data on restart and has no constraints or transactions across rows. So it's only a filter: a key
   rejects requests early. The hold itself is a Postgres row with `hold_expires_at`, under a row
   lock and a partial unique index. Redis being wrong makes things slower or falsely cautious, never incorrect.
2. **What happens if Redis dies?** The first failure opens a circuit breaker and bookings go straight
   to Postgres. Readiness reports "degraded" with a 200, so instances stay in the load balancer. A test
   sells exactly 10 of 10 seats to 100 parallel requests with Redis unreachable. Redis restarting empty is
   also safe: Postgres still rejects rivals for live holds.
3. **What if the Celery worker is down?** Nothing is lost. Whether a hold is live comes from the
   timestamp, and a buyer finding an expired hold retires it in their own transaction. The sweeper only
   keeps the seat map accurate. I verified this by stopping worker and beat, then buying an expired seat.
4. **Why delete the Redis key with a Lua script?** Compare-and-delete must be atomic. With GET then DEL, my
   claim can expire between the two, another request can claim the seat, and I would delete their key. A
   test sets someone else's value and asserts my release leaves it alone.
5. **How do you stop the sweeper freeing a seat that was just re-bought?** It takes the seat lock with
   SKIP LOCKED, re-reads the booking under the lock, and only acts if it's still pending and overdue. A
   test races 20 buyers against 5 sweepers: exactly one active booking, and the old hold is expired.

---

## Phase 5: Idempotent payment flow (Razorpay)

### What exists
- `apps/payments`: `Payment` (one Razorpay order per booking, OneToOne, amounts in paise),
  `WebhookEvent` (unique Razorpay event id), a hand-written Razorpay client (`gateway.py`), and
  `FakeGateway` for working without an account.
- `POST /payments/` (create or return the order), `POST /payments/verify/` (Checkout callback),
  the webhook endpoint, and a DEBUG-only checkout page.
- `record_capture()` is the single path for "money arrived". It locks seat -> booking -> payment,
  then confirms the booking or owes a refund. `issue_refund()` runs in a Celery task after commit.
- `apps/core/idempotency.py`: `@idempotent(scope)` decorator and the `IdempotencyKey` model,
  used on `POST /bookings/` and `POST /payments/`; a daily beat task purges keys after 24 hours.
- `manage.py simulate_payment`: sends a correctly signed webhook to the running server.

### Concepts
- **Idempotent**: doing it twice has the same effect as once. GET, PUT and DELETE should be;
  POST usually isn't, so it needs help.
- **Three layers of idempotency here**: (1) the Idempotency-Key header replays an earlier
  response; (2) webhook event ids are deduplicated by a unique constraint; (3) the state machine
  makes repeating an action a no-op. Each one covers what the others miss: different event ids
  for the same payment (order.paid after payment.captured) are only caught by (3).
- **HMAC signature**: a hash keyed with a shared secret. It proves who sent the message and that
  not one byte changed. Webhooks sign the *raw body*, so read `request.body` before parsing.
- **Constant-time compare** (`hmac.compare_digest`): `==` stops at the first differing character,
  and that timing leak lets an attacker work out a valid signature byte by byte.
- **Fail closed**: no webhook secret configured means every webhook is rejected.
- **At-least-once delivery**: webhook providers retry until they get a 2xx, so duplicates are
  normal, not an error. Return 2xx for duplicates and unknown events, or retries never stop.
- **Out-of-order delivery**: a failure event can arrive after a success. A state machine that only
  moves forward makes that harmless.
- **Exactly-once processing** = at-least-once delivery + a dedupe record written in the same
  transaction as the effect. A failed run rolls back its dedupe row, so the retry works.
- **Two confirmation paths** (browser verify + server webhook): the browser is fast but can
  vanish (closed tab); the webhook is reliable but delayed. Use both, funnelled into one locked
  function.
- **`transaction.on_commit`**: run code (queue a task) only after the transaction commits. Queue it
  earlier and the worker may run before the row is visible, or for a change that then rolls back.
- **Money in integer minor units**: paise, not rupees as floats. Razorpay's API uses paise.
- **The dual-write problem, again**: Razorpay and Postgres share no transaction. Make each step
  safe to repeat, and keep a record of what's owed (REFUND_PENDING) until it's done.

### Decisions and tradeoffs
- Order creation calls Razorpay inside the booking-row lock (3s connect / 5s read timeout). The
  lock makes a second click wait and find the order. Alternative: a "creating" row committed
  first, with stuck-row recovery. More moving parts for a rare case.
- Refund calls also hold the payment lock, so two task runs can't refund twice.
- Late payment policy: booking still pending -> confirm, even if overdue (nobody claimed the
  seat). Expired and the seat is free -> give it to the payer. Expired and taken, cancelled by the
  user, event cancelled or started, or a wrong amount -> refund.
- The verify endpoint takes the amount from our own order row, never from the browser.
- Idempotency stores 4xx responses (a 409 is a real answer) but not 5xx (let the client retry).
- An unreadable but correctly signed webhook returns 500, so Razorpay keeps it until the code is fixed.
- A hand-written Razorpay client rather than the SDK: two endpoints, fully explainable, and HTTP-level
  tests with `responses`.

### Shortcuts (and the real-world version)
- Refund task has no automatic retry yet: a failure leaves the payment REFUND_PENDING. Phase 6
  adds retries with backoff, plus a sweep that finds stuck REFUND_PENDING payments.
- A second, different payment captured on an already-paid order is only logged at CRITICAL.
  Real: a refund ledger that refunds any extra payment automatically.
- Paid bookings can't be cancelled or refunded by users yet, and cancelling an event doesn't
  refund its paid bookings.
- No reconciliation job: real systems periodically compare their payments with the provider's
  records (Razorpay's payments API) to catch webhooks that never arrived at all.
- Free events (price below 1 rupee) can't be paid, and there's no flow to confirm them without payment.
- The request id doesn't carry into Celery tasks, so worker logs show "-". Phase 6.
- Idempotency keys are per user, so they only protect authenticated endpoints.

### Interview Q&A
1. **How do you make an API idempotent?** The client sends an Idempotency-Key. The server inserts it
   under a unique constraint before doing the work, then stores the response. A retry finds the key
   and gets the stored response; a concurrent duplicate gets 409 "in progress"; the same key with a
   different body gets 422. Underneath, database constraints (one active booking per seat, one
   payment per booking) make even a crash-and-retry harmless.
2. **How do you handle duplicate webhooks?** Store the provider's event id under a unique constraint
   in the same transaction as the effect. A duplicate hits the constraint and gets a 200 with
   "duplicate". Ten simultaneous deliveries in my test: 1 confirmed, 9 duplicates. And because
   payment.captured and order.paid have different ids for one payment, the state machine also
   treats a second capture as a no-op.
3. **How do you trust a webhook?** HMAC-SHA256 of the raw body with a shared secret, compared in
   constant time. Without a configured secret everything is rejected. A tampered or unsigned body
   gets 400 and nothing is stored.
4. **The user pays after the hold expired. What happens?** Locks first: seat, booking, payment. If the
   booking is still pending, nobody claimed the seat, so confirm. If it expired and the seat is free,
   give it to the payer. If someone else has it, or the user cancelled, or the event was cancelled,
   mark REFUND_PENDING and queue the refund with on_commit. Money is never silently kept.
5. **Why both a verify endpoint and a webhook?** The browser callback is immediate but unreliable
   (closed tab, flaky network). The webhook is reliable but can lag. Both go through one function that
   locks and checks state, so whichever comes second is a no-op. Tested by racing them.

---

## Phase 6: Async work and reliability

### What exists
- `apps/notifications`: `Ticket` (PDF file, `pdf_generated_at`, `emailed_at`), a reportlab PDF with
  a QR of a signed booking reference, and tasks `generate_ticket_pdf` -> `send_booking_confirmation`
  as a chain queued with `on_commit` from `record_capture`. `GET /bookings/<id>/ticket/` downloads it.
- Retry policy: exponential backoff, full jitter, max 8 retries, waits capped at 300s. Refunds tell
  temporary errors (network, 5xx, 429) from permanent ones (other 4xx -> new `refund_failed` status).
- Crash safety: `CELERY_TASK_ACKS_LATE`, `CELERY_TASK_REJECT_ON_WORKER_LOST`, prefetch 1, a broker
  visibility timeout, soft and hard time limits. Every task is idempotent.
- Sweeps: `retry_stuck_refunds` and `send_missing_confirmations` every 15 min; `flush_expired_tokens`
  daily.
- `apps/core/throttling.py`: Redis sliding-window throttle (one Lua script), fails open. Limits on
  login/signup (per IP), bookings and payments (per user).
- Ticket cap: 6 per user per event, with `pg_advisory_xact_lock(1001, user_id)` around count+insert.
- Request ids flow from web requests into task logs (`apps/core/celery_context.py`).

### Concepts
- **Why a task queue**: slow or unreliable work (PDFs, SMTP, third-party APIs) shouldn't make the
  user wait or fail their request. The web request records the decision; workers do the work.
- **acks_late**: by default Celery acknowledges a message when a worker *takes* it, so a crash
  loses it. With acks_late it's acknowledged when the task *finishes*, so a crash means redelivery.
  That's at-least-once execution, which is why tasks must be idempotent.
- **reject_on_worker_lost**: if the child process running a task is killed (out of memory), requeue
  it instead of marking it failed.
- **Prefetch multiplier**: how many messages a worker reserves ahead. 1 means a crash strands one task.
- **Visibility timeout** (Redis broker): an unacknowledged message is given to another worker after
  this long. It must exceed the longest task and the longest retry countdown, or a still-running
  task gets duplicated.
- **Idempotent task**: check "already done?" under a lock, do the work, record it, all in one
  transaction where possible. Applied to PDFs (exactly once in effect), emails (at least once),
  refunds (lock held across the API call).
- **Exponential backoff with jitter**: wait 1, 2, 4, 8... seconds, each randomised. Backoff gives a
  struggling service room to recover; jitter stops all failed tasks retrying at the same instant.
- **Retry only what can succeed later**: network errors, timeouts, 5xx, 429. A 400 fails the same
  way forever; retrying it just delays the alert.
- **Exceptions must pickle**: Celery serializes the exception when scheduling a retry. Python rebuilds
  an exception from `self.args`, so every constructor argument must be in `args`.
- **Poison message**: a task that always fails. Retry limits plus "permanent error -> stop and
  flag" keep it from cycling forever.
- **Safety-net sweep (reconciliation)**: periodically find work that should have happened and
  didn't (lost task, broker down at commit, retries exhausted). The cheap cousin of a transactional
  outbox, which writes the task into the database in the same transaction and has a relay publish it.
- **At-least-once vs exactly-once to external systems**: you can't atomically "send an email" and
  "record that it was sent". Choose the safe duplicate (two emails) over the unsafe gap (none).
  Some providers take an idempotency key to dedupe on their side.
- **Rate limiting algorithms**: fixed window (simple, 2x burst at boundaries), sliding window log
  (exact, memory O(limit)), sliding window counter (approximate, O(1)), token bucket (allows
  controlled bursts). Ours: sliding log in a Lua script with Redis's own clock.
- **Read-modify-write race in DRF's throttle**: 50 simultaneous requests, limit 10: DRF allowed 50.
- **Fail open vs fail closed**: a limiter protects capacity, so if it's down allow traffic
  (availability). A security check (webhook signature) fails closed.
- **Advisory locks**: locks on an arbitrary number, not a row. `pg_advisory_xact_lock` is released at
  transaction end. Good for "serialize per user" when no single row represents the thing.

### Decisions and tradeoffs
- Chain of two tasks (PDF, then email) so each retries separately; the email task also ensures
  the PDF exists, in case the chain was broken.
- Email task holds the ticket row lock during SMTP (bounded by EMAIL_TIMEOUT=10s) so two
  deliveries of the task can't both send.
- Sliding window log over a token bucket: exact limits are easy to explain and test; the extra
  memory is a few dozen entries per user.
- Rejected requests aren't recorded, so retrying while blocked doesn't extend the block.
- Limit login per IP, not per account: per-account lockout lets anyone lock out a victim by typing
  wrong passwords. Real systems combine both, plus CAPTCHA after failures.
- Ticket cap counts live holds and paid tickets; lapsed holds and cancellations don't.
- Advisory lock taken before the seat lock: booking lock order is user -> seat -> booking.

### Shortcuts (and the real-world version)
- Sweeps instead of a transactional outbox. A task lost between commit and publish is found
  within 15 minutes, not immediately.
- Ticket PDFs on local disk. Real: object storage (S3) so every container sees them, and
  presigned download URLs instead of streaming through Django.
- No email provider idempotency, so a crash at the wrong moment can send a duplicate email.
- Rate limits trust REMOTE_ADDR; behind Nginx (Phase 8) the client IP must come from
  X-Forwarded-For with a trusted proxy count, or every user shares the proxy's limit.
- Per-IP limits treat a whole office or mobile carrier NAT as one client.
- No dead-letter queue or alerting: permanently failed tasks are only visible in logs and in
  `refund_failed`. Real: Sentry or similar, plus a dashboard of failed tasks.
- Docker buildx 0.38 on Windows needs `BUILDX_BAKE_ENTITLEMENTS_FS=0` to build (tooling, not code).

### Interview Q&A
1. **What happens if the Celery worker crashes mid-task?** With acks_late the message is only
   acknowledged after the task finishes, so it's still in the broker. Redis gives it to another
   worker after the visibility timeout. Verified live: SIGKILL during an email task left 1 unacked
   message, and a new worker sent the email. Because tasks can run twice, each one checks
   "already done?" under a row lock.
2. **How do you retry safely?** Only errors that can go away (network, 5xx, 429), with exponential
   backoff and jitter, and a cap. Permanent errors stop immediately and are flagged
   (`refund_failed`). After the retries run out, a periodic sweep re-queues anything still pending,
   so a long outage delays work but doesn't lose it.
3. **Can you guarantee an email is sent exactly once?** No, and I say so in the code. Sending is
   external, so there's always a moment between "SMTP accepted it" and "we recorded it". I choose
   at-least-once: a test simulates the crash and shows the email sent twice, never zero times.
   Exactly-once needs the provider to dedupe, for example on an idempotency key.
4. **How does your rate limiting work, and why not DRF's?** A sorted set per user and scope in
   Redis. One Lua script drops old entries, counts, and adds the new one, atomically, using Redis's
   clock. DRF reads, decides in Python and writes back, so concurrent requests all pass: 50
   simultaneous requests at a limit of 10, DRF let all 50 through and mine let 10. Mine fails open
   if Redis is down, because the hard guarantees live in Postgres.
5. **How do you stop one user from holding a whole event?** Max 6 live holds plus paid tickets per
   event. Count-then-insert is a race, since parallel requests all count 5. A transaction-scoped
   advisory lock on the user serializes only that user's bookings. Test: 20 parallel requests from one
   user with a limit of 3 gave exactly 3 bookings and 17 refusals, for both locking strategies.

---

## Phase 7: Performance

### What exists
- `seed_perf_data` (1M seats, 200k bookings in a `booking_perf` database, via `generate_series`) and
  `perf_report` (EXPLAIN ANALYZE median timings, `--plans`, `--endpoints`). Results in
  `docs/performance.md`.
- Seat counts as correlated subqueries (`EventQuerySet.with_seat_counts`).
- Partial indexes `event_public_listing_idx (starts_at, id) WHERE published` and
  `booking_pending_expiry_idx (hold_expires_at) WHERE pending`, built with `AddIndexConcurrently`.
- `apps/core/pagination.py`: `KeysetPagination` on the event list and bookings.
- `apps/events/cache.py` + `signals.py`: versioned Redis cache for event list and detail.
- New fields: bookings `payment_status`, `ticket_ready` (select_related on reverse one-to-ones);
  venues `upcoming_events` (sliced Prefetch). `test_query_counts.py` guards every list endpoint.

### Concepts
- **EXPLAIN vs EXPLAIN ANALYZE**: EXPLAIN shows the plan and estimates; ANALYZE runs the query and
  shows real times and row counts. Compare estimated rows with actual rows to catch bad statistics.
  BUFFERS shows pages read: fewer pages is the real win.
- **Plan nodes**: Seq Scan (read the whole table), Index Scan (walk the index, fetch rows), Bitmap
  Heap Scan (collect matches from an index, then read their pages in order), Index Only Scan (the
  index alone answers), Nested Loop / Hash Join, Sort, Limit, SubPlan (a subquery; `loops=N` is how
  often it ran).
- **Measure on realistic data**: on 12 seats everything is fast. Seed with generate_series, then
  VACUUM ANALYZE so the planner has statistics.
- **Query shape beats indexes**: GROUP BY before LIMIT aggregated 580,000 rows for 20 results.
  Subqueries in the SELECT list run only for returned rows (`loops=20`). 1,268 ms to 16 ms, no index.
- **N+1**: N rows, one lazy query each. `select_related` = SQL JOIN (FK, one-to-one, including reverse
  one-to-one). `prefetch_related` = one extra query for all rows (reverse FK, many-to-many), joined in
  Python. `Prefetch(queryset=..., to_attr=...)` filters and orders it; slicing it uses a window function
  for "N per parent".
- **DRF silently skips a read-only field whose attribute is missing**: remove a `to_attr` prefetch and
  the field vanishes from the response without an error. Tests must assert fields are present.
- **Composite index column order**: equality columns first, then the sort/range column. `(starts_at, id)`
  matches `ORDER BY starts_at, id` and the keyset comparison.
- **Partial index**: `WHERE status = 'pending'` keeps the index to the rows the query wants.
- **Index cost**: every index slows writes and takes disk. Indexing a frequently updated column also
  stops HOT updates (Postgres can update a row without touching indexes only if no indexed column changed).
- **CREATE INDEX CONCURRENTLY**: builds without blocking writes; can't run in a transaction
  (`atomic = False`); a failure leaves an INVALID index to drop and retry.
- **OFFSET vs keyset**: OFFSET builds and discards every skipped row (including subqueries), and pages
  shift when rows are inserted. Keyset: `WHERE (starts_at, id) > (cursor)`; constant cost per page,
  stable, no COUNT, but no "jump to page N".
- **Cache invalidation by versioning**: put a version in every key and change the version. No need to
  find and delete keys; old entries expire on their own.
- **Invalidate on commit**: otherwise a concurrent request can re-cache the old data before the new data
  is visible, for a whole TTL.
- **Cache staleness is a product decision**: an edited event must show at once; a seat count 30s stale
  is fine, because booking is decided in Postgres.

### Decisions and tradeoffs
- Subqueries over a denormalized `available_seats` counter: no extra writes on the hottest row.
  Revisit if events grow to thousands of seats each.
- Own keyset paginator over DRF's CursorPagination: DRF positions on the first ordering field plus an
  offset among ties; many events start at the same hour.
- Rejected indexes: `bookings(user, created_at)` (0.9 ms without it) and `seats(event, status)`
  (no measurable gain, costs writes and HOT updates).
- Cache only the public, user-independent endpoints. Seat map never cached (people choose seats from it).
- Signals for invalidation, so the admin and shell invalidate too. They don't fire for `.update()` and
  `bulk_create`; our only bulk writes touch seats, which may be stale by design.

### Shortcuts (and the real-world version)
- No cache stampede protection: when a popular entry expires, many requests rebuild it at once. Real:
  a short lock so one request rebuilds while others serve the old copy, or early randomised refresh.
- No HTTP caching (ETag, Cache-Control) or CDN. Real: the public list could sit behind a CDN with a short max-age.
- Keyset pagination is forward-only (no `previous`).
- The perf data is uniform (every venue 10x20, round-hour start times). Real data is skewed; check plans
  on a copy of production.
- `seed_perf_data` and `perf_report` need a database whose name contains "perf"; the report itself only reads.

### Interview Q&A
1. **How did you find and fix N+1 queries?** A test helper calls every list endpoint with 1 row and with 5
   and fails if the query count differs, printing the queries. Removing `select_related("payment", "ticket")`
   took "my bookings" from 2 queries to 12 for 5 rows; removing the venue prefetch, 3 to 7. Fixes:
   select_related for forward and reverse one-to-ones, a sliced `Prefetch` with `to_attr` for the
   venue's next three events.
2. **Show me an index you added and prove it helped.** Partial index on `bookings(hold_expires_at) WHERE
   status = 'pending'` for the sweeper. EXPLAIN ANALYZE on 200k bookings: a parallel seq scan reading 2,310
   pages, 37 ms, became an index scan reading 59 pages, 0.49 ms. I also rejected two indexes because the
   numbers didn't justify their write cost.
3. **What was the biggest win?** Not an index. The event list used COUNT with GROUP BY, so Postgres joined
   and counted 580,000 seat rows to return 20 events: 1.27 s. Moving the counts into correlated subqueries
   made them run only for the 20 returned rows: 16 ms.
4. **Why cursor pagination?** OFFSET builds and throws away every skipped row: page 100 took 1.6 s because
   1,980 rows had their seat counts computed for nothing. A keyset cursor (starts_at, id) seeks straight
   there: 13 ms on any page. It also doesn't repeat or skip rows when events are added, and needs no COUNT.
5. **How do you invalidate the event cache?** Every key includes a version number stored in Redis. Saving
   an event or venue changes the version after commit, so every cached list and detail becomes
   unreachable at once, without finding keys. Seat counts aren't invalidated: they may be 30 s stale,
   because invalidating on every booking would empty the cache at peak, and bookings are decided in
   Postgres anyway.

---

## Phase 8: Production readiness

### What exists
- `docker-compose.prod.yml`: Nginx -> gunicorn -> Django, worker, beat, Postgres, Redis, and a
  one-off `migrate` service everything else waits for. `.env.prod.example` documents its settings.
- One Dockerfile, two targets: `app` (static files collected at build) and `nginx` (copies them).
- `config/gunicorn.conf.py` (gthread, 3x4, timeouts, max_requests) and `docker/nginx/nginx.conf`
  (forwarded headers, request id, static caching, gzip, upstream keepalive, DNS re-resolution).
- drf-spectacular: `/api/docs/`, `/api/redoc/`, `/api/schema/`; validated with `--fail-on-warn`.
- GitHub Actions: lint, tests with coverage on Postgres 17 + Redis 7, migrations and schema checks,
  `check --deploy`, image builds. `concurrency` marker; 97% coverage, threshold 95%.
- Locust scenario, `seed_loadtest`, `check_integrity`; results in `docs/load-test.md`.
- Security fix: DRF `NUM_PROXIES` set explicitly (0 dev, 1 behind Nginx).

### Concepts
- **Reverse proxy**: one public entry point that handles slow clients, static files, TLS and headers,
  so the application server only runs Python.
- **X-Forwarded-For trust**: the header is client-controlled unless your proxy overwrites it. DRF's
  `NUM_PROXIES=None` trusts it blindly, so a fake header per request dodges per-IP limits. Set the
  number of trusted proxies, and make the edge proxy overwrite, not append.
- **gunicorn models**: sync (one request per process), gthread (threads per process: good for I/O-bound
  Django), async workers (gevent; needs care with C drivers). Concurrency = workers x threads.
- **Each thread holds a DB connection**: capacity planning means counting connections, hence PgBouncer.
- **max_requests**: recycle workers to contain memory leaks. Size it against real throughput.
- **Keep-alive timeouts must nest**: the proxy's idle timeout must be shorter than the upstream's, or
  the proxy sends requests on connections being closed. Proxies retry idempotent requests only, so the
  failures show up as POSTs getting 502.
- **Container DNS**: a recreated container gets a new IP; Nginx resolves upstream names once unless told
  to re-resolve (`resolver` + `resolve`).
- **Migrations as a separate step**: `depends_on: condition: service_completed_successfully`.
- **Multi-stage builds**: build once, ship several images; static files baked into the version they belong to.
- **ALLOWED_HOSTS**: Django rejects unknown Host headers (400), which blocks host-header attacks; internal
  callers need their host name listed.
- **OpenAPI from code**: the schema is generated from views and serializers; failing CI on warnings keeps
  docs and code in step. Querysets that use `request.user` must handle schema generation (no user).
- **CI design**: same database engines as production, the slow tests included, a coverage floor, and a
  rehearsal in a clean container before trusting it.
- **Load testing**: model real behaviour (think time) for latency; remove think time to find the ceiling;
  make sure the load generator isn't the bottleneck; check correctness afterwards, not just status codes.
- **Throughput vs latency at saturation**: once saturated, more users only means longer queues: latency
  grows, throughput stays flat.

### Decisions and tradeoffs
- gthread 3x4: the app waits on Postgres and Redis most of the time; CPU-heavy work is in Celery.
- Static files via Nginx, built into its image; media on a shared volume (S3 in real production).
- Pre-issued tokens for the load test instead of weakening the login limit.
- Coverage excludes developer tooling and other environments' settings, listed explicitly.
- ruff pinned to one version, since new releases change rules and formatting and would break CI unannounced.
- Local production stack over HTTP (`DJANGO_HTTPS=false`); defaults are HTTPS-only.

### Shortcuts (and the real-world version)
- No TLS locally. Real: certificates at Nginx or a cloud load balancer, `DJANGO_HTTPS=true`.
- Single host. Real: an orchestrator (ECS, Kubernetes) running several web containers, managed Postgres
  with backups, managed Redis.
- No image registry or deploy job in CI (build only). Real: push tagged images, deploy with a rollout.
- No metrics or tracing (Prometheus, OpenTelemetry) and no error tracker (Sentry).
- Load test on one laptop, generator and system sharing CPUs; numbers are relative, not capacity figures.

### Interview Q&A
1. **How do you deploy this?** Built images (app and nginx from one multi-stage Dockerfile). A one-off
   migrate job runs first; web, worker and beat start only after it succeeds. Nginx in front of
   gunicorn (gthread, 3 workers x 4 threads), static files from Nginx, production settings and JSON logs
   from environment variables, health checks gating startup.
2. **What did the load test tell you?** 300 realistic users: 54,019 requests, 0 failures, p95 85 ms, and the
   integrity check found 0 violations. Without think time one web container saturates around 670 requests/s
   at 340% CPU while Postgres is at 16%, so the web tier is the bottleneck; 8 workers reached 1,172 requests/s.
3. **Tell me about a production bug you found.** Under load, 11 POSTs got 502. Nginx had 273 connection
   resets: gunicorn recycled workers every few seconds (max_requests too low for the throughput), and Nginx
   kept idle upstream connections longer than gunicorn did, so it sometimes sent a request on a connection
   being closed. Nginx retries GETs but not POSTs. Fixed by making Nginx's upstream keepalive shorter than
   gunicorn's and raising max_requests: 0 failures on the rerun.
4. **How did you make sure rate limits work behind a proxy?** I wrote a test first: a fake X-Forwarded-For on
   each login attempt, and it got 5 of 5 attempts through, because DRF's default trusts the header. Setting
   NUM_PROXIES (0 without a proxy, 1 behind Nginx) and having Nginx overwrite the header fixed it.
5. **How would you scale to 10x?** Follow the bottleneck: more web processes and containers (stateless), PgBouncer
   because each thread holds a connection, a CDN for the public event list, separate Redis instances for broker
   and cache, separate Celery queues, a waiting room for extreme flash sales, and only then partitioning
   Postgres, measuring at each step.
