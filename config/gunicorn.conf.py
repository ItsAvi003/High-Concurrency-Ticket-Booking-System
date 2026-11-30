"""
Gunicorn settings for the production container (docker/django/Dockerfile runs
`gunicorn -c config/gunicorn.conf.py config.wsgi:application`).

Sizing, and why: gunicorn starts `workers` processes, each running `threads` threads, so
it serves workers * threads requests at once. Each thread holds its own Postgres connection
(CONN_MAX_AGE keeps them open), so one container uses up to workers * threads connections:
3 * 4 = 12 by default. Ten containers would be 120, which is why a connection pooler
(PgBouncer) comes before scaling out (see the README's scaling section).

Threads suit this app because requests mostly wait on Postgres and Redis, and waiting
threads release Python's GIL. CPU-heavy work (PDFs) already runs in Celery, not here.
"""

import multiprocessing
import os

bind = "0.0.0.0:8000"

# The classic "2 x cores + 1" rule, capped: more processes than cores mostly adds memory.
workers = int(os.environ.get("GUNICORN_WORKERS", min(2 * multiprocessing.cpu_count() + 1, 4)))
worker_class = "gthread"
threads = int(os.environ.get("GUNICORN_THREADS", 4))

# A request taking longer than this is killed and its worker restarted. Our slowest normal
# path (creating a Razorpay order) has a 5s read timeout, so 30s means something is stuck.
timeout = 30
# On deploy or SIGTERM, workers get this long to finish in-flight requests.
graceful_timeout = 30
# Nginx keeps connections to gunicorn open between requests. Nginx's own upstream
# keepalive_timeout must be SHORTER (4s), so Nginx always closes an idle connection first.
keepalive = 5

# Recycle each worker after this many requests (jitter spreads restarts out), so a slow
# memory leak in any library can't grow forever. Sized against real throughput: at 1,000,
# the load test (~100 requests/s per worker) restarted a worker every ~4 seconds, 50 times
# in 3 minutes. 50,000 is about every 8 minutes at that load, hours at normal traffic.
max_requests = 50000
max_requests_jitter = 5000

# Our RequestIdMiddleware writes one structured line per request; gunicorn's own access log
# would duplicate it. Errors still go to stderr.
accesslog = None
errorlog = "-"
loglevel = os.environ.get("GUNICORN_LOG_LEVEL", "info")

# Nginx is the only client. Trust its X-Forwarded-* headers from inside the Docker network.
forwarded_allow_ips = "*"

# Workers start from a copy of the master, so code loaded once in the master is shared
# memory across workers. Safe here because nothing opens connections at import time.
preload_app = True
