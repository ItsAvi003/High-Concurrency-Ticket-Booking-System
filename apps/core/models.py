from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.utils import timezone


class TimeStampedModel(models.Model):
    """Abstract base: adds created_at / updated_at to any model that inherits it."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True  # no table of its own; fields are copied into each subclass


class IdempotencyKey(models.Model):
    """
    One row per (user, endpoint, Idempotency-Key header). While the first request runs, the
    row marks the key as taken; afterwards it stores the response so retries get a replay.
    See apps/core/idempotency.py.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    scope = models.CharField(max_length=100)  # which endpoint, e.g. "bookings.create"
    key = models.CharField(max_length=255)
    # SHA-256 of method, path and body: the same key must not be reused for a different request.
    request_hash = models.CharField(max_length=64)
    # When the current attempt started. An unfinished row older than the stale timeout
    # belongs to a request that crashed, and may be taken over.
    locked_at = models.DateTimeField(default=timezone.now)
    status_code = models.PositiveSmallIntegerField(null=True)
    response_body = models.JSONField(null=True, encoder=DjangoJSONEncoder)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "scope", "key"], name="idempotency_key_unique_per_user_scope"
            ),
        ]

    def __str__(self):
        return f"{self.scope}:{self.key}"
