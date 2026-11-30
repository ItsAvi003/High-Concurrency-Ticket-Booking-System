"""check_integrity gates a load test or a deploy, so it must catch each kind of corruption."""

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.bookings import services as booking_services
from apps.bookings.models import Booking
from apps.events.models import Seat
from apps.payments.models import Payment
from apps.payments.services import record_capture

pytestmark = pytest.mark.django_db


@pytest.fixture
def paid(customer, make_event):
    booking = booking_services.book_seat(user=customer, seat_id=make_event().seats.first().pk)
    Payment.objects.create(
        booking=booking, provider_order_id="order_ok", amount_paise=49900, currency="INR"
    )
    record_capture(order_id="order_ok", payment_id="pay_ok", amount_paise=49900, currency="INR")
    booking.refresh_from_db()
    return booking


def test_consistent_data_passes(paid, capsys):
    call_command("check_integrity")

    output = capsys.readouterr().out
    assert "FAIL" not in output
    assert "1 confirmed" in output


@pytest.mark.parametrize(
    ("corrupt", "expected"),
    [
        (
            lambda b: Seat.objects.filter(pk=b.seat_id).update(status=Seat.Status.AVAILABLE),
            "confirmed bookings whose seat isn't booked: 1",
        ),
        (
            lambda b: Payment.objects.filter(booking=b).update(status=Payment.Status.FAILED),
            "confirmed bookings without a captured payment: 1",
        ),
        (
            lambda b: Booking.objects.filter(pk=b.pk).update(status=Booking.Status.CANCELLED),
            "booked seats without a confirmed booking: 1",
        ),
    ],
)
def test_each_kind_of_corruption_fails(paid, capsys, corrupt, expected):
    corrupt(paid)

    with pytest.raises(CommandError, match="integrity violation"):
        call_command("check_integrity")

    assert f"FAIL {expected}" in capsys.readouterr().out


def test_detects_a_user_over_the_ticket_limit(settings, customer, make_event, capsys):
    event = make_event()
    for seat in event.seats.all()[:3]:
        booking_services.book_seat(user=customer, seat_id=seat.pk)
    settings.BOOKING_MAX_TICKETS_PER_EVENT = 2  # the limit was lowered after they booked

    with pytest.raises(CommandError):
        call_command("check_integrity")

    assert "FAIL users over the per-event ticket limit: 1" in capsys.readouterr().out
