"""
Idempotency-Key support for unsafe API calls (the pattern Stripe popularised).

A client that isn't sure whether its request worked (a timeout, a dropped connection, a
double-click) sends it again with the same Idempotency-Key header. The first request does
the work; every later one gets the stored response back, with Idempotent-Replayed: true.

    first request      claim the key (unique row), run the view, store the response
    retry, finished    replay the stored response; the view doesn't run again
    retry, running     409: still in progress, try again shortly
    same key, new body 422: a key belongs to exactly one request
    the view hit 5xx   nothing stored, so a retry runs the view again

The claim is committed before the view runs, so a concurrent duplicate sees it. That
leaves one crash window: the work committed but the response wasn't stored. A retry after
the stale timeout runs the view again, and the database constraints (one active booking per
seat, one payment per booking) make that second run harmless.
"""

import hashlib
import json
import re
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response

from apps.core.exceptions import Conflict
from apps.core.models import IdempotencyKey

HEADER = "Idempotency-Key"
REPLAY_HEADER = "Idempotent-Replayed"
# A UUID fits comfortably. Restricting characters keeps keys safe to log.
_VALID_KEY = re.compile(r"^[A-Za-z0-9\-_:.]{8,255}$")


class IdempotencyKeyReused(APIException):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = "This Idempotency-Key was already used for a different request."
    default_code = "idempotency_key_reused"


class RequestInProgress(Conflict):
    default_detail = "A request with this Idempotency-Key is still being processed. Retry shortly."
    default_code = "idempotency_request_in_progress"


def idempotent(scope: str):
    """Decorate a DRF view method. Runs after authentication, so request.user is known."""

    def decorator(view_method):
        @wraps(view_method)
        def wrapper(view, request, *args, **kwargs):
            key = request.headers.get(HEADER)
            if key is None:
                return view_method(view, request, *args, **kwargs)
            if not _VALID_KEY.match(key):
                raise ValidationError({HEADER: ["Use 8-255 characters: letters, digits, - _ : ."]})

            record = _claim(request.user, scope, key, _fingerprint(request))
            if record.completed_at is not None:
                return Response(
                    record.response_body, status=record.status_code, headers={REPLAY_HEADER: "true"}
                )

            response = _run_view(record, view, view_method, request, args, kwargs)
            if response.status_code >= 500:
                record.delete()  # don't make a server error permanent; let the client retry
            else:
                record.status_code = response.status_code
                record.response_body = response.data
                record.completed_at = timezone.now()
                record.save(update_fields=["status_code", "response_body", "completed_at"])
            return response

        return wrapper

    return decorator


def _fingerprint(request) -> str:
    body = json.dumps(request.data, sort_keys=True, default=str)
    return hashlib.sha256(f"{request.method} {request.path}\n{body}".encode()).hexdigest()


def _claim(user, scope: str, key: str, fingerprint: str) -> IdempotencyKey:
    try:
        # Its own short transaction, committed immediately, so concurrent duplicates see it.
        with transaction.atomic():
            return IdempotencyKey.objects.create(
                user=user, scope=scope, key=key, request_hash=fingerprint
            )
    except IntegrityError:
        pass  # the key exists: this is a retry or a concurrent duplicate

    try:
        record = IdempotencyKey.objects.get(user=user, scope=scope, key=key)
    except IdempotencyKey.DoesNotExist:
        raise RequestInProgress() from None  # the first attempt just failed and released it
    if record.request_hash != fingerprint:
        raise IdempotencyKeyReused()
    if record.completed_at is not None:
        return record

    # Unfinished. Either the first request is still running, or it crashed. Take over only
    # if it's been stuck longer than the timeout; the conditional UPDATE means only one
    # retry can win the takeover.
    stale_before = timezone.now() - timedelta(seconds=settings.IDEMPOTENCY_STALE_SECONDS)
    taken_over = IdempotencyKey.objects.filter(
        pk=record.pk, completed_at__isnull=True, locked_at__lt=stale_before
    ).update(locked_at=timezone.now())
    if not taken_over:
        raise RequestInProgress()
    return record


def _run_view(record, view, view_method, request, args, kwargs):
    """Run the view, turning API errors into DRF's usual response so they can be stored."""
    try:
        try:
            return view_method(view, request, *args, **kwargs)
        except Exception as exc:
            # A 409 or 400 is a real answer and should be replayed like a 201. DRF builds
            # the same response here as it would after the view; it re-raises anything
            # that isn't an API error.
            return view.handle_exception(exc)
    except Exception:
        record.delete()  # a bug, not an answer: free the key and let DRF report the error
        raise


def purge_expired_keys() -> int:
    cutoff = timezone.now() - timedelta(hours=settings.IDEMPOTENCY_KEY_TTL_HOURS)
    deleted, _ = IdempotencyKey.objects.filter(created_at__lt=cutoff).delete()
    return deleted
