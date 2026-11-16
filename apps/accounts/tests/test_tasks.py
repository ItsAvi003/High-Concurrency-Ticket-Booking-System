from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.tasks import flush_expired_tokens

pytestmark = pytest.mark.django_db


def test_flush_removes_only_expired_tokens(customer):
    RefreshToken.for_user(customer)
    RefreshToken.for_user(customer)
    OutstandingToken.objects.filter(pk=OutstandingToken.objects.first().pk).update(
        expires_at=timezone.now() - timedelta(days=1)
    )

    flush_expired_tokens.apply().get()

    assert OutstandingToken.objects.count() == 1
