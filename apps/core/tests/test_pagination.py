from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from apps.core.pagination import KeysetPagination
from apps.events.models import Event

pytestmark = pytest.mark.django_db

LIST_URL = reverse("events:event-list")


@pytest.fixture(autouse=True)
def no_cache(settings):
    # These tests change rows with .update(), which (by design) doesn't invalidate the cache.
    settings.EVENT_LISTING_CACHE_SECONDS = 0


def _walk(client, url):
    """Follow `next` links to the end; return every id seen, in order, and the page count."""
    ids, pages = [], 0
    while url:
        body = client.get(url).json()
        ids += [item["id"] for item in body["results"]]
        url, pages = body["next"], pages + 1
    return ids, pages


def test_walking_every_page_returns_each_event_once_in_order(api_client, make_event):
    events = [make_event(starts_in=timedelta(days=d)) for d in (5, 1, 9, 3, 7, 2, 8)]

    ids, pages = _walk(api_client, f"{LIST_URL}?page_size=3")

    assert ids == [e.pk for e in sorted(events, key=lambda e: (e.starts_at, e.pk))]
    assert pages == 3  # 3 + 3 + 1


def test_ties_on_start_time_are_split_by_id(api_client, make_event):
    # Twelve events at the same instant: DRF's CursorPagination positions on starts_at only;
    # here the cursor holds (starts_at, id), so pages split cleanly inside a tie.
    events = [make_event() for _ in range(12)]
    same_time = timezone.now() + timedelta(days=3)
    Event.objects.filter(pk__in=[e.pk for e in events]).update(
        starts_at=same_time, ends_at=same_time + timedelta(hours=2)
    )

    ids, _ = _walk(api_client, f"{LIST_URL}?page_size=5")

    assert ids == sorted(e.pk for e in events)


def test_new_events_dont_shift_pages_youre_reading(api_client, make_event):
    for d in range(1, 7):
        make_event(starts_in=timedelta(days=d * 10))
    first = api_client.get(f"{LIST_URL}?page_size=3").json()

    # Someone publishes an event that sorts onto page 1 while we're reading page 1.
    make_event(starts_in=timedelta(days=1))
    second = api_client.get(first["next"]).json()

    # With OFFSET 3, page 2 would now repeat the last item of page 1.
    first_ids = {item["id"] for item in first["results"]}
    assert not first_ids & {item["id"] for item in second["results"]}


def test_page_size_is_capped(api_client, make_event):
    for _ in range(3):
        make_event()

    assert len(api_client.get(f"{LIST_URL}?page_size=2").json()["results"]) == 2
    assert len(api_client.get(f"{LIST_URL}?page_size=0").json()["results"]) == 1  # at least 1
    assert len(api_client.get(f"{LIST_URL}?page_size=junk").json()["results"]) == 3  # default


def test_response_has_no_count_or_previous(api_client, make_event):
    make_event()

    assert set(api_client.get(LIST_URL).json()) == {"next", "results"}


@pytest.mark.parametrize("cursor", ["garbage", "W10", "WyJub3QtYS1kYXRlIiwgMV0", "!!!"])
def test_bad_cursor_is_400(api_client, cursor):
    response = api_client.get(f"{LIST_URL}?cursor={cursor}")

    assert response.status_code == 400
    assert "cursor" in response.json()


def test_cursor_keeps_filters(api_client, make_event, make_venue):
    pune, mumbai = make_venue(city="Pune"), make_venue(city="Mumbai")
    for d in range(1, 5):
        make_event(venue=pune, starts_in=timedelta(days=d))
        make_event(venue=mumbai, starts_in=timedelta(days=d))

    ids, _ = _walk(api_client, f"{LIST_URL}?city=pune&page_size=3")

    assert set(Event.objects.filter(pk__in=ids).values_list("venue__city", flat=True)) == {"Pune"}
    assert len(ids) == 4


def test_my_bookings_are_newest_first_across_pages(client_for, customer, make_event):
    from apps.bookings import services

    client = client_for(customer)
    booked = [services.book_seat(user=customer, seat_id=s.pk) for s in make_event().seats.all()[:5]]

    ids, pages = _walk(client, f"{reverse('bookings:booking-list')}?page_size=2")

    assert ids == [b.pk for b in reversed(booked)]
    assert pages == 3


def test_mixed_directions_are_refused():
    class Mixed(KeysetPagination):
        ordering = ("starts_at", "-id")

    with pytest.raises(ValueError, match="one direction"):
        Mixed().paginate_queryset(Event.objects.all(), APIRequestFactory().get("/"))
