"""
The Celery application. Worker and beat containers start it with `celery -A config ...`.

Settings prefixed CELERY_ in Django settings configure it (config/settings/base.py).
"""

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

app = Celery("config")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()  # finds tasks.py in every installed app
