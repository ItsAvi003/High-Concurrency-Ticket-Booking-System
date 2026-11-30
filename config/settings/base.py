"""
Settings shared by every environment.

Anything that differs between environments (secrets, hosts, URLs) is read from
environment variables, never hard-coded. dev.py / prod.py / test.py import this
module and override only what they need.
"""

from datetime import timedelta
from pathlib import Path

import environ

from config.logging import build_logging_config

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
# Lets `python manage.py ...` work outside Docker. Real environment variables take
# precedence over values in the file, so Docker/CI settings are never overridden.
if (BASE_DIR / ".env").exists():
    environ.Env.read_env(BASE_DIR / ".env")

SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = False
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=[])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    # Local apps
    "apps.core",
    "apps.accounts",
    "apps.events",
    "apps.bookings",
    "apps.payments",
    "apps.notifications",
]

MIDDLEWARE = [
    # First, so every later middleware, view and log line can see the request id.
    "apps.core.middleware.RequestIdMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# --- Database -----------------------------------------------------------------
DATABASES = {"default": env.db("DATABASE_URL")}
# Reuse connections for 60s instead of opening one per request.
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=60)
# Detect connections that died while idle (e.g. Postgres restarted) before using them.
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True
# Fail fast instead of hanging if Postgres is unreachable.
DATABASES["default"].setdefault("OPTIONS", {})["connect_timeout"] = 5

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Redis / cache ------------------------------------------------------------
REDIS_URL = env("REDIS_URL")
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
        "TIMEOUT": 300,
    }
}

# --- Auth ---------------------------------------------------------------------
# Must be set before the first migration; see apps/accounts/models.py.
AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# --- Django REST Framework ------------------------------------------------------
REST_FRAMEWORK = {
    # Stateless bearer tokens only. No SessionAuthentication, so the API never relies on
    # cookies and therefore needs no CSRF protection.
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    # Secure by default: a view that forgets to declare permissions is locked, not open.
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    # Never return unbounded lists. Phase 7 switches large lists to cursor pagination.
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
    "TEST_REQUEST_DEFAULT_FORMAT": "json",
    "EXCEPTION_HANDLER": "apps.core.exceptions.api_exception_handler",
    # How many proxies in front of Django we trust to set X-Forwarded-For. Rate limits key on
    # the client IP, so this is security-relevant: DRF's default (None) believes whatever
    # X-Forwarded-For a client sends, and a fake header per request dodges every per-IP limit.
    # 0 = use the TCP peer address (dev, no proxy). 1 = behind our Nginx, which overwrites
    # the header with the real client address.
    "NUM_PROXIES": env.int("DJANGO_NUM_PROXIES", default=0),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

# --- API docs (drf-spectacular) --------------------------------------------------------
SPECTACULAR_SETTINGS = {
    "TITLE": "Ticket Booking API",
    "DESCRIPTION": (
        "Concurrency-safe seat booking: holds, payments, tickets. Authenticate with "
        "`POST /api/v1/auth/token/`, then send `Authorization: Bearer <access>`."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,  # separate request/response shapes for read-only fields
}

# --- Booking ----------------------------------------------------------------------
# How POST /bookings/ protects a seat from concurrent buyers: "pessimistic" (row lock,
# SELECT ... FOR UPDATE) or "optimistic" (version check, retry). See apps/bookings/services.py.
BOOKING_LOCK_STRATEGY = env.str("BOOKING_LOCK_STRATEGY", default="pessimistic")
BOOKING_OPTIMISTIC_MAX_ATTEMPTS = 3
# How long a pending booking keeps its seat while the user pays.
BOOKING_HOLD_SECONDS = env.int("BOOKING_HOLD_SECONDS", default=600)
# Redis claim lifetime before the database commit. Short, so a crash between the claim
# and the commit blocks the seat for seconds, not for a whole hold.
BOOKING_CLAIM_SECONDS = 10
# After a Redis failure, skip Redis for this long instead of paying its timeout per request.
BOOKING_REDIS_COOLDOWN_SECONDS = 10
# Live holds plus paid tickets, per user per event.
BOOKING_MAX_TICKETS_PER_EVENT = env.int("BOOKING_MAX_TICKETS_PER_EVENT", default=6)

# Public event list/detail cache (apps/events/cache.py). Edits invalidate at once; seat
# counts may be this many seconds stale. 0 turns the cache off.
EVENT_LISTING_CACHE_SECONDS = env.int("EVENT_LISTING_CACHE_SECONDS", default=30)

# --- Rate limits (apps/core/throttling.py) ------------------------------------------
# Per user when logged in, per IP otherwise. Sliding window, enforced in Redis.
RATE_LIMITS = {
    "auth": env.str("RATE_LIMIT_AUTH", default="10/minute"),  # login + signup, per IP
    "bookings": env.str("RATE_LIMIT_BOOKINGS", default="10/minute"),  # POST /bookings/
    "payments": env.str("RATE_LIMIT_PAYMENTS", default="20/minute"),  # create + verify
}

# --- Celery -----------------------------------------------------------------------
# Separate Redis database from the hold keys, so flushing one never touches the other.
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://redis:6379/1")
CELERY_TASK_IGNORE_RESULT = True  # nothing reads task results, so don't store them
CELERY_TIMEZONE = "UTC"
# Keep our logging config instead of letting the worker replace the root logger.
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True

# Surviving a worker crash in the middle of a task:
# - acks_late: the message is acknowledged after the task finishes, not when it starts, so
#   a worker that dies mid-task hasn't acknowledged it and it is delivered again.
# - reject_on_worker_lost: if the process running a task is killed, put the task back
#   instead of marking it failed.
# - prefetch 1: a worker reserves one task at a time, so a crash strands at most one.
# The price: a task can run twice, so every task here must be safe to repeat.
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# With Redis as broker, a task taken by a worker that then vanished is handed out again
# after this many seconds. It must be longer than the longest task and the longest retry
# delay (5 minutes), or slow tasks get delivered twice while still running.
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "visibility_timeout": env.int("CELERY_VISIBILITY_TIMEOUT", default=3600),
}
# A hung task (a stuck SMTP connection, say) is interrupted rather than blocking a worker.
CELERY_TASK_SOFT_TIME_LIMIT = 60  # raises SoftTimeLimitExceeded inside the task
CELERY_TASK_TIME_LIMIT = 90  # then the worker process is killed
CELERY_BEAT_SCHEDULE = {
    "release-expired-holds": {
        "task": "apps.bookings.tasks.release_expired_holds",
        "schedule": 60.0,
        # If workers were down, drop old sweeps rather than running a pile of them.
        "options": {"expires": 60},
    },
    "purge-idempotency-keys": {
        "task": "apps.core.tasks.purge_idempotency_keys",
        "schedule": 24 * 60 * 60.0,
    },
    "flush-expired-tokens": {
        "task": "apps.accounts.tasks.flush_expired_tokens",
        "schedule": 24 * 60 * 60.0,
    },
    "retry-stuck-refunds": {
        "task": "apps.payments.tasks.retry_stuck_refunds",
        "schedule": 15 * 60.0,
        "options": {"expires": 15 * 60},
    },
    "send-missing-confirmations": {
        "task": "apps.notifications.tasks.send_missing_confirmations",
        "schedule": 15 * 60.0,
        "options": {"expires": 15 * 60},
    },
}

# --- Idempotency keys -------------------------------------------------------------
IDEMPOTENCY_KEY_TTL_HOURS = 24
# An unfinished request older than this is assumed crashed, and a retry may take over.
IDEMPOTENCY_STALE_SECONDS = 60

# --- Payments (Razorpay) -------------------------------------------------------------
# "fake": no account needed; complete payments with `manage.py simulate_payment`.
# "razorpay": real API calls, test or live depending on the keys.
PAYMENTS_GATEWAY = env.str("PAYMENTS_GATEWAY", default="fake")
RAZORPAY_KEY_ID = env.str("RAZORPAY_KEY_ID", default="")  # public: sent to the browser
RAZORPAY_KEY_SECRET = env.str("RAZORPAY_KEY_SECRET", default="")  # signs Checkout callbacks
# Set in Dashboard > Webhooks. Empty means every webhook is rejected (fail closed).
RAZORPAY_WEBHOOK_SECRET = env.str("RAZORPAY_WEBHOOK_SECRET", default="")
PAYMENTS_CURRENCY = "INR"

# --- JWT (SimpleJWT) ------------------------------------------------------------
SIMPLE_JWT = {
    # Short-lived: a stolen access token is only useful for minutes.
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=env.int("JWT_ACCESS_TOKEN_MINUTES", default=15)),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=env.int("JWT_REFRESH_TOKEN_DAYS", default=7)),
    # Every refresh returns a new refresh token and blacklists the old one, so a leaked
    # refresh token stops working as soon as the real client uses it once.
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
    # SIGNING_KEY defaults to SECRET_KEY: rotating SECRET_KEY logs everyone out.
}

# --- I18N / time --------------------------------------------------------------
LANGUAGE_CODE = "en-us"
# Store and compute in UTC; convert to local time only at the edges (UI, emails).
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# --- Static files -------------------------------------------------------------
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Uploaded and generated files (ticket PDFs). Local disk here; S3 or similar in production,
# so every web and worker container sees the same files.
MEDIA_URL = "media/"
MEDIA_ROOT = env.path("MEDIA_ROOT", default=BASE_DIR / "media")

# --- Email ------------------------------------------------------------------------
EMAIL_BACKEND = env.str("EMAIL_BACKEND", default="django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = env.str("EMAIL_HOST", default="localhost")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env.str("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env.str("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
EMAIL_TIMEOUT = 10  # seconds; without it a dead mail server hangs the task forever
DEFAULT_FROM_EMAIL = env.str("DEFAULT_FROM_EMAIL", default="tickets@booking.local")

# --- Logging ------------------------------------------------------------------
LOG_LEVEL = env("LOG_LEVEL", default="INFO")
LOGGING = build_logging_config(level=LOG_LEVEL, json_logs=env.bool("LOG_JSON", default=True))
