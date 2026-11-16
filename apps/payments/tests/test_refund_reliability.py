import pickle
from datetime import timedelta

import pytest
import responses as responses_lib
from django.utils import timezone

from apps.payments import gateway, tasks
from apps.payments.gateway import PaymentGatewayError
from apps.payments.models import Payment
from apps.payments.services import record_refund_processed

pytestmark = pytest.mark.django_db

REFUND_URL = f"{gateway.API_BASE}/payments/pay_1/refund"


@pytest.fixture
def owed(payment):
    Payment.objects.filter(pk=payment.pk).update(
        status=Payment.Status.REFUND_PENDING, provider_payment_id="pay_1"
    )
    payment.refresh_from_db()
    return payment


def _refund_calls(mock):
    return [c for c in mock.calls if c.request.url == REFUND_URL]


def test_gateway_error_survives_pickling_with_its_retry_flag():
    # Celery pickles the exception when it schedules a retry.
    error = pickle.loads(pickle.dumps(PaymentGatewayError("razorpay 503", retryable=True)))

    assert (str(error), error.retryable) == ("razorpay 503", True)


@pytest.mark.parametrize(
    ("status", "retryable"), [(500, True), (503, True), (429, True), (400, False), (404, False)]
)
def test_which_razorpay_errors_are_worth_retrying(razorpay, status, retryable):
    razorpay.add(responses_lib.POST, REFUND_URL, status=status, json={})

    with pytest.raises(PaymentGatewayError) as error:
        gateway.RazorpayGateway("k", "s").refund(payment_id="pay_1", amount_paise=100)

    assert error.value.retryable is retryable


def test_temporary_failure_then_success(razorpay, owed):
    razorpay.add(responses_lib.POST, REFUND_URL, status=503, json={})
    razorpay.add(responses_lib.POST, REFUND_URL, status=503, json={})
    razorpay.add(responses_lib.POST, REFUND_URL, json={"id": "rfnd_ok"})

    assert tasks.refund_payment.apply(args=[owed.pk]).get() == "refunded"

    owed.refresh_from_db()
    assert (owed.status, owed.provider_refund_id) == ("refunded", "rfnd_ok")
    assert len(_refund_calls(razorpay)) == 3


def test_permanent_failure_stops_and_flags_for_a_person(razorpay, owed):
    razorpay.add(
        responses_lib.POST, REFUND_URL, status=400, json={"error": {"code": "BAD_REQUEST_ERROR"}}
    )

    assert tasks.refund_payment.apply(args=[owed.pk]).get() == "refund_failed"

    owed.refresh_from_db()
    assert owed.status == Payment.Status.REFUND_FAILED
    assert "400" in owed.failure_reason
    assert len(_refund_calls(razorpay)) == 1  # retrying a 400 would fail forever


def test_refund_made_by_hand_after_a_failure_is_recorded(owed):
    Payment.objects.filter(pk=owed.pk).update(status=Payment.Status.REFUND_FAILED)

    # Someone refunded it from the Razorpay dashboard; the webhook reports it.
    assert record_refund_processed(payment_id="pay_1", refund_id="rfnd_manual") == "refunded"


def test_backoff_grows_and_is_capped():
    for retries in range(12):
        delay = tasks.backoff_seconds(retries)
        assert 0 <= delay <= min(2**retries, 300)


def test_stuck_refunds_are_requeued(razorpay, owed):
    razorpay.add(responses_lib.POST, REFUND_URL, json={"id": "rfnd_late"})
    Payment.objects.filter(pk=owed.pk).update(updated_at=timezone.now() - timedelta(minutes=30))

    assert tasks.retry_stuck_refunds.apply().get() == 1

    owed.refresh_from_db()
    assert owed.status == "refunded"


def test_recently_owed_refunds_are_left_to_their_own_task(owed):
    assert tasks.retry_stuck_refunds.apply().get() == 0
