from celery import shared_task

from apps.core.idempotency import purge_expired_keys


@shared_task(name="apps.core.tasks.purge_idempotency_keys")
def purge_idempotency_keys() -> int:
    """Daily: clients only retry for a short while, so old keys are just clutter."""
    return purge_expired_keys()
