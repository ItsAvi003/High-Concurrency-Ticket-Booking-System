import time
from datetime import timedelta

import pytest
from django.db import transaction
from django.urls import reverse

from apps.bookings import services as booking_services
from apps.events import cache

pytestmark = pytest.mark.django_db

LIST_URL = reverse("events:event-list")


def detail_url(event):
    return reverse("events:event-detail", kwargs={"pk": event.pk})


def test_second_request_is_served_from_cache(api_client, make_event):
    make_event()

    first = api_client.get(LIST_URL)
    second = api_client.get(LIST_URL)

    assert (first["X-Cache"], second["X-Cache"]) == ("MISS", "HIT")
    assert first.json() == second.json()


def test_a_cache_hit_runs_no_sql(api_client, make_event, django_assert_num_queries):
    make_event()
    api_client.get(LIST_URL)

    with django_assert_num_queries(0):
        assert api_client.get(LIST_URL)["X-Cache"] == "HIT"


def test_each_query_string_is_cached_separately(api_client, make_event, make_venue):
    make_event(venue=make_venue(city="Pune"))
    make_event(venue=make_venue(city="Mumbai"))

    pune = api_client.get(f"{LIST_URL}?city=pune").json()["results"]
    mumbai = api_client.get(f"{LIST_URL}?city=mumbai").json()["results"]

    assert [e["venue"]["city"] for e in pune] == ["Pune"]
    assert [e["venue"]["city"] for e in mumbai] == ["Mumbai"]


def test_editing_an_event_invalidates_at_once(
    client_for, organizer, api_client, make_event, django_capture_on_commit_callbacks
):
    event = make_event(organizer=organizer)
    api_client.get(LIST_URL)  # cached with the old title

    with django_capture_on_commit_callbacks(execute=True):
        client_for(organizer).patch(
            reverse("events:organizer-event-detail", kwargs={"pk": event.pk}), {"title": "Moved"}
        )

    response = api_client.get(LIST_URL)
    assert response["X-Cache"] == "MISS"
    assert response.json()["results"][0]["title"] == "Moved"


def test_new_published_event_appears_at_once(
    api_client, make_event, django_capture_on_commit_callbacks
):
    api_client.get(LIST_URL)

    with django_capture_on_commit_callbacks(execute=True):
        event = make_event(status="draft")
        event.status = "published"
        event.save()

    assert [e["id"] for e in api_client.get(LIST_URL).json()["results"]] == [event.pk]


def test_editing_a_venue_invalidates(api_client, make_event, django_capture_on_commit_callbacks):
    event = make_event()
    api_client.get(detail_url(event))

    with django_capture_on_commit_callbacks(execute=True):
        event.venue.name = "Renamed Arena"
        event.venue.save()

    assert api_client.get(detail_url(event)).json()["venue"]["name"] == "Renamed Arena"


def test_invalidation_waits_for_commit(api_client, make_event):
    event = make_event()
    api_client.get(LIST_URL)

    with transaction.atomic():
        event.title = "Not committed yet"
        event.save()
        # Still the old version: invalidating now would let a concurrent request re-cache
        # the old row for the whole TTL.
        assert api_client.get(LIST_URL)["X-Cache"] == "HIT"


def test_bookings_dont_invalidate_seat_counts_are_briefly_stale(
    settings, api_client, customer, make_event
):
    settings.EVENT_LISTING_CACHE_SECONDS = 1
    event = make_event()
    assert api_client.get(detail_url(event)).json()["available_seats"] == 12

    booking_services.book_seat(user=customer, seat_id=event.seats.first().pk)

    stale = api_client.get(detail_url(event))
    assert (stale["X-Cache"], stale.json()["available_seats"]) == ("HIT", 12)  # by design
    time.sleep(1.1)
    fresh = api_client.get(detail_url(event))
    assert (fresh["X-Cache"], fresh.json()["available_seats"]) == ("MISS", 11)


def test_errors_are_not_cached(api_client, make_event):
    event = make_event(status="draft")

    assert api_client.get(detail_url(event)).status_code == 404
    assert api_client.get(f"{LIST_URL}?starts_after=nope").status_code == 400
    assert api_client.get(detail_url(event)).status_code == 404  # still not found, not "HIT"


def test_redis_down_means_no_cache_not_an_error(settings, api_client, make_event):
    make_event()
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
        }
    }

    response = api_client.get(LIST_URL)

    assert response.status_code == 200
    assert response["X-Cache"] == "BYPASS"
    assert len(response.json()["results"]) == 1


def test_ttl_zero_turns_the_cache_off(settings, api_client, make_event):
    settings.EVENT_LISTING_CACHE_SECONDS = 0
    make_event()

    assert {api_client.get(LIST_URL)["X-Cache"] for _ in range(2)} == {"BYPASS"}


def test_seat_map_is_never_cached(api_client, make_event):
    event = make_event()
    url = reverse("events:event-seats", kwargs={"pk": event.pk})

    assert "X-Cache" not in api_client.get(url)


def test_version_bump_tolerates_redis_down(settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
        }
    }

    cache.bump_listing_version()  # logs a warning; must not raise


def test_events_starting_soon_leave_the_list_within_the_ttl(settings, api_client, make_event):
    # An event that starts drops out of "upcoming" when the cached copy expires, not at once.
    settings.EVENT_LISTING_CACHE_SECONDS = 1
    make_event(starts_in=timedelta(seconds=1))
    assert len(api_client.get(LIST_URL).json()["results"]) == 1

    time.sleep(1.2)

    assert api_client.get(LIST_URL).json()["results"] == []
