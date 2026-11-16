from django.db import models

from apps.bookings.models import Booking


class Ticket(models.Model):
    """
    What was produced for a confirmed booking. The two timestamps are what make the tasks
    safe to repeat: each step checks its own and skips if it's already done.
    """

    booking = models.OneToOneField(Booking, on_delete=models.PROTECT, related_name="ticket")
    pdf = models.FileField(upload_to="tickets/%Y/%m/", blank=True)
    pdf_generated_at = models.DateTimeField(null=True, blank=True)
    emailed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Ticket for booking {self.booking_id}"
