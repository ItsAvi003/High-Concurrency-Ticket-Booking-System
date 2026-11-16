"""
Payment: one Razorpay order for one booking, and what happened to the money.

    CREATED         -> CAPTURED        money arrived, booking confirmed, seat booked
    CREATED         -> FAILED          an attempt failed; the order can be paid again
    FAILED          -> CAPTURED        a later attempt on the same order succeeded
    CREATED, FAILED -> REFUND_PENDING  money arrived but the seat can't be given
                                       (hold lost, booking cancelled, wrong amount)
    REFUND_PENDING  -> REFUNDED        Razorpay accepted the refund
    REFUND_PENDING  -> REFUND_FAILED   Razorpay rejected it for good: a person must act
    REFUND_FAILED   -> REFUND_PENDING  that person retries it (or REFUNDED, if a webhook
                                       reports a refund made from the dashboard)

WebhookEvent: every webhook we accepted, keyed by Razorpay's event id. The unique key is
what makes processing a webhook exactly-once.
"""

from django.db import models
from django.db.models import Q

from apps.bookings.models import Booking
from apps.core.models import TimeStampedModel


class InvalidPaymentTransition(Exception):
    """A bug: the services check for no-op repeats before changing status."""


class Payment(TimeStampedModel):
    class Status(models.TextChoices):
        CREATED = "created", "Created"  # order exists at Razorpay; nothing paid yet
        FAILED = "failed", "Failed"  # an attempt failed; the order can still be paid
        CAPTURED = "captured", "Captured"  # money taken, booking confirmed
        REFUND_PENDING = "refund_pending", "Refund pending"  # money taken, must go back
        REFUNDED = "refunded", "Refunded"  # Razorpay accepted the refund
        REFUND_FAILED = "refund_failed", "Refund failed"  # rejected for good: needs a person

    ALLOWED_TRANSITIONS = {
        Status.CREATED: {Status.CAPTURED, Status.FAILED, Status.REFUND_PENDING},
        Status.FAILED: {Status.CAPTURED, Status.FAILED, Status.REFUND_PENDING},
        Status.CAPTURED: set(),  # refunding a confirmed booking isn't supported yet
        Status.REFUND_PENDING: {Status.REFUNDED, Status.REFUND_FAILED},
        Status.REFUND_FAILED: {Status.REFUND_PENDING, Status.REFUNDED},
        Status.REFUNDED: set(),
    }
    # Money has arrived. Anything that happens afterwards must not change the outcome.
    MONEY_RECEIVED = (
        Status.CAPTURED,
        Status.REFUND_PENDING,
        Status.REFUND_FAILED,
        Status.REFUNDED,
    )

    # One order per booking: a double-click on "pay" can't create a second order to pay.
    booking = models.OneToOneField(Booking, on_delete=models.PROTECT, related_name="payment")
    provider_order_id = models.CharField(max_length=64, unique=True)
    provider_payment_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    provider_refund_id = models.CharField(max_length=64, blank=True)
    # Integer paise, as Razorpay's API uses: no rounding questions anywhere.
    amount_paise = models.PositiveIntegerField()
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.CREATED)
    failure_reason = models.CharField(max_length=255, blank=True)
    captured_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount_paise__gt=0), name="payment_amount_positive"),
        ]

    def __str__(self):
        return f"{self.provider_order_id} ({self.status})"

    def transition_to(self, new_status: str) -> None:
        if new_status not in self.ALLOWED_TRANSITIONS[self.status]:
            raise InvalidPaymentTransition(f"{self.status} -> {new_status} for payment {self.pk}")
        self.status = new_status


class WebhookEvent(models.Model):
    provider_event_id = models.CharField(max_length=100, unique=True)
    event_type = models.CharField(max_length=100)
    payload = models.JSONField()
    outcome = models.CharField(max_length=50, blank=True)  # what processing decided
    received_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.event_type} {self.provider_event_id}"
