import pytest
import responses as responses_lib

from apps.bookings import services as booking_services
from apps.payments.gateway import API_BASE
from apps.payments.models import Payment

ORDERS_URL = f"{API_BASE}/orders"


@pytest.fixture
def razorpay():
    """
    Intercepts every HTTP call made through `requests`. A test fails if code calls a URL
    that wasn't registered, so nothing ever reaches the real Razorpay.
    """
    with responses_lib.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(
            responses_lib.POST,
            ORDERS_URL,
            json={"id": "order_test123", "entity": "order", "status": "created"},
        )
        yield mock


@pytest.fixture
def hold(customer, make_event):
    """A pending booking: `customer` holds the first seat of a new event (price 499.00)."""
    seat = make_event().seats.first()
    return booking_services.book_seat(user=customer, seat_id=seat.pk)


@pytest.fixture
def payment(hold):
    """A payment in CREATED state for `hold`, without calling Razorpay."""
    return Payment.objects.create(
        booking=hold, provider_order_id="order_test123", amount_paise=49900, currency="INR"
    )
