import smtplib
from datetime import timedelta

import pytest
from django.core import signing
from django.urls import reverse
from django.utils import timezone

from apps.bookings import services as booking_services
from apps.bookings.models import Booking
from apps.notifications import services, tasks
from apps.notifications.models import Ticket
from apps.notifications.pdf import ticket_code, verify_ticket_code
from apps.payments.models import Payment
from apps.payments.services import record_capture

pytestmark = pytest.mark.django_db


@pytest.fixture
def paid_booking(customer, make_event):
    """Confirmed through the real capture path, without running the queued tasks."""
    booking = booking_services.book_seat(user=customer, seat_id=make_event().seats.first().pk)
    Payment.objects.create(
        booking=booking, provider_order_id="order_t", amount_paise=49900, currency="INR"
    )
    record_capture(order_id="order_t", payment_id="pay_t", amount_paise=49900, currency="INR")
    booking.refresh_from_db()
    assert booking.status == Booking.Status.CONFIRMED
    return booking


# --- triggered by a captured payment ---------------------------------------------------------


def test_capture_queues_ticket_and_email_after_commit(
    customer, make_event, mailoutbox, django_capture_on_commit_callbacks
):
    booking = booking_services.book_seat(user=customer, seat_id=make_event().seats.first().pk)
    Payment.objects.create(
        booking=booking, provider_order_id="order_c", amount_paise=49900, currency="INR"
    )

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        record_capture(order_id="order_c", payment_id="pay_c", amount_paise=49900, currency="INR")

    assert len(callbacks) == 1
    assert len(mailoutbox) == 1
    email = mailoutbox[0]
    assert email.to == [customer.email]
    assert "confirmed" in email.body
    (filename, content, mimetype) = email.attachments[0]
    assert (filename, mimetype) == (f"ticket-{booking.pk}.pdf", "application/pdf")
    assert content.startswith(b"%PDF")
    ticket = Ticket.objects.get(booking=booking)
    assert ticket.pdf and ticket.pdf_generated_at and ticket.emailed_at


def test_nothing_is_sent_before_the_transaction_commits(paid_booking, mailoutbox):
    # paid_booking ran inside the test's transaction, which never commits.
    assert mailoutbox == []
    assert not Ticket.objects.exists()


# --- safe to repeat -------------------------------------------------------------------------------


def test_running_the_email_task_twice_sends_one_email(paid_booking, mailoutbox):
    assert tasks.send_booking_confirmation.apply(args=[paid_booking.pk]).get() == "sent"
    assert tasks.send_booking_confirmation.apply(args=[paid_booking.pk]).get() == "already_sent"

    assert len(mailoutbox) == 1


def test_pdf_is_generated_once(paid_booking):
    first = services.ensure_ticket_pdf(paid_booking.pk)
    second = services.ensure_ticket_pdf(paid_booking.pk)

    assert first.pdf.name == second.pdf.name
    assert Ticket.objects.count() == 1


def test_unconfirmed_booking_gets_no_ticket(customer, make_event, mailoutbox):
    pending = booking_services.book_seat(user=customer, seat_id=make_event().seats.first().pk)

    assert tasks.send_booking_confirmation.apply(args=[pending.pk]).get() == "not_confirmed"
    assert not Ticket.objects.exists()
    assert mailoutbox == []


def test_crash_after_sending_means_the_email_is_sent_again(monkeypatch, paid_booking, mailoutbox):
    # The mail server accepted the message, then the worker died before emailed_at was
    # saved. At-least-once: the retry can't know the first send worked, so it sends again.
    real_save = Ticket.save
    crashed = []

    def crash_once(ticket, *args, **kwargs):
        if kwargs.get("update_fields") == ["emailed_at"] and not crashed:
            crashed.append(True)
            raise ConnectionError("worker lost its database connection")
        return real_save(ticket, *args, **kwargs)

    monkeypatch.setattr(Ticket, "save", crash_once)

    with pytest.raises(ConnectionError):
        services.send_confirmation_email(paid_booking.pk)
    assert services.send_confirmation_email(paid_booking.pk) == "sent"

    assert len(mailoutbox) == 2  # the documented duplicate, never a missing email
    assert Ticket.objects.get().emailed_at is not None


# --- retries ---------------------------------------------------------------------


def test_smtp_errors_are_retried_until_it_works(monkeypatch, paid_booking, mailoutbox):
    from django.core.mail import EmailMessage

    real_send = EmailMessage.send
    attempts = []

    def flaky_send(message, *args, **kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise smtplib.SMTPServerDisconnected("connection unexpectedly closed")
        return real_send(message, *args, **kwargs)

    monkeypatch.setattr(EmailMessage, "send", flaky_send)

    result = tasks.send_booking_confirmation.apply(args=[paid_booking.pk])

    assert result.get() == "sent"
    assert len(attempts) == 3
    assert len(mailoutbox) == 1


def test_bugs_are_not_retried(monkeypatch, paid_booking):
    calls = []

    def broken(booking_id):
        calls.append(booking_id)
        raise KeyError("a bug")

    monkeypatch.setattr(services, "send_confirmation_email", broken)

    result = tasks.send_booking_confirmation.apply(args=[paid_booking.pk])

    assert result.failed()
    assert len(calls) == 1  # not in autoretry_for: fails at once, visible in the logs


def test_task_retry_policy():
    for task in (tasks.generate_ticket_pdf, tasks.send_booking_confirmation):
        assert task.retry_backoff is True
        assert task.retry_jitter is True
        assert task.retry_backoff_max == 300
        assert task.max_retries == 8


def test_sweep_sends_confirmations_that_never_went_out(paid_booking, mailoutbox):
    Payment.objects.filter(booking=paid_booking).update(
        captured_at=timezone.now() - timedelta(minutes=20)
    )

    assert tasks.send_missing_confirmations.apply().get() == 1
    assert len(mailoutbox) == 1
    assert tasks.send_missing_confirmations.apply().get() == 0  # done, so not picked again


def test_sweep_leaves_recent_confirmations_to_their_own_tasks(paid_booking):
    assert services.unsent_confirmation_ids(older_than=timedelta(minutes=15)) == []


# --- the ticket ------------------------------------------------------------------


def test_ticket_code_round_trips_and_rejects_forgeries():
    code = ticket_code(42)

    assert verify_ticket_code(code) == 42
    forged = code.replace(code.split(":")[0], signing.dumps({"booking": 43}).split(":")[0])
    with pytest.raises(signing.BadSignature):
        verify_ticket_code(forged)
    with pytest.raises(signing.BadSignature):
        verify_ticket_code(signing.dumps({"booking": 42}))  # signed for another purpose


def test_owner_downloads_the_pdf(client_for, customer, make_user, paid_booking):
    services.ensure_ticket_pdf(paid_booking.pk)
    url = reverse("bookings:booking-ticket", kwargs={"pk": paid_booking.pk})

    response = client_for(customer).get(url)

    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert b"".join(response.streaming_content).startswith(b"%PDF")
    assert client_for(make_user()).get(url).status_code == 404


def test_ticket_not_ready_is_404(client_for, customer, paid_booking):
    url = reverse("bookings:booking-ticket", kwargs={"pk": paid_booking.pk})

    assert client_for(customer).get(url).status_code == 404
