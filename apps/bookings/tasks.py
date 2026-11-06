from celery import shared_task

from apps.bookings import services


@shared_task(name="apps.bookings.tasks.release_expired_holds")
def release_expired_holds() -> int:
    """
    Scheduled by beat every minute (CELERY_BEAT_SCHEDULE). Housekeeping only: it keeps the
    public seat map accurate, but buyers can take an expired hold's seat without it.
    """
    return services.release_expired_holds()
