import time
from collections import Counter

import pytest
from django.urls import reverse
from rest_framework.test import APIRequestFactory
from rest_framework.throttling import SimpleRateThrottle

from apps.bookings.concurrency import run_in_parallel
from apps.core.throttling import SlidingWindowThrottle, parse_rate

BOOKINGS_URL = reverse("bookings:booking-list")
LOGIN_URL = reverse("accounts:token-obtain")


@pytest.mark.parametrize(
    ("rate", "parsed"), [("10/minute", (10, 60)), ("2/second", (2, 1)), ("100/day", (100, 86400))]
)
def test_parse_rate(rate, parsed):
    assert parse_rate(rate) == parsed


@pytest.fixture
def seats(make_event, make_venue):
    return list(make_event(venue=make_venue(rows=1, seats_per_row=8)).seats.all())


# --- through the API ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_booking_over_the_limit_gets_429_with_retry_after(settings, client_for, customer, seats):
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "bookings": "3/minute"}
    client = client_for(customer)

    statuses = [client.post(BOOKINGS_URL, {"seat": seat.pk}).status_code for seat in seats[:4]]

    assert statuses == [201, 201, 201, 429]
    blocked = client.post(BOOKINGS_URL, {"seat": seats[4].pk})
    assert 0 < int(blocked["Retry-After"]) <= 60


@pytest.mark.django_db
def test_limits_are_per_user(settings, client_for, make_user, seats):
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "bookings": "1/minute"}
    alice, bob = client_for(make_user()), client_for(make_user())

    assert alice.post(BOOKINGS_URL, {"seat": seats[0].pk}).status_code == 201
    assert alice.post(BOOKINGS_URL, {"seat": seats[1].pk}).status_code == 429
    assert bob.post(BOOKINGS_URL, {"seat": seats[1].pk}).status_code == 201


@pytest.mark.django_db
def test_reading_bookings_is_not_limited(settings, client_for, customer):
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "bookings": "1/minute"}
    client = client_for(customer)

    assert {client.get(BOOKINGS_URL).status_code for _ in range(5)} == {200}


@pytest.mark.django_db
def test_login_is_limited_per_ip_even_with_wrong_passwords(settings, api_client, customer):
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "auth": "3/minute"}

    statuses = [
        api_client.post(LOGIN_URL, {"email": customer.email, "password": "guess"}).status_code
        for _ in range(5)
    ]

    assert statuses == [401, 401, 401, 429, 429]


@pytest.mark.django_db
def test_a_fake_forwarded_for_header_cannot_dodge_the_login_limit(settings, api_client, customer):
    # An attacker sends a different X-Forwarded-For on every request. Without a trusted proxy
    # count, DRF would take that header as the client IP and give each guess a fresh limit.
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "auth": "3/minute"}

    statuses = [
        api_client.post(
            LOGIN_URL,
            {"email": customer.email, "password": "guess"},
            HTTP_X_FORWARDED_FOR=f"203.0.113.{i}",
        ).status_code
        for i in range(5)
    ]

    assert statuses == [401, 401, 401, 429, 429]


@pytest.mark.django_db
def test_behind_one_proxy_the_client_ip_comes_from_the_proxy(settings, api_client, customer):
    # Nginx overwrites X-Forwarded-For with the real client address; with NUM_PROXIES = 1
    # that address is what's limited, so two real clients get separate limits.
    settings.REST_FRAMEWORK = {**settings.REST_FRAMEWORK, "NUM_PROXIES": 1}
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "auth": "1/minute"}

    def attempt(client_ip):
        return api_client.post(
            LOGIN_URL,
            {"email": customer.email, "password": "guess"},
            HTTP_X_FORWARDED_FOR=client_ip,
        ).status_code

    assert [attempt("198.51.100.1"), attempt("198.51.100.1")] == [401, 429]
    assert attempt("198.51.100.2") == 401


@pytest.mark.django_db
def test_window_slides(settings, client_for, customer, seats):
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "bookings": "2/second"}
    client = client_for(customer)
    assert [client.post(BOOKINGS_URL, {"seat": s.pk}).status_code for s in seats[:3]] == [
        201,
        201,
        429,
    ]

    time.sleep(1.1)  # the first two requests have left the one-second window

    assert client.post(BOOKINGS_URL, {"seat": seats[3].pk}).status_code == 201


@pytest.mark.django_db
def test_retrying_while_blocked_does_not_extend_the_block(settings, client_for, customer, seats):
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "bookings": "2/second"}
    client = client_for(customer)
    client.post(BOOKINGS_URL, {"seat": seats[0].pk})
    client.post(BOOKINGS_URL, {"seat": seats[1].pk})

    time.sleep(0.5)
    hammering = [client.post(BOOKINGS_URL, {"seat": seats[2].pk}).status_code for _ in range(5)]
    time.sleep(0.6)  # one second after the two allowed requests, not after the rejected ones

    assert set(hammering) == {429}
    assert client.post(BOOKINGS_URL, {"seat": seats[2].pk}).status_code == 201


@pytest.mark.django_db
def test_limiter_fails_open_when_redis_is_down(settings, client_for, customer, seats):
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "bookings": "1/minute"}
    settings.REDIS_URL = "redis://127.0.0.1:1/0"
    client = client_for(customer)

    statuses = [client.post(BOOKINGS_URL, {"seat": s.pk}).status_code for s in seats[:3]]

    # No limiter, but the ticket cap and the seat locks still hold, in Postgres.
    assert statuses == [201, 201, 201]


# --- exact under concurrency, unlike DRF's built-in throttle -------------------------------------


class _OurThrottle(SlidingWindowThrottle):
    scope = "race"

    def identity(self, request):
        return "everyone"


class _DrfThrottle(SimpleRateThrottle):
    """DRF's own implementation, read-modify-write through the Django cache."""

    rate = "10/minute"

    def get_cache_key(self, request, view):
        return "drf-race"


def _allowed_out_of_50(throttle_class):
    request = APIRequestFactory().post("/")

    def attempt():
        return throttle_class().allow_request(request, view=None)

    outcomes = run_in_parallel(attempt, [()] * 50)
    assert [o.error for o in outcomes if o.error] == []
    return Counter(o.value for o in outcomes)[True]


@pytest.mark.django_db(transaction=True)
def test_sliding_window_is_exact_under_concurrency(settings):
    settings.RATE_LIMITS = {**settings.RATE_LIMITS, "race": "10/minute"}

    ours = _allowed_out_of_50(_OurThrottle)
    drf = _allowed_out_of_50(_DrfThrottle)

    print(f"\n50 simultaneous requests, limit 10: ours allowed {ours}, DRF's allowed {drf}")
    assert ours == 10
    # DRF's can only overshoot, never undershoot. How far varies run to run, so this test
    # documents it instead of asserting an exact number.
    assert drf >= 10
