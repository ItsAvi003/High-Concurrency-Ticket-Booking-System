"""
After a booking is paid: make its PDF ticket, then email it.

Each step may run more than once (a retry, a redelivery after a worker crash, the sweep),
so each one checks whether it's already done, under a row lock:

    ensure_ticket_pdf        exactly once in effect: the file is saved and the row updated in
                             one transaction, or neither happens
    send_confirmation_email  AT LEAST once: if the worker dies after the mail server accepted
                             the message but before emailed_at is saved, the retry sends it
                             again. Nothing can make "send to another system" and "record it
                             here" one atomic step; a duplicate email is the better failure
                             than a missing one.
"""

import logging
from datetime import timedelta

from celery import chain
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.mail import EmailMessage
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from apps.bookings.models import Booking
from apps.notifications.models import Ticket
from apps.notifications.pdf import render_ticket_pdf

logger = logging.getLogger(__name__)


def queue_confirmation(booking_id: int) -> None:
    """
    Two tasks in a chain: the email waits for the PDF, and each retries on its own, so an
    email outage doesn't make us regenerate PDFs. Call it from transaction.on_commit.
    """
    from apps.notifications import tasks  # tasks imports this module

    chain(
        tasks.generate_ticket_pdf.si(booking_id), tasks.send_booking_confirmation.si(booking_id)
    ).delay()


def _confirmed_booking(booking_id: int) -> Booking | None:
    booking = (
        Booking.objects.select_related("user", "seat__event__venue").filter(pk=booking_id).first()
    )
    if booking is None or booking.status != Booking.Status.CONFIRMED:
        # Never produce a ticket for an unpaid booking, whatever queued the task.
        logger.warning(
            "ticket requested for an unconfirmed booking", extra={"booking_id": booking_id}
        )
        return None
    return booking


def ensure_ticket_pdf(booking_id: int) -> Ticket | None:
    booking = _confirmed_booking(booking_id)
    if booking is None:
        return None
    ticket, _ = Ticket.objects.get_or_create(booking=booking)
    if ticket.pdf:
        return ticket

    content = render_ticket_pdf(booking)  # outside the lock: CPU work, no shared state
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if ticket.pdf:
            return ticket  # a parallel run finished first; keep its file
        ticket.pdf.save(f"ticket-{booking.pk}.pdf", ContentFile(content), save=False)
        ticket.pdf_generated_at = timezone.now()
        ticket.save(update_fields=["pdf", "pdf_generated_at"])
    logger.info("ticket generated", extra={"booking_id": booking.pk})
    return ticket


def send_confirmation_email(booking_id: int) -> str:
    ticket = ensure_ticket_pdf(booking_id)  # normally done already by the chain's first step
    if ticket is None:
        return "not_confirmed"

    with transaction.atomic():
        # The lock means two runs of this task can't both pass the check and both send.
        # It's held during the SMTP call, which is bounded by EMAIL_TIMEOUT.
        ticket = (
            Ticket.objects.select_for_update()
            .select_related("booking__user", "booking__seat__event__venue")
            .get(pk=ticket.pk)
        )
        if ticket.emailed_at is not None:
            return "already_sent"

        booking = ticket.booking
        message = EmailMessage(
            subject=f"Your ticket for {booking.seat.event.title}",
            body=render_to_string("notifications/booking_confirmed.txt", {"booking": booking}),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[booking.user.email],
        )
        with ticket.pdf.open("rb") as pdf:
            message.attach(f"ticket-{booking.pk}.pdf", pdf.read(), "application/pdf")
        message.send()  # raises on failure, rolling back, so emailed_at stays empty

        ticket.emailed_at = timezone.now()
        ticket.save(update_fields=["emailed_at"])
    logger.info("confirmation email sent", extra={"booking_id": booking.pk})
    return "sent"


def unsent_confirmation_ids(*, older_than: timedelta) -> list[int]:
    """Confirmed a while ago, never emailed: the chain was lost, or ran out of retries."""
    cutoff = timezone.now() - older_than
    return list(
        Booking.objects.filter(status=Booking.Status.CONFIRMED, payment__captured_at__lt=cutoff)
        .exclude(ticket__emailed_at__isnull=False)
        .order_by("payment__captured_at")
        .values_list("pk", flat=True)[:100]
    )
