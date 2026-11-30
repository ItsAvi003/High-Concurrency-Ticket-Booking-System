import json
import logging

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from drf_spectacular.utils import extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.bookings.models import Booking
from apps.core.idempotency import idempotent
from apps.core.schema import CONFLICT, IDEMPOTENCY_KEY, THROTTLED, schema_generation
from apps.core.throttling import PaymentRateThrottle
from apps.payments import gateway, services
from apps.payments.models import Payment
from apps.payments.serializers import (
    CheckoutResultSerializer,
    PaymentCreateSerializer,
    PaymentSerializer,
)

logger = logging.getLogger(__name__)


class PaymentCreateView(APIView):
    """
    POST /payments/ {"booking": id}
    201 with a new Razorpay order, or 200 with the existing one. Never a second order.
    """

    throttle_classes = [PaymentRateThrottle]

    @extend_schema(
        request=PaymentCreateSerializer,
        responses={
            201: PaymentSerializer,
            200: PaymentSerializer,
            409: CONFLICT,
            429: THROTTLED,
        },
        parameters=[IDEMPOTENCY_KEY],
    )
    @idempotent("payments.create")
    def post(self, request):
        data = PaymentCreateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        # Only your own booking: someone else's is simply not found.
        booking = get_object_or_404(Booking, pk=data.validated_data["booking"], user=request.user)
        payment, created = services.start_payment(booking=booking)
        return Response(
            PaymentSerializer(payment).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PaymentDetailView(generics.RetrieveAPIView):
    serializer_class = PaymentSerializer

    def get_queryset(self):
        if schema_generation(self):
            return Payment.objects.none()
        return Payment.objects.select_related("booking").filter(booking__user=self.request.user)


class CheckoutVerifyView(APIView):
    """
    POST /payments/verify/ with what Razorpay Checkout returned to the browser.

    The signature proves Razorpay paired this payment id with our order, so the browser
    can't fake a success. The amount comes from our own order row, not from the browser.
    """

    throttle_classes = [PaymentRateThrottle]

    @extend_schema(
        request=CheckoutResultSerializer, responses={200: PaymentSerializer, 429: THROTTLED}
    )
    def post(self, request):
        data = CheckoutResultSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        order_id = data.validated_data["razorpay_order_id"]
        payment_id = data.validated_data["razorpay_payment_id"]
        if not gateway.verify_checkout_signature(
            order_id, payment_id, data.validated_data["razorpay_signature"]
        ):
            raise ValidationError({"razorpay_signature": ["Invalid signature."]})

        payment = get_object_or_404(Payment, provider_order_id=order_id, booking__user=request.user)
        payment, _ = services.record_capture(
            order_id=order_id,
            payment_id=payment_id,
            amount_paise=payment.amount_paise,
            currency=payment.currency,
        )
        payment.refresh_from_db()
        return Response(PaymentSerializer(payment).data)


@csrf_exempt  # Razorpay can't send a CSRF token; the signature is the authentication
@require_POST
def razorpay_webhook(request):
    """
    POST /payments/webhooks/razorpay/, called by Razorpay's servers, not by users.

    A plain Django view rather than DRF, because the signature covers the exact raw bytes:
    they must be read before anything parses the body.
    """
    raw_body = request.body
    if not gateway.verify_webhook_signature(raw_body, request.headers.get("X-Razorpay-Signature")):
        logger.warning("rejected webhook with an invalid signature")
        return JsonResponse({"detail": "Invalid signature."}, status=400)

    event_id = request.headers.get("X-Razorpay-Event-Id")
    try:
        payload = json.loads(raw_body)
    except ValueError:
        payload = None
    if not event_id or not isinstance(payload, dict):
        return JsonResponse({"detail": "Malformed webhook."}, status=400)

    outcome = services.handle_webhook(event_id=event_id, payload=payload)
    # Any 2xx tells Razorpay to stop retrying, including for duplicates.
    return JsonResponse({"status": outcome})


@require_GET
def dev_checkout_page(request):
    """Development only (see urls.py): opens real Razorpay test-mode Checkout."""
    return render(
        request,
        "payments/checkout.html",
        {"gateway": settings.PAYMENTS_GATEWAY, "key_id": settings.RAZORPAY_KEY_ID},
    )
