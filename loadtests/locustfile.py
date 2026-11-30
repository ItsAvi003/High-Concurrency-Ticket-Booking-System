"""
Load test: a browsing crowd plus a flash sale, against the production stack via Nginx.

    docker compose -f docker-compose.prod.yml exec web python manage.py seed_loadtest
    docker run --rm --network booking-prod_default -v "$PWD/loadtests:/mnt/locust" \
        -e WEBHOOK_SECRET=<RAZORPAY_WEBHOOK_SECRET from .env.prod> \
        locustio/locust -f /mnt/locust/locustfile.py --host http://nginx \
        --headless -u 300 -r 30 -t 3m --csv /mnt/locust/data/results

Browser: reads event lists (following the cursor), event pages and venues.
Buyer:   looks at the flash-sale seat map, books a random free seat, starts the payment,
         then plays Razorpay and sends the signed "payment captured" webhook.

A 409 on booking is a correct answer (someone else got the seat, or the user reached the
ticket limit), so it counts as success under its own name. After the run, check
correctness with `python manage.py check_integrity`.
"""

import hashlib
import hmac
import json
import os
import random
import uuid

from locust import HttpUser, between, task

DATA = json.load(open(os.path.join(os.path.dirname(__file__), "data", "loadtest.json")))
FLASH_EVENT = DATA["flash_event_id"]
TOKENS = list(DATA["tokens"])
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"].encode()


STRESS = os.environ.get("STRESS") == "1"


class Browser(HttpUser):
    weight = 3
    # STRESS=1: users barely pause, to find the stack's ceiling rather than model people.
    wait_time = between(0.05, 0.2) if STRESS else between(1, 3)

    @task(4)
    def browse_events(self):
        response = self.client.get("/api/v1/events/?page_size=20", name="GET /events/")
        if not response.ok:
            return  # already counted as a failure by Locust
        page = response.json()
        if page.get("next"):
            # The next link is absolute (http://nginx/...); keep only the path and query.
            path = "/" + page["next"].split("/", 3)[3]
            self.client.get(path, name="GET /events/?cursor=")
        if page["results"]:
            event = random.choice(page["results"])
            self.client.get(f"/api/v1/events/{event['id']}/", name="GET /events/<id>/")

    @task(1)
    def browse_venues(self):
        self.client.get("/api/v1/venues/", name="GET /venues/")


class Buyer(HttpUser):
    weight = 1
    # The booking limit is 10 per user per minute; a real person is slower than that anyway.
    wait_time = between(6, 10)

    def on_start(self):
        token = TOKENS.pop() if TOKENS else random.choice(DATA["tokens"])
        self.client.headers["Authorization"] = f"Bearer {token}"

    @task
    def buy_a_seat(self):
        response = self.client.get(
            f"/api/v1/events/{FLASH_EVENT}/seats/?status=available&page_size=200",
            name="GET /events/<id>/seats/",
        )
        if not response.ok:
            return
        seats = response.json()["results"]
        if not seats:
            return  # sold out
        seat = random.choice(seats)

        with self.client.post(
            "/api/v1/bookings/",
            json={"seat": seat["id"]},
            headers={"Idempotency-Key": str(uuid.uuid4())},
            name="POST /bookings/",
            catch_response=True,
        ) as response:
            if response.status_code == 409:
                response.success()  # lost the race or at the ticket limit: a correct answer
                response.request_meta["name"] = "POST /bookings/ (409)"
                return
            if response.status_code != 201:
                response.failure(f"HTTP {response.status_code}: {response.text[:120]}")
                return
            booking_id = response.json()["id"]

        response = self.client.post(
            "/api/v1/payments/", json={"booking": booking_id}, name="POST /payments/"
        )
        if response.ok:
            self._razorpay_says_captured(response.json())

    def _razorpay_says_captured(self, payment):
        body = json.dumps(
            {
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": f"pay_load{uuid.uuid4().hex[:14]}",
                            "order_id": payment["provider_order_id"],
                            "amount": payment["amount_paise"],
                            "currency": payment["currency"],
                            "status": "captured",
                        }
                    }
                },
            }
        ).encode()
        signature = hmac.new(WEBHOOK_SECRET, body, hashlib.sha256).hexdigest()
        self.client.post(
            "/api/v1/payments/webhooks/razorpay/",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Razorpay-Signature": signature,
                "X-Razorpay-Event-Id": f"evt_load{uuid.uuid4().hex[:14]}",
            },
            name="POST webhook (payment.captured)",
        )
