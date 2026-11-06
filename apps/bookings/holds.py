"""
Redis hold keys: a fast filter in front of Postgres, never the source of truth.

A key seat_hold:<seat_id> means "don't bother asking Postgres, this seat is taken". The
request gets a 409 without using a database connection or waiting on a row lock.

Redis can only ever say "no". Every "yes" still goes through the row lock or version check
in services.py and the partial unique index. So when Redis is wrong or gone:

    key missing, seat held       request reaches Postgres, which says 409. Slower, correct.
    key present, seat free       a false 409, for at most the key's remaining TTL.
    Redis down                   no filter at all; Postgres handles everything.

None of those can sell a seat twice. Every function here swallows Redis errors for that
reason: a Redis outage must degrade booking, not break it.

Key lifecycle:
    claim    SET NX with a short TTL (BOOKING_CLAIM_SECONDS), before the database work
    promote  after commit, the value becomes the booking and the TTL becomes the hold's
    release  compare-and-delete on failure, cancel or expiry
"""

import logging
import math
import time
import uuid
from functools import lru_cache
from typing import NamedTuple

import redis
from django.conf import settings

logger = logging.getLogger(__name__)

SOCKET_TIMEOUT_SECONDS = 0.25

# Lua scripts run atomically inside Redis. Doing these as GET then DEL/SET from Python
# would leave a gap: our claim could expire, someone else could claim the seat, and we
# would then delete or overwrite *their* key.
_DELETE_IF_VALUE_MATCHES = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
_REPLACE_IF_VALUE_MATCHES = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[1], ARGV[2], 'EXAT', ARGV[3])
    return 1
end
return 0
"""

_UNAVAILABLE = object()
# Circuit breaker. Plain float: assignment is atomic in CPython, and the worst outcome of a
# race is one extra attempt. Per process, so each server discovers an outage on its own.
_skip_redis_until = 0.0


class Claim(NamedTuple):
    taken: bool  # True: someone else has the key, so reject right away
    token: str | None  # our key's value; None when Redis was unavailable


@lru_cache
def _client(url: str) -> redis.Redis:
    # One client (and connection pool) per process, shared by all threads.
    return redis.Redis.from_url(
        url,
        socket_connect_timeout=SOCKET_TIMEOUT_SECONDS,
        socket_timeout=SOCKET_TIMEOUT_SECONDS,
        decode_responses=True,
    )


def _with_redis(operation):
    """Run operation(client), or return _UNAVAILABLE if Redis is down or known to be down."""
    global _skip_redis_until
    if time.monotonic() < _skip_redis_until:
        return _UNAVAILABLE
    try:
        return operation(_client(settings.REDIS_URL))
    except redis.RedisError as exc:
        _skip_redis_until = time.monotonic() + settings.BOOKING_REDIS_COOLDOWN_SECONDS
        logger.warning("redis unavailable, using postgres only", extra={"error": str(exc)})
        return _UNAVAILABLE


def reset_circuit() -> None:
    """Forget a remembered outage. Used by tests, which simulate outages one at a time."""
    global _skip_redis_until
    _skip_redis_until = 0.0


def _key(seat_id: int) -> str:
    return f"seat_hold:{seat_id}"


def _booking_value(booking_id: int) -> str:
    return f"booking:{booking_id}"


def try_claim(seat_id: int) -> Claim:
    token = f"claim:{uuid.uuid4().hex}"
    acquired = _with_redis(
        lambda client: client.set(_key(seat_id), token, nx=True, ex=settings.BOOKING_CLAIM_SECONDS)
    )
    if acquired is _UNAVAILABLE:
        return Claim(taken=False, token=None)
    if not acquired:  # SET NX returns None when the key already exists
        return Claim(taken=True, token=None)
    return Claim(taken=False, token=token)


def promote(seat_id: int, token: str, booking) -> None:
    """
    The booking committed: make the key last exactly as long as the hold.

    Fails safe. If the claim already expired or Redis is down, there's simply no key, and
    other requests are rejected by Postgres instead.
    """
    # EXAT takes whole seconds. Rounding up can only outlive the hold by under a second.
    expires_at = math.ceil(booking.hold_expires_at.timestamp())
    _with_redis(
        lambda client: client.eval(
            _REPLACE_IF_VALUE_MATCHES, 1, _key(seat_id), token, _booking_value(booking.pk),
            expires_at,
        )
    )  # fmt: skip


def release_claim(seat_id: int, token: str) -> None:
    _with_redis(lambda client: client.eval(_DELETE_IF_VALUE_MATCHES, 1, _key(seat_id), token))


def release_booking(seat_id: int, booking_id: int) -> None:
    """
    Remove the key of a booking that gave up its seat. If this fails, the key's TTL still
    removes it; until then the seat gets false 409s, which is safe.
    """
    release_claim(seat_id, _booking_value(booking_id))
