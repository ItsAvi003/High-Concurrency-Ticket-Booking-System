"""
Pretend to be Razorpay: send a correctly signed webhook to the running server.

    docker compose exec web python manage.py simulate_payment <booking_id>
    docker compose exec web python manage.py simulate_payment <booking_id> --repeat 3
    docker compose exec web python manage.py simulate_payment <booking_id> --event payment.failed

The booking needs a payment first (POST /api/v1/payments/). --repeat sends the same event
id again, the way Razorpay retries; only the first delivery should change anything.
"""

import uuid

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.payments.models import Payment
from apps.payments.simulation import payment_event, signed_request

DEFAULT_URL = "http://localhost:8000/api/v1/payments/webhooks/razorpay/"


class Command(BaseCommand):
    help = "Send a signed Razorpay-style payment webhook to this server."

    def add_arguments(self, parser):
        parser.add_argument("booking_id", type=int)
        parser.add_argument(
            "--event",
            default="payment.captured",
            choices=["payment.captured", "order.paid", "payment.failed"],
        )
        parser.add_argument("--repeat", type=int, default=1, help="Deliver the same event N times.")
        parser.add_argument("--url", default=DEFAULT_URL)

    def handle(self, *args, booking_id, event, repeat, url, **options):
        if not settings.RAZORPAY_WEBHOOK_SECRET:
            raise CommandError("Set RAZORPAY_WEBHOOK_SECRET first (any string in development).")
        payment = Payment.objects.filter(booking_id=booking_id).first()
        if payment is None:
            raise CommandError(
                f"Booking {booking_id} has no payment. POST /api/v1/payments/ first."
            )

        payload = payment_event(
            event=event,
            order_id=payment.provider_order_id,
            payment_id=f"pay_sim{uuid.uuid4().hex[:14]}",
            amount_paise=payment.amount_paise,
            currency=payment.currency,
        )
        body, headers = signed_request(payload, settings.RAZORPAY_WEBHOOK_SECRET)
        for attempt in range(1, repeat + 1):
            response = requests.post(url, data=body, headers=headers, timeout=10)
            self.stdout.write(f"delivery {attempt}: HTTP {response.status_code} {response.text}")
