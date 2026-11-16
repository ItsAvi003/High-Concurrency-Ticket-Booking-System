import logging
from datetime import timedelta

from celery import shared_task
from celery.utils.time import get_exponential_backoff_interval

from apps.payments import services
from apps.payments.gateway import PaymentGatewayError

logger = logging.getLogger(__name__)

# Waits of up to 1+2+4+...+128 seconds: at most about 4 minutes of retrying. A longer outage
# is the sweep's job.
REFUND_MAX_RETRIES = 8
STUCK_REFUND_AGE = timedelta(minutes=10)


def backoff_seconds(retries: int) -> int:
    """
    Exponential backoff with full jitter: a random wait between 0 and 2**retries seconds,
    capped at 5 minutes. The randomness stops every failed task retrying at the same moment
    and hitting the recovering service all together (a "thundering herd").
    """
    return get_exponential_backoff_interval(
        factor=1, retries=retries, maximum=300, full_jitter=True
    )


@shared_task(bind=True, name="apps.payments.tasks.refund_payment", max_retries=REFUND_MAX_RETRIES)
def refund_payment(self, payment_pk: int) -> str:
    """
    Give money back for a payment that couldn't become a booking.

    Safe to run more than once (a retry, a redelivery after a crash, the sweep): the service
    locks the payment and only acts while it's REFUND_PENDING.
    """
    try:
        return services.issue_refund(payment_pk).status
    except PaymentGatewayError as exc:
        if not exc.retryable:
            return services.mark_refund_failed(payment_pk, str(exc)).status
        logger.warning(
            "refund attempt failed, will retry",
            extra={"payment_id": payment_pk, "attempt": self.request.retries + 1},
        )
        # Raises Retry, which puts a copy of this task back on the queue with a delay. After
        # max_retries it raises the original error instead, and the payment stays
        # REFUND_PENDING for retry_stuck_refunds to find.
        raise self.retry(exc=exc, countdown=backoff_seconds(self.request.retries)) from exc


@shared_task(name="apps.payments.tasks.retry_stuck_refunds")
def retry_stuck_refunds() -> int:
    """
    Beat, every 15 minutes: requeue refunds nobody is working on. Covers a task that ran out
    of retries during a long outage, and a task that was never queued at all (the broker was
    down at commit time, so on_commit's delay() failed).
    """
    payment_ids = services.stuck_refund_ids(older_than=STUCK_REFUND_AGE)
    for payment_pk in payment_ids:
        refund_payment.delay(payment_pk)
    return len(payment_ids)
