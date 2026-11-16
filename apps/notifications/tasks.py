"""
Retry policy for both steps: exponential backoff with jitter (1s, 2s, 4s ... capped at 5
minutes, each randomised), at most 8 retries. Only errors that might go away are retried:
for SMTP that's SMTPException and OSError (refused connections, timeouts, DNS). A bug like a
KeyError fails at once instead of being retried 8 times.

Crash safety comes from settings, applied to every task (config/settings/base.py):
CELERY_TASK_ACKS_LATE, CELERY_TASK_REJECT_ON_WORKER_LOST and prefetch 1.
"""

import smtplib
from datetime import timedelta

from celery import shared_task

from apps.notifications import services

RETRY_POLICY = {
    "retry_backoff": True,
    "retry_backoff_max": 300,
    "retry_jitter": True,
    "max_retries": 8,
}
CONFIRMATION_SWEEP_AGE = timedelta(minutes=15)


@shared_task(
    name="apps.notifications.tasks.generate_ticket_pdf",
    autoretry_for=(OSError,),  # storage write failed (disk full, network filesystem)
    **RETRY_POLICY,
)
def generate_ticket_pdf(booking_id: int) -> bool:
    return services.ensure_ticket_pdf(booking_id) is not None


@shared_task(
    name="apps.notifications.tasks.send_booking_confirmation",
    autoretry_for=(smtplib.SMTPException, OSError),
    **RETRY_POLICY,
)
def send_booking_confirmation(booking_id: int) -> str:
    return services.send_confirmation_email(booking_id)


@shared_task(name="apps.notifications.tasks.send_missing_confirmations")
def send_missing_confirmations() -> int:
    """Beat, every 15 minutes: the safety net for confirmations that never went out."""
    booking_ids = services.unsent_confirmation_ids(older_than=CONFIRMATION_SWEEP_AGE)
    for booking_id in booking_ids:
        services.queue_confirmation(booking_id)
    return len(booking_ids)
