from functools import lru_cache

import redis

SOCKET_TIMEOUT_SECONDS = 0.25


@lru_cache
def client(url: str) -> redis.Redis:
    """
    One client (and connection pool) per Redis URL per process, shared by all threads.
    Short timeouts: callers treat Redis as optional and fall back when it's slow or down.
    """
    return redis.Redis.from_url(
        url,
        socket_connect_timeout=SOCKET_TIMEOUT_SECONDS,
        socket_timeout=SOCKET_TIMEOUT_SECONDS,
        decode_responses=True,
    )
