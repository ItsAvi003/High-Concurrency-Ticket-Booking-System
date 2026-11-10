from datetime import timedelta
from decimal import Decimal

import pytest
import responses as responses_lib
from django.urls import reverse
from django.utils import timezone

from apps.bookings.models import Booking
from apps.payments.models import Payment
from apps.payments.services import to_paise

from .conftest import ORDERS_URL

pytestmark = pytest.mark.django_db

URL = reverse("payments:payment-create")


@pytest.mark.parametrize(
    ("rupees", "paise"),
    [("499.00", 49900), ("0.10", 10), ("1234.56", 123456), ("1", 100)],
)
def test_to_paise_is_exact(rupees, paise):
    assert to_paise(Decimal(rupees)) == paise


def test_creates_a_razorpay_order_for_the_booking(client_for, customer, hold, razorpay):
    response = client_for(customer).post(URL, {"booking": hold.pk})

    assert response.status_code == 201, response.json()
    body = response.json()
    assert body["provider_order_id"] == "order_test123"
    assert (body["amount_paise"], body["currency"], body["status"]) == (49900, "INR", "created")
    assert body["key_id"] == "rzp_test_unittest"
    assert Payment.objects.get(booking=hold).amount_paise == 49900


def test_second_request_returns_the_same_order_without_calling_razorpay(
    client_for, customer, hold, razorpay
):
    client = client_for(customer)
    first = client.post(URL, {"booking": hold.pk})

    second = client.post(URL, {"booking": hold.pk})

    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]
    assert len(razorpay.calls) == 1  # one order at Razorpay, however many clicks


def test_cannot_pay_for_someone_elses_booking(client_for, make_user, hold, razorpay):
    response = client_for(make_user()).post(URL, {"booking": hold.pk})

    assert response.status_code == 404
    assert len(razorpay.calls) == 0


def test_anonymous_cannot_start_a_payment(api_client, hold):
    assert api_client.post(URL, {"booking": hold.pk}).status_code == 401


@pytest.mark.parametrize(
    "change",
    [
        {"hold_expires_at": timezone.now() - timedelta(seconds=1)},
        {"status": Booking.Status.CANCELLED},
        {"status": Booking.Status.EXPIRED},
        {"status": Booking.Status.CONFIRMED},
    ],
    ids=["hold-ran-out", "cancelled", "expired", "already-confirmed"],
)
def test_booking_must_be_a_live_hold(client_for, customer, hold, razorpay, change):
    Booking.objects.filter(pk=hold.pk).update(**change)

    response = client_for(customer).post(URL, {"booking": hold.pk})

    assert response.status_code == 409
    assert len(razorpay.calls) == 0


def test_razorpay_failure_is_502_and_saves_nothing(client_for, customer, hold, razorpay):
    razorpay.replace(responses_lib.POST, ORDERS_URL, status=500, json={"error": {}})

    response = client_for(customer).post(URL, {"booking": hold.pk})

    assert response.status_code == 502
    assert not Payment.objects.exists()


def test_amount_below_razorpays_minimum_is_400(client_for, customer, hold, razorpay):
    Booking.objects.filter(pk=hold.pk).update(amount=Decimal("0.50"))

    assert client_for(customer).post(URL, {"booking": hold.pk}).status_code == 400


def test_payment_detail_is_only_visible_to_its_owner(client_for, customer, make_user, payment):
    url = reverse("payments:payment-detail", kwargs={"pk": payment.pk})

    assert client_for(customer).get(url).status_code == 200
    assert client_for(make_user()).get(url).status_code == 404
