"""
The Redis filter, and above all what happens when Redis is wrong or gone. In every failure
below, the outcome may be slower or falsely cautious, but a seat is never sold twice.
"""

import time

import pytest
import redis
from django.urls import reverse

from apps.bookings import holds, services
from apps.bookings.exceptions import EventNotBookable, SeatUnavailable
from apps.bookings.models import Booking
from apps.bookings.services import OPTIMISTIC, PESSIMISTIC
from apps.events.models import Event, Seat

pytestmark = pytest.mark.django_db

URL = reverse("bookings:booking-list")
NOTHING_LISTENS_HERE = "redis://127.0.0.1:1/0"


@pytest.fixture
def redis_client(settings):
    client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    yield client
    client.close()


@pytest.fixture
def seat(make_event):
    return make_event().seats.first()


@pytest.fixture(params=[PESSIMISTIC, OPTIMISTIC])
def strategy(request, settings):
    settings.BOOKING_LOCK_STRATEGY = request.param
    return request.param


# --- normal operation --------------------------------------------------------------------


def test_booking_creates_key_lasting_as_long_as_the_hold(redis_client, customer, seat):
    booking = services.book_seat(user=customer, seat_id=seat.pk)

    key = f"seat_hold:{seat.pk}"
    assert redis_client.get(key) == f"booking:{booking.pk}"
    assert 590 <= redis_client.ttl(key) <= 601


def test_rival_is_rejected_without_touching_postgres(
    customer, make_user, seat, django_assert_num_queries
):
    services.book_seat(user=customer, seat_id=seat.pk)
    rival = make_user()

    with django_assert_num_queries(0), pytest.raises(SeatUnavailable):
        services.book_seat(user=rival, seat_id=seat.pk)


def test_failed_booking_does_not_leave_a_key_behind(redis_client, customer, make_event):
    seat = make_event(status=Event.Status.DRAFT).seats.first()

    with pytest.raises(EventNotBookable):
        services.book_seat(user=customer, seat_id=seat.pk)

    assert redis_client.exists(f"seat_hold:{seat.pk}") == 0


def test_cancel_removes_the_key_so_the_seat_sells_immediately(
    redis_client, customer, make_user, seat
):
    booking = services.book_seat(user=customer, seat_id=seat.pk)

    services.cancel_booking(booking=booking)

    assert redis_client.exists(f"seat_hold:{seat.pk}") == 0
    assert services.book_seat(user=make_user(), seat_id=seat.pk).status == Booking.Status.PENDING


# --- the claim ---------------------------------------------------------------------------


def test_claim_is_short_lived_so_a_crash_cannot_block_a_seat_for_long(redis_client):
    # A server that dies right after try_claim never promotes or releases. Only the TTL
    # cleans up, so it has to be seconds, not the 10 minutes of a real hold.
    claim = holds.try_claim(12345)

    assert claim.token is not None
    assert 0 < redis_client.ttl("seat_hold:12345") <= 10
    assert holds.try_claim(12345).taken is True


def test_release_never_deletes_someone_elses_key(redis_client):
    # Our claim expired during a slow transaction, and another request claimed the seat.
    redis_client.set("seat_hold:1", "claim:someone-else")

    holds.release_claim(1, "claim:mine")

    assert redis_client.get("seat_hold:1") == "claim:someone-else"


def test_promote_never_overwrites_someone_elses_key(redis_client, customer, seat):
    booking = services.book_seat_pessimistic(user=customer, seat_id=seat.pk)
    redis_client.set(f"seat_hold:{seat.pk}", "claim:someone-else")

    holds.promote(seat.pk, "claim:mine", booking)

    assert redis_client.get(f"seat_hold:{seat.pk}") == "claim:someone-else"


def test_failed_release_of_a_booking_leaves_other_bookings_key_alone(redis_client):
    redis_client.set("seat_hold:1", "booking:2")

    holds.release_booking(1, booking_id=99)

    assert redis_client.get("seat_hold:1") == "booking:2"


# --- real expiry -------------------------------------------------------------------------


def test_real_ttl_expiry_end_to_end(settings, redis_client, customer, make_user, seat):
    # No mocks and no faked clocks: this really waits for Redis to expire the key.
    settings.BOOKING_HOLD_SECONDS = 1
    first = services.book_seat(user=customer, seat_id=seat.pk)
    with pytest.raises(SeatUnavailable):
        services.book_seat(user=make_user(), seat_id=seat.pk)

    time.sleep(2.2)  # EXAT rounds up, so the key can outlive a 1s hold by under a second

    assert redis_client.exists(f"seat_hold:{seat.pk}") == 0
    second = services.book_seat(user=make_user(), seat_id=seat.pk)
    first.refresh_from_db()
    assert first.status == Booking.Status.EXPIRED
    assert second.status == Booking.Status.PENDING


# --- Redis is down -----------------------------------------------------------------------


def test_redis_down_booking_still_works_and_postgres_rejects_rivals(
    settings, strategy, client_for, customer, make_user, seat
):
    # A real connection attempt to a port nothing listens on.
    settings.REDIS_URL = NOTHING_LISTENS_HERE
    client = client_for(customer)

    created = client.post(URL, {"seat": seat.pk})
    assert created.status_code == 201

    holds.reset_circuit()  # make the next request really try Redis again, too
    rival = client_for(make_user()).post(URL, {"seat": seat.pk})
    assert rival.status_code == 409
    assert Booking.objects.count() == 1

    booking_id = created.json()["id"]
    cancel = client.post(reverse("bookings:booking-cancel", kwargs={"pk": booking_id}))
    assert cancel.status_code == 200
    seat.refresh_from_db()
    assert seat.status == Seat.Status.AVAILABLE


def test_circuit_breaker_stops_calling_redis_during_an_outage(
    settings, monkeypatch, customer, make_user, make_event
):
    settings.REDIS_URL = NOTHING_LISTENS_HERE
    calls = []
    real_client = holds._client

    def counting_client(url):
        calls.append(url)
        return real_client(url)

    monkeypatch.setattr(holds, "_client", counting_client)
    first_seat, second_seat = make_event().seats.all()[:2]

    services.book_seat(user=customer, seat_id=first_seat.pk)
    services.book_seat(user=make_user(), seat_id=second_seat.pk)

    assert len(calls) == 1  # the first failure opened the breaker for everything after it


def test_circuit_breaker_tries_redis_again_after_the_cooldown(settings, redis_client):
    good_url = settings.REDIS_URL
    settings.BOOKING_REDIS_COOLDOWN_SECONDS = 0.05
    settings.REDIS_URL = NOTHING_LISTENS_HERE
    assert holds.try_claim(1).token is None  # fails and opens the breaker

    settings.REDIS_URL = good_url
    assert holds.try_claim(1).token is None  # breaker open: Redis isn't even asked
    time.sleep(0.1)

    assert holds.try_claim(1).token is not None  # recovered by itself


def test_redis_dying_after_the_claim_does_not_fail_the_booking(monkeypatch, customer, seat):
    # The dangerous moment: the seat is committed in Postgres, then Redis goes away.
    def broken_eval(*args, **kwargs):
        raise redis.ConnectionError("gone")

    monkeypatch.setattr(redis.Redis, "eval", broken_eval)

    booking = services.book_seat(user=customer, seat_id=seat.pk)

    assert booking.status == Booking.Status.PENDING
    seat.refresh_from_db()
    assert seat.status == Seat.Status.HELD


# --- Redis is wrong ----------------------------------------------------------------------


def test_redis_wiped_during_live_hold_cannot_cause_a_double_sale(
    redis_client, strategy, customer, make_user, seat
):
    # A restart without persistence, or a FLUSHALL. Redis has forgotten; Postgres hasn't.
    booking = services.book_seat(user=customer, seat_id=seat.pk)
    redis_client.flushdb()

    with pytest.raises(SeatUnavailable):
        services.book_seat(user=make_user(), seat_id=seat.pk)

    assert Booking.objects.get(seat=seat, status=Booking.Status.PENDING) == booking


def test_stale_key_causes_a_false_409_only_until_it_expires(
    redis_client, customer, make_user, seat
):
    # Cancel committed, but deleting the key failed. Seat is free; Redis says otherwise.
    redis_client.set(f"seat_hold:{seat.pk}", "booking:999", ex=600)

    with pytest.raises(SeatUnavailable):
        services.book_seat(user=customer, seat_id=seat.pk)
    seat.refresh_from_db()
    assert seat.status == Seat.Status.AVAILABLE  # the truth was never affected

    redis_client.delete(f"seat_hold:{seat.pk}")  # what the TTL does at the latest
    assert services.book_seat(user=make_user(), seat_id=seat.pk).status == Booking.Status.PENDING
