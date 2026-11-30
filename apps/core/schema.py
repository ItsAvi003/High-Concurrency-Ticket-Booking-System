"""Shared pieces of the OpenAPI schema (drf-spectacular)."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse

IDEMPOTENCY_KEY = OpenApiParameter(
    name="Idempotency-Key",
    type=OpenApiTypes.STR,
    location=OpenApiParameter.HEADER,
    required=False,
    description=(
        "Optional, 8-255 characters. Retrying with the same key returns the first response "
        "(header Idempotent-Replayed: true) instead of acting again."
    ),
)

CONFLICT = OpenApiResponse(
    description="Conflict with the current state (seat taken, limit reached)."
)
THROTTLED = OpenApiResponse(description="Too many requests. See the Retry-After header.")


def schema_generation(view) -> bool:
    """
    True while drf-spectacular inspects the view to build the schema. There is no real user
    then, so querysets that depend on request.user must return an empty queryset instead.
    """
    return getattr(view, "swagger_fake_view", False)
