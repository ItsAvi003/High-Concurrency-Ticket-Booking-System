# Performance: measurements

All numbers come from `python manage.py perf_report` (EXPLAIN ANALYZE, median of 9 runs) on a
separate `booking_perf` database filled by `python manage.py seed_perf_data`:

- 20,000 users, 200 venues, 5,000 events (2,900 published and upcoming), 1,000,000 seats,
  200,000 bookings (60% paid, 20% pending, 20% cancelled or expired)
- Postgres 17 in Docker Desktop on a laptop. Absolute times depend on the machine; compare rows.

To reproduce:

```bash
docker compose exec db createdb -U booking booking_perf
docker compose run --rm -e DATABASE_URL=postgres://booking:booking@db:5432/booking_perf web \
    sh -c "python manage.py migrate && python manage.py seed_perf_data && python manage.py perf_report --plans --endpoints"
```

## Results

| Query | Before | After | What changed |
|-------|-------:|------:|--------------|
| Event list, page 1 | 1,268 ms | **13.6 ms** | seat counts as subqueries instead of `COUNT ... GROUP BY` (93x), then the listing index |
| Event list, page 100 | 1,589 ms (OFFSET) | **13.4 ms** (keyset) | keyset pagination instead of `OFFSET 1980` |
| Hold sweep (500 overdue) | 37.0 ms | **0.49 ms** | partial index `booking_pending_expiry_idx` (75x) |
| `GET /events/` end to end | 33.5 ms (database) | **4.8 ms** (Redis) | response cache, `X-Cache: HIT` |
| Busiest user's bookings | 0.9 ms | 0.9 ms | nothing: the existing `user_id` index is enough |
| Seat map | 0.5 ms | 0.5 ms | nothing needed |

The "before" event-list numbers are the Phase 2 code, still measured by perf_report as
"old: GROUP BY counts". Index numbers come from running the report with the two index
migrations unapplied, then applied.

## 1. The event list: aggregate after the LIMIT, not before

Phase 2 counted seats with `annotate(Count("seats"))`: a JOIN to seats, then GROUP BY event.
To return 20 events, Postgres joined and counted the seats of all 2,900 upcoming ones first:

```
Limit  (actual time=1390.695..1390.706 rows=20)
  ->  Sort  Sort Key: events_event.starts_at, events_event.id
        ->  GroupAggregate  (actual rows=2900)
              ->  Incremental Sort  (actual rows=580000)
                    ->  Nested Loop Left Join  (actual rows=580000)
                          ...
                          ->  Index Scan using events_seat_event_id_6178db41 on events_seat  (rows=200 loops=2900)
```

580,000 joined rows to produce 20. Counting in correlated subqueries moves the work after the
LIMIT: each subquery runs once per returned row (`loops=20`):

```
Limit  (actual time=0.857..12.636 rows=20)
  ->  Index Scan using event_public_listing_idx on events_event  (rows=20)
  SubPlan 1  ->  GroupAggregate  (loops=20)  ->  Bitmap Heap Scan on events_seat (rows=200 loops=20)
  SubPlan 2  ->  GroupAggregate  (loops=20)  ->  Bitmap Heap Scan on events_seat (rows=160 loops=20)
Execution Time: 12.887 ms
```

Same SQL count (still one query), 93x less work. No index could have fixed the GROUP BY plan:
the problem was the shape of the query.

## 2. OFFSET does the work for every skipped row

Page 100 with `OFFSET 1980` built 2,000 rows, including both count subqueries for each, and threw
1,980 away:

```
Limit  (actual time=1387.643..1394.681 rows=20)
  SubPlan 1  ->  Bitmap Index Scan on events_seat_event_id_6178db41  (loops=2000)
  SubPlan 2  ->  Bitmap Index Scan on events_seat_event_id_6178db41  (loops=2000)
Execution Time: 1397.705 ms
```

Keyset pagination asks for "after (starts_at, id) of the last row seen", so Postgres starts in the
middle of `event_public_listing_idx` and builds only the 20 rows it returns: 13.4 ms for page 100,
the same as page 1.

## 3. The hold sweep: a partial index

Every minute, `WHERE status = 'pending' AND hold_expires_at <= now() ORDER BY hold_expires_at LIMIT 500`.
Without an index, a parallel sequential scan read all 200,000 bookings and threw most away:

```
Limit  (actual time=30.773..37.023 rows=500)   Buffers: shared hit=2310
  ->  Gather Merge  ->  Sort  Sort Key: hold_expires_at
        ->  Parallel Seq Scan on bookings_booking  (rows=20000 loops=2)
              Rows Removed by Filter: 80000
```

With `CREATE INDEX ... (hold_expires_at) WHERE status = 'pending'`:

```
Limit  (actual time=0.080..0.361 rows=500)   Buffers: shared hit=59
  ->  Index Scan using booking_pending_expiry_idx on bookings_booking
        Index Cond: (hold_expires_at <= '...')
Execution Time: 0.471 ms
```

59 pages read instead of 2,310, already in sweep order, no sort. Partial: only pending bookings are
in the index, so it stays small however many paid and cancelled bookings pile up.

## Indexes considered and rejected

| Index | Measured | Decision |
|-------|----------|----------|
| `bookings(user_id, created_at, id)` for "my bookings" | 0.9 ms without it | Rejected: the foreign-key index on `user_id` already finds a user's dozen bookings |
| `seats(event_id, status)` for the available-seat counts | 13.5 ms to 11.1 ms, within noise | Rejected: `status` changes on every booking, so the index adds a write to the busiest table and stops Postgres using HOT (heap-only tuple) updates for those rows |

## Notes

- `event_public_listing_idx` helps less than the sweep index (16.3 ms to 13.6 ms) because 5,000
  events is small: a sequential scan of them is cheap. It matters more as the events table grows,
  and it's what makes the keyset query start mid-index.
- Both indexes are built with `CREATE INDEX CONCURRENTLY` (migration `AddIndexConcurrently`,
  `atomic = False`), so creating them on a live database doesn't block writes.
- `VACUUM ANALYZE` after seeding is essential: without statistics the planner guesses, and plans on
  fresh data are misleading.
