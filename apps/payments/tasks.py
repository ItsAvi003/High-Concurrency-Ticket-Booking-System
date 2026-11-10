from celery import shared_task

from apps.payments import services


@shared_task(name="apps.payments.tasks.refund_payment")
def refund_payment(payment_pk: int) -> str:
    """
    Give money back for a payment that couldn't become a booking. Safe to run twice: the
    service locks the payment and does nothing unless it's still REFUND_PENDING.
    If Razorpay fails, the task fails and the payment stays REFUND_PENDING. Automatic retries
    with backoff are added in Phase 6.
    """
    return services.issue_refund(payment_pk).status
