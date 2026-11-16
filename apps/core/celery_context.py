"""
Carry the request id from a web request into the Celery tasks it queues, so one id
follows a payment from the webhook through ticket generation, email and refund.

    publish (web process)  copy the current request id into the message headers
    run (worker)           restore it into request_id_var for the task's log lines
    finish (worker)        reset, so it can't leak into the next task on this process

Tasks queued with no request around (beat schedules) get "task-<task id>" instead.
Connected in CoreConfig.ready().
"""

from apps.core.logging import NO_REQUEST_ID, request_id_var

HEADER = "request_id"


def attach_request_id(headers=None, **kwargs):
    """before_task_publish receiver."""
    request_id = request_id_var.get()
    if headers is not None and request_id != NO_REQUEST_ID:
        headers[HEADER] = request_id


def restore_request_id(task=None, task_id=None, **kwargs):
    """task_prerun receiver."""
    request_id = getattr(task.request, HEADER, None) if task is not None else None
    request_id_var.set(request_id or f"task-{task_id}")


def clear_request_id(**kwargs):
    """task_postrun receiver."""
    request_id_var.set(NO_REQUEST_ID)
