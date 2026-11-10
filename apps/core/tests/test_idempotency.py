"""Idempotency-Key header, exercised through POST /bookings/ (a real decorated endpoint)."""

from collections import Counter
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.bookings.concurrency import run_in_parallel
from apps.bookings.models import Booking
from apps.core.idempotency import RequestInProgress, purge_expired_keys
from apps.core.models import IdempotencyKey

URL = reverse("bookings:booking-list")
KEY = "3f2a9c1e-7b4d-4e8a-9c0f-1a2b3c4d5e6f"


@pytest.fixture
def seats(make_event):
    return list(make_event().seats.order_by("row_number", "number")[:3])


def _post(client, seat, key=KEY):
    return client.post(URL, {"seat": seat.pk}, headers={"Idempotency-Key": key})


@pytest.mark.django_db
def test_retry_with_the_same_key_replays_the_first_response(client_for, customer, seats):
    client = client_for(customer)
    first = _post(client, seats[0])

    retry = _post(client, seats[0])

    assert (first.status_code, retry.status_code) == (201, 201)
    assert retry.json() == first.json()
    assert retry["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in first
    assert Booking.objects.count() == 1


@pytest.mark.django_db
def test_an_error_is_replayed_too(client_for, customer, make_user, seats):
    _post(client_for(make_user()), seats[0], key="someone-elses-key")  # takes the seat
    client = client_for(customer)

    first = _post(client, seats[0])
    seats[0].bookings.update(status=Booking.Status.CANCELLED)  # seat is free again...
    retry = _post(client, seats[0])

    # ...but a retry gets the original answer: a key stands for one decision.
    assert (first.status_code, retry.status_code) == (409, 409)
    assert retry["Idempotent-Replayed"] == "true"


@pytest.mark.django_db
def test_same_key_with_a_different_body_is_rejected(client_for, customer, seats):
    client = client_for(customer)
    _post(client, seats[0])

    response = _post(client, seats[1])

    assert response.status_code == 422
    assert Booking.objects.count() == 1


@pytest.mark.django_db
def test_keys_belong_to_one_user(client_for, make_user, seats):
    alice, bob = client_for(make_user()), client_for(make_user())

    assert _post(alice, seats[0]).status_code == 201
    # Bob happens to use the same key for his own request: it must not replay Alice's.
    assert _post(bob, seats[1]).status_code == 201
    assert Booking.objects.count() == 2


@pytest.mark.django_db
def test_without_a_key_nothing_changes(client_for, customer, seats):
    client = client_for(customer)

    assert client.post(URL, {"seat": seats[0].pk}).status_code == 201
    assert client.post(URL, {"seat": seats[1].pk}).status_code == 201
    assert not IdempotencyKey.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("bad_key", ["short", "has spaces in it", "x" * 256, "semi;colon-key"])
def test_malformed_keys_are_rejected(client_for, customer, seats, bad_key):
    assert _post(client_for(customer), seats[0], key=bad_key).status_code == 400


@pytest.mark.django_db
def test_in_progress_key_gets_409(client_for, customer, seats):
    client = client_for(customer)
    _post(client, seats[0])
    # Make it look like the first request is still running.
    IdempotencyKey.objects.update(completed_at=None, locked_at=timezone.now())

    response = _post(client, seats[0])

    # The idempotency layer must answer, without running the view. A 409 from the view
    # ("seat unavailable") would also be a 409, so check which one it is.
    assert response.status_code == 409
    assert response.json()["detail"] == RequestInProgress.default_detail
    assert Booking.objects.count() == 1


@pytest.mark.django_db
def test_stuck_key_is_taken_over_and_the_database_prevents_a_duplicate(
    settings, client_for, customer, seats
):
    # The first request booked the seat, then crashed before storing its response.
    client = client_for(customer)
    _post(client, seats[0])
    stale = timezone.now() - timedelta(seconds=settings.IDEMPOTENCY_STALE_SECONDS + 1)
    IdempotencyKey.objects.update(completed_at=None, locked_at=stale)

    retry = _post(client, seats[0])

    # The retry runs the view again; the seat is already held, so it can't book twice.
    assert retry.status_code == 409
    assert Booking.objects.count() == 1


@pytest.mark.django_db
def test_server_errors_are_not_stored(monkeypatch, client_for, customer, seats):
    from apps.bookings import services

    def explode(**kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr(services, "_book_with_configured_strategy", explode)
    client = client_for(customer)
    with pytest.raises(RuntimeError):
        _post(client, seats[0])
    assert not IdempotencyKey.objects.exists()  # the key is free for a retry

    monkeypatch.undo()
    assert _post(client, seats[0]).status_code == 201


@pytest.mark.django_db
def test_purge_removes_only_old_keys(client_for, customer, seats):
    client = client_for(customer)
    _post(client, seats[0], key="old-key-0001")
    _post(client, seats[1], key="new-key-0001")
    IdempotencyKey.objects.filter(key="old-key-0001").update(
        created_at=timezone.now() - timedelta(hours=25)
    )

    assert purge_expired_keys() == 1
    assert list(IdempotencyKey.objects.values_list("key", flat=True)) == ["new-key-0001"]


@pytest.mark.django_db(transaction=True)
def test_double_click_with_the_same_key_books_once(client_for, customer, make_event):
    seat = make_event().seats.first()
    client = client_for(customer)

    outcomes = run_in_parallel(lambda: _post(client, seat), [()] * 10)

    assert [o.error for o in outcomes if o.error] == []
    statuses = Counter(o.value.status_code for o in outcomes)
    print(f"\n10 simultaneous requests, one key -> {dict(statuses)}")
    # One did the work; the rest were told it's in progress, or got its result replayed.
    assert statuses[201] >= 1
    assert set(statuses) <= {201, 409}
    # Every 409 must come from the idempotency layer. "Seat unavailable" would mean a
    # duplicate ran the booking logic and only the database stopped it.
    conflicts = {o.value.json()["detail"] for o in outcomes if o.value.status_code == 409}
    assert conflicts <= {RequestInProgress.default_detail}
    booking_ids = {o.value.json()["id"] for o in outcomes if o.value.status_code == 201}
    assert len(booking_ids) == 1
    assert Booking.objects.count() == 1
