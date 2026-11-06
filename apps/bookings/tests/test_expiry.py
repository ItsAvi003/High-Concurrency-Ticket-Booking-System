"""
Holds running out: lazily, when a buyer finds one, and by the Celery sweeper. To keep these
tests fast, a hold "expires" by moving hold_expires_at into the past and removing the Redis
key, which is what the TTL would do. test_holds.py has one test that really waits.
"""

import threading
from collections import Counter
from datetime import timedelta

import pytest
import redis
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone

from apps.bookings import services, tasks
from apps.bookings.concurrency import run_in_parallel
from apps.bookings.exceptions import BookingNotCancellable, SeatUnavailable
from apps.bookings.models import Booking
from apps.bookings.services import OPTIMISTIC, PESSIMISTIC
from apps.events.models import Seat
from config.celery import app as celery_app


@pytest.fixture
def seat(make_event):
    return make_event().seats.first()


@pytest.fixture(params=[PESSIMISTIC, OPTIMISTIC])
def strategy(request, settings):
    settings.BOOKING_LOCK_STRATEGY = request.param
    return request.param


@pytest.fixture
def expire(settings):
    def _expire(booking):
        Booking.objects.filter(pk=booking.pk).update(
            hold_expires_at=timezone.now() - timedelta(seconds=1)
        )
        booking.refresh_from_db()
        client = redis.Redis.from_url(settings.REDIS_URL)
        client.delete(f"seat_hold:{booking.seat_id}")
        client.close()

    return _expire


# --- the hold itself ------------------------------------------------------------------------


@pytest.mark.django_db
def test_booking_response_says_when_the_hold_ends(client_for, customer, seat):
    before = timezone.now()

    response = client_for(customer).post(reverse("bookings:booking-list"), {"seat": seat.pk})

    booking = Booking.objects.get(pk=response.json()["id"])
    assert response.json()["hold_expires_at"] is not None
    expected = before + timedelta(minutes=10)
    assert abs((booking.hold_expires_at - expected).total_seconds()) < 5
    seat.refresh_from_db()
    assert seat.status == Seat.Status.HELD


@pytest.mark.django_db
def test_held_seat_is_not_available_to_the_public(api_client, make_event, customer):
    event = make_event()
    services.book_seat(user=customer, seat_id=event.seats.first().pk)

    body = api_client.get(reverse("events:event-detail", kwargs={"pk": event.pk})).json()

    assert (body["total_seats"], body["available_seats"]) == (12, 11)


# --- lazy expiry: correct with no sweeper at all ------------------------------------------


@pytest.mark.django_db
def test_buyer_takes_over_an_expired_hold_with_no_sweeper(
    strategy, expire, customer, make_user, seat
):
    old = services.book_seat(user=customer, seat_id=seat.pk)
    expire(old)

    new = services.book_seat(user=make_user(), seat_id=seat.pk)

    old.refresh_from_db()
    seat.refresh_from_db()
    assert old.status == Booking.Status.EXPIRED
    assert new.status == Booking.Status.PENDING
    assert seat.status == Seat.Status.HELD


@pytest.mark.django_db
def test_live_hold_is_refused_by_postgres_alone(strategy, customer, make_user, seat):
    services.book_seat_pessimistic(user=customer, seat_id=seat.pk)
    book_without_redis = (
        services.book_seat_pessimistic if strategy == PESSIMISTIC else services.book_seat_optimistic
    )

    with pytest.raises(SeatUnavailable):
        book_without_redis(user=make_user(), seat_id=seat.pk)


@pytest.mark.django_db
def test_paid_seat_is_never_taken_over(expire, customer, make_user, seat):
    booking = services.book_seat(user=customer, seat_id=seat.pk)
    Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CONFIRMED)
    Seat.objects.filter(pk=seat.pk).update(status=Seat.Status.BOOKED)
    expire(booking)  # the old timestamp is meaningless once paid

    with pytest.raises(SeatUnavailable):
        services.book_seat(user=make_user(), seat_id=seat.pk)


@pytest.mark.django_db
def test_held_seat_with_no_booking_is_repaired_not_stuck(strategy, customer, seat):
    Seat.objects.filter(pk=seat.pk).update(status=Seat.Status.HELD)

    booking = services.book_seat(user=customer, seat_id=seat.pk)

    assert booking.status == Booking.Status.PENDING


# --- cancelling around expiry ----------------------------------------------------------------


@pytest.mark.django_db
def test_cancel_of_an_expired_hold_cannot_free_the_new_owners_seat(
    expire, customer, make_user, seat
):
    old = services.book_seat(user=customer, seat_id=seat.pk)
    expire(old)
    new = services.book_seat(user=make_user(), seat_id=seat.pk)

    with pytest.raises(BookingNotCancellable):
        services.cancel_booking(booking=old)

    seat.refresh_from_db()
    new.refresh_from_db()
    assert seat.status == Seat.Status.HELD
    assert new.status == Booking.Status.PENDING


@pytest.mark.django_db
def test_cancel_of_an_overdue_but_unswept_hold_works(expire, customer, seat):
    booking = services.book_seat(user=customer, seat_id=seat.pk)
    expire(booking)

    cancelled = services.cancel_booking(booking=booking)

    seat.refresh_from_db()
    assert cancelled.status == Booking.Status.CANCELLED
    assert seat.status == Seat.Status.AVAILABLE


# --- the sweeper --------------------------------------------------------------------------


@pytest.mark.django_db
def test_sweeper_releases_expired_hold(expire, customer, seat):
    booking = services.book_seat(user=customer, seat_id=seat.pk)
    version_when_held = Seat.objects.get(pk=seat.pk).version
    expire(booking)

    assert services.release_expired_holds() == 1

    booking.refresh_from_db()
    seat.refresh_from_db()
    assert booking.status == Booking.Status.EXPIRED
    assert seat.status == Seat.Status.AVAILABLE
    assert seat.version == version_when_held + 1  # or an optimistic writer would miss it


@pytest.mark.django_db
def test_sweeper_removes_the_key_of_a_hold_expired_early(settings, customer, seat):
    # Only the database timestamp moves, so the key is still there, as it would be if the
    # app and Redis clocks disagreed.
    booking = services.book_seat(user=customer, seat_id=seat.pk)
    Booking.objects.filter(pk=booking.pk).update(
        hold_expires_at=timezone.now() - timedelta(seconds=1)
    )

    services.release_expired_holds()

    client = redis.Redis.from_url(settings.REDIS_URL)
    assert client.exists(f"seat_hold:{seat.pk}") == 0
    client.close()


@pytest.mark.django_db
def test_sweeper_leaves_live_holds_alone(customer, seat):
    booking = services.book_seat(user=customer, seat_id=seat.pk)

    assert services.release_expired_holds() == 0

    booking.refresh_from_db()
    assert booking.status == Booking.Status.PENDING


@pytest.mark.django_db
@pytest.mark.parametrize("status", [Booking.Status.CONFIRMED, Booking.Status.CANCELLED])
def test_sweeper_only_touches_pending_bookings(expire, customer, seat, status):
    booking = services.book_seat(user=customer, seat_id=seat.pk)
    Booking.objects.filter(pk=booking.pk).update(status=status)
    expire(booking)

    assert services.release_expired_holds() == 0

    booking.refresh_from_db()
    assert booking.status == status


@pytest.mark.django_db
def test_sweeper_is_idempotent(expire, customer, seat):
    expire(services.book_seat(user=customer, seat_id=seat.pk))

    assert services.release_expired_holds() == 1
    assert services.release_expired_holds() == 0


@pytest.mark.django_db
def test_sweeper_rechecks_under_the_lock(expire, customer, make_user, seat):
    # The sweeper listed this booking, then a buyer took over the seat before the sweeper
    # got to it. Acting on the out-of-date list would free the new owner's seat.
    old = services.book_seat(user=customer, seat_id=seat.pk)
    expire(old)
    new = services.book_seat(user=make_user(), seat_id=seat.pk)

    assert services._release_one_expired_hold(old.pk, seat.pk) is False

    seat.refresh_from_db()
    new.refresh_from_db()
    assert seat.status == Seat.Status.HELD
    assert new.status == Booking.Status.PENDING


@pytest.mark.django_db
def test_sweeper_batch_drains_a_backlog_across_runs(expire, customer, make_event):
    for seat in make_event().seats.all()[:5]:
        expire(services.book_seat(user=customer, seat_id=seat.pk))

    assert services.release_expired_holds(batch_size=2) == 2
    assert services.release_expired_holds(batch_size=2) == 2
    assert services.release_expired_holds(batch_size=2) == 1


@pytest.mark.django_db(transaction=True)
def test_sweeper_skips_a_seat_a_buyer_has_locked(expire, customer, seat):
    expire(services.book_seat(user=customer, seat_id=seat.pk))
    locked, finish = threading.Event(), threading.Event()

    def buyer_holding_the_lock():
        try:
            with transaction.atomic():
                Seat.objects.select_for_update().get(pk=seat.pk)
                locked.set()
                finish.wait(10)
        finally:
            connection.close()

    thread = threading.Thread(target=buyer_holding_the_lock)
    thread.start()
    locked.wait(10)
    try:
        assert services.release_expired_holds() == 0  # moved on instead of waiting
    finally:
        finish.set()
        thread.join(10)

    assert services.release_expired_holds() == 1  # picked up on the next sweep


# --- Celery wiring -----------------------------------------------------------------------------


@pytest.mark.django_db
def test_task_runs_the_sweep(expire, customer, seat):
    expire(services.book_seat(user=customer, seat_id=seat.pk))

    assert tasks.release_expired_holds.apply().get() == 1


def test_beat_schedules_a_task_the_worker_knows_about():
    entry = celery_app.conf.beat_schedule["release-expired-holds"]

    celery_app.loader.import_default_modules()
    assert entry["task"] in celery_app.tasks
    assert entry["schedule"] == 60.0


# --- real concurrency --------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_buyers_and_sweepers_racing_for_one_expired_hold(
    strategy, expire, customer, make_venue, make_event, make_user
):
    seat = make_event(venue=make_venue(rows=1, seats_per_row=1)).seats.get()
    old = services.book_seat(user=customer, seat_id=seat.pk)
    expire(old)
    buyers = [make_user() for _ in range(20)]

    def buy(user):
        return services.book_seat(user=user, seat_id=seat.pk)

    def sweep(_):
        return services.release_expired_holds()

    calls = [(buy, user) for user in buyers] + [(sweep, None) for _ in range(5)]
    outcomes = run_in_parallel(lambda action, arg: (action.__name__, action(arg)), calls)

    bought = [o for o in outcomes if o.error is None and o.value[0] == "buy"]
    rejected = Counter(type(o.error).__name__ for o in outcomes if o.error)
    print(f"\n[{strategy}] 20 buyers + 5 sweepers: {len(bought)} bought, {dict(rejected)}")
    assert len(bought) == 1
    assert set(rejected) <= {"SeatUnavailable", "SeatContended"}
    assert sum(rejected.values()) == 19

    old.refresh_from_db()
    seat.refresh_from_db()
    assert old.status == Booking.Status.EXPIRED
    assert seat.status == Seat.Status.HELD
    active = Booking.objects.filter(seat=seat, status__in=Booking.ACTIVE_STATUSES)
    assert [b.user_id for b in active] == [bought[0].value[1].user_id]
