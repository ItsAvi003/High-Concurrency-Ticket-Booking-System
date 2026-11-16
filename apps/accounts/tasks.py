from celery import shared_task
from django.core.management import call_command


@shared_task(name="apps.accounts.tasks.flush_expired_tokens")
def flush_expired_tokens() -> None:
    """
    Daily: delete refresh-token records past their expiry. Every login and refresh adds
    a row to the blacklist tables, and an expired token is rejected anyway.
    """
    call_command("flushexpiredtokens")
