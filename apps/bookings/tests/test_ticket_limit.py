"""At most BOOKING_MAX_TICKETS_PER_EVENT live holds plus paid tickets per user per event."""

from collections import Counter
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.bookings import services
from apps.bookings.concurrency import run_in_parallel
from apps.bookings.exceptions import TicketLimitReached
from apps.bookings.models import Booking
from apps.bookings.services import OPTIMISTIC, PESSIMISTIC


@pytest.fixture(params=[PESSIMISTIC, OPTIMISTIC])
def strategy(request, settings):
    settings.BOOKING_LOCK_STRATEGY = request.param
    settings.BOOKING_MAX_TICKETS_PER_EVENT = 3
    return request.param


@pytest.fixture
def seats(make_event, make_venue):
    return list(make_event(venue=make_venue(rows=2, seats_per_row=10)).seats.all())


@pytest.mark.django_db
def test_one_past_the_limit_is_refused(strategy, customer, seats):
    for seat in seats[:3]:
        services.book_seat(user=customer, seat_id=seat.pk)

    with pytest.raises(TicketLimitReached):
        services.book_seat(user=customer, seat_id=seats[3].pk)


@pytest.mark.django_db
def test_paid_tickets_count_but_cancelled_and_lapsed_holds_dont(strategy, customer, seats):
    paid, cancelled, lapsed = (services.book_seat(user=customer, seat_id=s.pk) for s in seats[:3])
    Booking.objects.filter(pk=paid.pk).update(status=Booking.Status.CONFIRMED)
    services.cancel_booking(booking=cancelled)
    Booking.objects.filter(pk=lapsed.pk).update(hold_expires_at=timezone.now() - timedelta(1))

    # One paid ticket counts; the cancelled and lapsed ones don't: two more are allowed.
    services.book_seat(user=customer, seat_id=seats[3].pk)
    services.book_seat(user=customer, seat_id=seats[4].pk)
    with pytest.raises(TicketLimitReached):
        services.book_seat(user=customer, seat_id=seats[5].pk)


@pytest.mark.django_db
def test_the_limit_is_per_event(strategy, customer, seats, make_event):
    for seat in seats[:3]:
        services.book_seat(user=customer, seat_id=seat.pk)

    other_event_seat = make_event().seats.first()

    assert services.book_seat(user=customer, seat_id=other_event_seat.pk).status == "pending"


@pytest.mark.django_db
def test_other_users_are_unaffected(strategy, customer, make_user, seats):
    for seat in seats[:3]:
        services.book_seat(user=customer, seat_id=seat.pk)

    assert services.book_seat(user=make_user(), seat_id=seats[3].pk).status == "pending"


@pytest.mark.django_db
def test_api_returns_409_with_a_clear_message(settings, client_for, customer, seats):
    settings.BOOKING_MAX_TICKETS_PER_EVENT = 1
    client = client_for(customer)
    client.post("/api/v1/bookings/", {"seat": seats[0].pk})

    response = client.post("/api/v1/bookings/", {"seat": seats[1].pk})

    assert response.status_code == 409
    assert response.json()["detail"] == TicketLimitReached.default_detail


@pytest.mark.django_db(transaction=True)
def test_parallel_requests_from_one_user_cannot_race_past_the_limit(strategy, customer, seats):
    # 20 different seats, all requested by one user at the same instant. Without the advisory
    # lock each request would count 0 existing tickets and all 20 would succeed.
    outcomes = run_in_parallel(
        lambda seat_id: services.book_seat(user=customer, seat_id=seat_id),
        [(seat.pk,) for seat in seats],
    )

    results = Counter("booked" if o.error is None else type(o.error).__name__ for o in outcomes)
    print(f"\n[{strategy}] one user, 20 parallel requests, limit 3 -> {dict(results)}")
    assert results == {"booked": 3, "TicketLimitReached": 17}
    assert Booking.objects.filter(user=customer).count() == 3
