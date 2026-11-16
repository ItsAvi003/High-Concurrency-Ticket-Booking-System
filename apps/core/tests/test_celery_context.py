from types import SimpleNamespace

from apps.core import celery_context
from apps.core.logging import NO_REQUEST_ID, request_id_var
from config.celery import app as celery_app


def test_request_id_is_copied_into_task_headers():
    token = request_id_var.set("req-abc")
    headers = {}
    try:
        celery_context.attach_request_id(headers=headers)
    finally:
        request_id_var.reset(token)

    assert headers == {"request_id": "req-abc"}


def test_no_header_outside_a_request():
    headers = {}

    celery_context.attach_request_id(headers=headers)

    assert headers == {}


def test_worker_restores_the_request_id_and_clears_it_afterwards():
    task = SimpleNamespace(request=SimpleNamespace(request_id="req-abc"))

    celery_context.restore_request_id(task=task, task_id="t-1")
    assert request_id_var.get() == "req-abc"

    celery_context.clear_request_id()
    assert request_id_var.get() == NO_REQUEST_ID


def test_scheduled_tasks_get_their_own_id():
    task = SimpleNamespace(request=SimpleNamespace())

    celery_context.restore_request_id(task=task, task_id="t-1")
    try:
        assert request_id_var.get() == "task-t-1"
    finally:
        celery_context.clear_request_id()


def test_crash_safety_settings_are_on():
    conf = celery_app.conf
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1
    # Longer than the longest retry delay (300s), or retried tasks get duplicated.
    assert conf.broker_transport_options["visibility_timeout"] > 300


def test_every_scheduled_task_exists():
    celery_app.loader.import_default_modules()

    for name, entry in celery_app.conf.beat_schedule.items():
        assert entry["task"] in celery_app.tasks, name
