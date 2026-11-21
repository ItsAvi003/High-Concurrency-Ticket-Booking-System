"""
N+1 detector for every list endpoint: the number of SQL queries must not depend on how many
rows the page has. Each test measures a page with 1 row and a page with 5 rows; any query
that runs once per row shows up as a difference.

When it fails, the message lists the queries, so you can see which relation is loaded lazily.
"""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.bookings import services as booking_services
from apps.notifications.services import ensure_ticket_pdf
from apps.payments.models import Payment
from apps.payments.services import record_capture

pytestmark = pytest.mark.django_db


def _queries(client, url):
    with CaptureQueriesContext(connection) as captured:
        response = client.get(url)
    assert response.status_code == 200, response.content
    return [q["sql"] for q in captured.captured_queries]


def assert_constant_queries(client, url, add_row):
    """Call add_row() once, measure; call it 4 more times, measure; compare."""
    add_row()
    small = _queries(client, url)
    for _ in range(4):
        add_row()
    large = _queries(client, url)
    assert len(large) == len(small), (
        f"{url}: {len(small)} queries for 1 row but {len(large)} for 5 (N+1). Queries for 5:\n"
        + "\n".join(large)
    )
    return len(large)


def test_public_event_list(settings, api_client, make_event):
    settings.EVENT_LISTING_CACHE_SECONDS = 0  # measure the database work, not a cache hit

    count = assert_constant_queries(api_client, reverse("events:event-list"), make_event)

    assert count == 1


def test_venue_list_with_upcoming_events(api_client, make_venue, make_event):
    def venue_with_events():
        venue = make_venue()
        for _ in range(4):  # more than the 3 shown, so the per-venue slice is exercised
            make_event(venue=venue)

    count = assert_constant_queries(api_client, reverse("events:venue-list"), venue_with_events)

    assert count == 3  # COUNT for the page numbers, venues, then ONE query for all their events


def test_venue_list_shows_the_next_three_events_per_venue(api_client, make_venue, make_event):
    from datetime import timedelta

    venue = make_venue()
    events = [make_event(venue=venue, starts_in=timedelta(days=d)) for d in (9, 1, 5, 3)]

    upcoming = api_client.get(reverse("events:venue-list")).json()["results"][0]["upcoming_events"]

    soonest_three = sorted(events, key=lambda e: e.starts_at)[:3]
    assert [e["id"] for e in upcoming] == [e.pk for e in soonest_three]


def test_my_bookings_with_payment_and_ticket(customer, client_for, make_event):
    event = make_event()
    seats = iter(event.seats.all())
    counter = iter(range(100))

    def paid_booking_with_ticket():
        booking = booking_services.book_seat(user=customer, seat_id=next(seats).pk)
        order_id = f"order_{next(counter)}"
        Payment.objects.create(
            booking=booking, provider_order_id=order_id, amount_paise=49900, currency="INR"
        )
        record_capture(order_id=order_id, payment_id=f"pay_{order_id}", amount_paise=49900,
                       currency="INR")  # fmt: skip
        ensure_ticket_pdf(booking.pk)

    client = client_for(customer)
    count = assert_constant_queries(
        client, reverse("bookings:booking-list"), paid_booking_with_ticket
    )

    assert count == 2  # the JWT user lookup + one page query
    first = client.get(reverse("bookings:booking-list")).json()["results"][0]
    assert (first["payment_status"], first["ticket_ready"]) == ("captured", True)


def test_organizer_event_list(client_for, organizer, make_event):
    client = client_for(organizer)

    assert_constant_queries(
        client, reverse("events:organizer-event-list"), lambda: make_event(organizer=organizer)
    )


def test_seat_map(api_client, make_event, make_venue):
    event = make_event(venue=make_venue(rows=1, seats_per_row=1))
    url = reverse("events:event-seats", kwargs={"pk": event.pk})
    small = len(_queries(api_client, url))

    big = make_event(venue=make_venue(rows=5, seats_per_row=10))
    large = len(_queries(api_client, reverse("events:event-seats", kwargs={"pk": big.pk})))

    assert small == large


def test_user_list(client_for, platform_admin, make_user):
    assert_constant_queries(client_for(platform_admin), reverse("accounts:user-list"), make_user)
