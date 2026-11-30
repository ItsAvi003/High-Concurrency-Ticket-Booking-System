# Load test: results

Locust ([loadtests/locustfile.py](../loadtests/locustfile.py)) against the production stack
(`docker-compose.prod.yml`: Nginx, gunicorn 3 workers x 4 threads, Celery, Postgres 17, Redis 7),
everything on one laptop (12 CPUs, Docker Desktop). Locust ran in its own container on the same
Docker network and called Nginx, so every request went through the full production path.

Absolute numbers belong to this laptop, where Locust and the whole stack share the CPUs. What
transfers is the shape: where time goes, what saturates first, and that nothing breaks.

## Scenario 1: browsing crowd + flash sale (3 minutes, 300 users)

- 225 **browsers** (1-3 s between actions): event list, next page via the cursor, event detail, venues.
- 75 **buyers** (6-10 s between actions, under the 10/minute booking limit): flash-sale seat map
  (2,000 seats), book a random free seat, start the payment, then the signed `payment.captured`
  webhook, as Razorpay would send it.
- Buyers use pre-issued tokens (`manage.py seed_loadtest`): logging 300 users in from one IP would
  hit the per-IP login limit, which is the limiter working, not what this test measures.

| Endpoint | Requests | Failures | p50 | p95 | p99 |
|----------|---------:|---------:|----:|----:|----:|
| GET /events/ | 15,330 | 0 | 14 ms | 70 ms | 130 ms |
| GET /events/?cursor= | 15,330 | 0 | 13 ms | 68 ms | 120 ms |
| GET /events/\<id\>/ | 15,329 | 0 | 12 ms | 63 ms | 110 ms |
| GET /venues/ | 3,848 | 0 | 27 ms | 98 ms | 150 ms |
| GET /events/\<id\>/seats/ | 1,641 | 0 | 37 ms | 140 ms | 210 ms |
| POST /bookings/ (201) | 450 | 0 | 120 ms | 240 ms | 330 ms |
| POST /bookings/ (409: taken or at limit) | 1,191 | 0 | 41 ms | 130 ms | 240 ms |
| POST /payments/ | 450 | 0 | 63 ms | 160 ms | 270 ms |
| POST webhook (payment.captured) | 450 | 0 | 93 ms | 220 ms | 280 ms |
| **Total** | **54,019** | **0** | **15 ms** | **85 ms** | **150 ms** |

301 requests/s on average. That's the load the simulated users offered, not the stack's limit
(see scenario 2). A 409 on booking is a correct answer, counted separately.

**Correctness afterwards** (`python manage.py check_integrity`), across this run and the previous one:

```
OK   seats with more than one active booking: 0
OK   booked seats without a confirmed booking: 0
OK   confirmed bookings whose seat isn't booked: 0
OK   pending bookings whose seat isn't held: 0
OK   confirmed bookings without a captured payment: 0
OK   captured payments whose booking isn't confirmed: 0
OK   users over the per-event ticket limit: 0
bookings: 892 confirmed, 8 pending
```

The 8 pending bookings came from the first run's failed payment calls (below): holds that expire
on their own, as designed.

## Scenario 2: where is the ceiling? (90 s, browsers only, no think time)

| Setup | Users | Throughput | p50 | p95 | Web CPU | Postgres CPU |
|-------|------:|-----------:|----:|----:|--------:|-------------:|
| 3 gunicorn workers | 100 | 659 req/s | 94 ms | 150 ms | | |
| 3 gunicorn workers | 300 | 670 req/s | 360 ms | 560 ms | 340% | 16% |
| 8 gunicorn workers | 300 | 1,172 req/s | 180 ms | 390 ms | 620% | 19% |

- With 3 workers, tripling the users tripled latency and added no throughput: saturated. Locust
  ran on 4 processes for the 300-user rows and reported no CPU warnings, so the limit was the
  stack, not the load generator.
- The bottleneck is **Python CPU in the web container** (3 processes, about 1 core each). Postgres
  sat under 20%: the cache and the query work of Phase 7 kept the database out of the way.
- 8 workers gave 1.75x the throughput. Not the full 2.7x, because Locust (about 2.7 cores) and the rest of
  the stack share this one machine.

## A production bug the load test found

The first run had **11 failed requests out of 52,921**: 502 Bad Gateway, all POSTs. Nginx logged
273 "connection reset by peer" errors in 3 minutes, and gunicorn had restarted workers 50 times.

Two settings combined:

1. `max_requests = 1000` recycles a gunicorn worker after 1,000 requests, against slow memory
   leaks. At about 100 requests/s per worker that's a restart every ~10 s.
2. Nginx keeps idle upstream connections for 60 s by default; gunicorn closes them after 5 s. Nginx
   sometimes sent a request on a connection gunicorn was closing at that instant.

Nginx retries a failed GET on its own, but not a POST (it might not be safe to repeat), so only
bookings, payments and webhooks surfaced as 502s. Fixed by setting Nginx's upstream
`keepalive_timeout 4s` (below gunicorn's 5 s, so Nginx always closes first) and `max_requests =
50000`. The second run: 54,019 requests, 0 failures, 0 resets, 0 worker restarts.

## Reproduce

```bash
cp .env.prod.example .env.prod        # fill in DJANGO_SECRET_KEY and passwords
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml exec web python manage.py seed_loadtest
docker compose -f docker-compose.prod.yml cp web:/app/loadtests/data/loadtest.json loadtests/data/
docker run --rm --network booking-prod_default -v "$PWD/loadtests:/mnt/locust" \
    -e WEBHOOK_SECRET=<RAZORPAY_WEBHOOK_SECRET from .env.prod> \
    locustio/locust:2.32.4 -f /mnt/locust/locustfile.py --host http://nginx \
    --headless -u 300 -r 30 -t 3m --only-summary
docker compose -f docker-compose.prod.yml exec web python manage.py check_integrity

# Ceiling: browsers only, no think time, Locust on 4 processes
docker run ... -e STRESS=1 locustio/locust:2.32.4 -f /mnt/locust/locustfile.py Browser \
    --host http://nginx --headless -u 300 -r 50 -t 90s --processes 4 --only-summary
```
