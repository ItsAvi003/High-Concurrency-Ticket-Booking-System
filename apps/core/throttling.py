"""
Rate limiting: an exact sliding window in Redis.

Why not DRF's built-in throttles? They read the request history from the cache, decide in
Python, then write it back. Two requests arriving together both read the same history,
both decide "allowed", and the second write overwrites the first: under concurrency more
requests get through than the limit. test_throttling.py shows it.

Here the whole check-and-record is one Lua script, which Redis runs without interleaving
anything else, so the limit is exact however many servers send requests.

Sliding window log: each allowed request is a member of a sorted set, scored by its time.
To decide, drop members older than the window, count the rest. Unlike a fixed
per-minute counter, there's no burst at the minute boundary (10 at 12:00:59 plus 10 at
12:01:00 would be 20 in two seconds).

Redis failing means no limit (fail open). The limiter protects capacity; it doesn't protect
correctness, which Postgres does. Turning a Redis outage into a full outage would be worse.
"""

import logging
import uuid

import redis
from django.conf import settings
from rest_framework.throttling import BaseThrottle

from apps.core.redis import client

logger = logging.getLogger(__name__)

PERIOD_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}

# Uses Redis's own clock (TIME), not each app server's, so servers with slightly different
# clocks still share one consistent window. Rejected requests aren't recorded, so hammering
# while blocked doesn't extend the block.
_SLIDING_WINDOW = """
local key, window_ms, limit, member = KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2]), ARGV[3]
local time = redis.call('TIME')
local now_ms = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
if redis.call('ZCARD', key) >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    return {0, tonumber(oldest[2]) + window_ms - now_ms}
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
return {1, 0}
"""


def parse_rate(rate: str) -> tuple[int, int]:
    """'10/minute' -> (10, 60)."""
    count, period = rate.split("/")
    return int(count), PERIOD_SECONDS[period]


class SlidingWindowThrottle(BaseThrottle):
    """Subclass and set `scope` to a key of settings.RATE_LIMITS."""

    scope: str = ""

    def __init__(self):
        self._wait_seconds = None

    def allow_request(self, request, view):
        rate = settings.RATE_LIMITS.get(self.scope)
        if not rate:
            return True
        limit, window_seconds = parse_rate(rate)
        key = f"ratelimit:{self.scope}:{self.identity(request)}"
        try:
            allowed, wait_ms = client(settings.REDIS_URL).eval(
                _SLIDING_WINDOW, 1, key, window_seconds * 1000, limit, uuid.uuid4().hex
            )
        except redis.RedisError as exc:
            logger.warning(
                "rate limiter unavailable, allowing request",
                extra={"scope": self.scope, "error": str(exc)},
            )
            return True
        self._wait_seconds = max(wait_ms, 0) / 1000
        return bool(allowed)

    def wait(self):
        # DRF puts this in the Retry-After header of the 429.
        return self._wait_seconds

    def identity(self, request) -> str:
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            return f"user:{user.pk}"
        # Client IP. Behind a proxy, DRF's NUM_PROXIES setting decides how much of
        # X-Forwarded-For to trust (Phase 8, Nginx).
        return f"ip:{self.get_ident(request)}"


class AuthRateThrottle(SlidingWindowThrottle):
    """Login and signup, per IP: slows down password guessing and account spam."""

    scope = "auth"


class BookingRateThrottle(SlidingWindowThrottle):
    scope = "bookings"


class PaymentRateThrottle(SlidingWindowThrottle):
    scope = "payments"
