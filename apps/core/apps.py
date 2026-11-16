from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = "apps.core"
    label = "core"

    def ready(self):
        from celery.signals import before_task_publish, task_postrun, task_prerun
        from django.core.signals import request_finished

        from apps.core import celery_context
        from apps.core.logging import reset_request_id

        request_finished.connect(reset_request_id, dispatch_uid="core.reset_request_id")
        # weak=False: Celery holds receivers weakly by default; these are plain functions
        # in a module, but being explicit costs nothing.
        before_task_publish.connect(celery_context.attach_request_id, weak=False)
        task_prerun.connect(celery_context.restore_request_id, weak=False)
        task_postrun.connect(celery_context.clear_request_id, weak=False)
