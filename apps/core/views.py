import logging

from django.http import JsonResponse
from django.views.decorators.http import require_GET

from apps.core import health

logger = logging.getLogger(__name__)


@require_GET
def liveness(request):
    """Is the process up and able to serve HTTP? Touches no dependencies."""
    return JsonResponse({"status": "ok"})


@require_GET
def readiness(request):
    """
    Should this instance get traffic? 503 only if a critical dependency is down.
    Redis being down is reported as "degraded" with a 200: bookings still work without it.
    """
    results = {}
    for name, check in {**health.CRITICAL_CHECKS, **health.OPTIONAL_CHECKS}.items():
        try:
            check()
            results[name] = "ok"
        except Exception:
            # Full error goes to logs; the public response only says "unavailable".
            logger.exception("readiness check failed: %s", name, extra={"check": name})
            results[name] = "unavailable"

    if any(results[name] != "ok" for name in health.CRITICAL_CHECKS):
        overall, http_status = "unavailable", 503
    elif any(state != "ok" for state in results.values()):
        overall, http_status = "degraded", 200
    else:
        overall, http_status = "ok", 200
    return JsonResponse({"status": overall, "checks": results}, status=http_status)
