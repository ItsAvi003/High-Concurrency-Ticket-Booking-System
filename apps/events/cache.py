"""
Redis cache for the public event list and event detail.

These are the most-read pages, identical for every visitor, and they change rarely, so
they're ideal for caching. Two kinds of change, two kinds of freshness:

    an event or venue is edited   invalidated at once: every cache key contains a "listing
                                  version", and any change writes a new version (signals.py).
                                  Old entries are never read again and expire by themselves.
    seats are booked              NOT invalidated: available_seats may be up to TTL seconds
                                  stale. Invalidating on every booking would empty the cache
                                  exactly when traffic peaks. Correctness doesn't depend on
                                  this number; booking is decided in Postgres.

Why a version instead of deleting keys? One event appears in many cached lists (every
filter, every page), and Redis can't delete "every key mentioning event 42" cheaply.
Changing one small version key makes all of them unreachable at once.

Fails open: if Redis is down, responses are built from the database as if uncached.
"""

import hashlib
import logging
import uuid

import redis
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

VERSION_KEY = "events:listing:version"
INITIAL_VERSION = "initial"
HIT, MISS, BYPASS = "HIT", "MISS", "BYPASS"


def bump_listing_version() -> None:
    try:
        # A random value, not a counter: a counter that was evicted would restart at a
        # number some old entries were stored under.
        cache.set(VERSION_KEY, uuid.uuid4().hex, timeout=None)
    except redis.RedisError as exc:
        # The old entries live on, at most TTL seconds; nothing else can be done here.
        logger.warning("could not invalidate the event cache", extra={"error": str(exc)})


def cached(request, build):
    """
    Return (data, status) where status is HIT, MISS or BYPASS. `build()` makes the data on a
    miss. The key covers the full path, so every filter, page size and cursor is separate.
    """
    ttl = settings.EVENT_LISTING_CACHE_SECONDS
    if ttl <= 0:
        return build(), BYPASS
    try:
        version = cache.get(VERSION_KEY, INITIAL_VERSION)
        path = hashlib.sha256(request.get_full_path().encode()).hexdigest()
        key = f"events:listing:{version}:{path}"
        data = cache.get(key)
    except redis.RedisError as exc:
        logger.warning("event cache unavailable", extra={"error": str(exc)})
        return build(), BYPASS
    if data is not None:
        return data, HIT

    data = build()
    try:
        cache.set(key, data, timeout=ttl)
    except redis.RedisError as exc:
        logger.warning("could not store in the event cache", extra={"error": str(exc)})
    return data, MISS
