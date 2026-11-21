"""
Booking: one user holding one seat.

A PENDING booking is a hold: it owns the seat until hold_expires_at unless it is paid for.
This row, not Redis, is what decides whether a seat is held (see apps/bookings/holds.py).
"""

from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.models import TimeStampedModel
from apps.events.models import Seat


def default_hold_expiry():
    return timezone.now() + timedelta(seconds=settings.BOOKING_HOLD_SECONDS)


class Booking(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending payment"  # payment flow arrives in Phase 5
        CONFIRMED = "confirmed", "Confirmed"
        CANCELLED = "cancelled", "Cancelled"  # the user gave the seat back
        EXPIRED = "expired", "Expired"  # the hold ran out unpaid

    # Statuses that occupy the seat. Cancelled and expired bookings free it for someone else.
    ACTIVE_STATUSES = (Status.PENDING, Status.CONFIRMED)

    # PROTECT on both: bookings are financial records and must never disappear because
    # a user, seat or (via seat CASCADE) event was deleted.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="bookings"
    )
    seat = models.ForeignKey(Seat, on_delete=models.PROTECT, related_name="bookings")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    # Copied from seat.price at booking time, so later price changes don't rewrite history.
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    # Only meaningful while PENDING.
    hold_expires_at = models.DateTimeField(default=default_hold_expiry)

    class Meta:
        constraints = [
            # Partial unique index: at most one *active* booking per seat.
            # SQL: CREATE UNIQUE INDEX ... ON bookings_booking (seat_id)
            #      WHERE status IN ('pending', 'confirmed')
            # Cancelled and expired bookings are outside the index, so a seat can be
            # re-booked. This is the last line of defence against double-selling a seat,
            # even if the application-level locking had a bug.
            models.UniqueConstraint(
                fields=["seat"],
                condition=Q(status__in=["pending", "confirmed"]),
                name="booking_one_active_per_seat",
            ),
            models.CheckConstraint(condition=Q(amount__gte=0), name="booking_amount_non_negative"),
        ]
        indexes = [
            # The hold sweeper, every minute: WHERE status = 'pending' AND
            # hold_expires_at <= now() ORDER BY hold_expires_at. Partial: only pending
            # bookings are in it, a small slice of a table that keeps growing with paid,
            # cancelled and expired ones.
            models.Index(
                fields=["hold_expires_at"],
                condition=Q(status="pending"),
                name="booking_pending_expiry_idx",
            ),
        ]

    def __str__(self):
        return f"Booking {self.pk} ({self.status})"

    @property
    def hold_expired(self) -> bool:
        return self.status == self.Status.PENDING and self.hold_expires_at <= timezone.now()
