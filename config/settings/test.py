import re

from .base import *  # noqa: F403
from .base import CACHES, RATE_LIMITS, REDIS_URL, build_logging_config, env

DEBUG = False

# Hashing passwords with PBKDF2 is deliberately slow; tests create many users.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# A Redis database only tests use, flushed before every test (see conftest.py). Hold keys
# are named after seat ids, and a fresh test database reuses those ids.
REDIS_URL = env("TEST_REDIS_URL", default=re.sub(r"/\d+$", "/15", REDIS_URL))
CACHES["default"]["LOCATION"] = REDIS_URL
CACHES["default"]["KEY_PREFIX"] = "test"

# Run tasks inline in the test process; tests don't need a broker or a worker.
CELERY_TASK_ALWAYS_EAGER = True

# The real Razorpay client, with its HTTP calls intercepted by the `responses` library.
PAYMENTS_GATEWAY = "razorpay"
RAZORPAY_KEY_ID = "rzp_test_unittest"
RAZORPAY_KEY_SECRET = "unittest-key-secret"
RAZORPAY_WEBHOOK_SECRET = "unittest-webhook-secret"

LOGGING = build_logging_config(level="WARNING", json_logs=False)

# High enough that ordinary tests never hit them; test_throttling.py sets real ones.
RATE_LIMITS = {scope: "100000/minute" for scope in RATE_LIMITS}
