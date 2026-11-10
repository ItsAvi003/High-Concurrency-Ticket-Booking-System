"""
Build webhooks shaped and signed exactly like Razorpay's. Used by the tests and by
`manage.py simulate_payment`, so both exercise the real signature check and handler.
"""

import json
import time
import uuid

from apps.payments.gateway import _hmac_hex


def payment_event(
    *, event: str, order_id: str, payment_id: str, amount_paise: int, currency: str = "INR"
) -> dict:
    status = "failed" if event == "payment.failed" else "captured"
    entity = {
        "id": payment_id,
        "entity": "payment",
        "amount": amount_paise,
        "currency": currency,
        "status": status,
        "order_id": order_id,
        "method": "card",
        "captured": status == "captured",
    }
    if status == "failed":
        entity["error_description"] = "Payment was declined by the bank."
    payload = {"payment": {"entity": entity}}
    contains = ["payment"]
    if event == "order.paid":
        payload["order"] = {"entity": {"id": order_id, "entity": "order", "status": "paid"}}
        contains.append("order")
    return {
        "entity": "event",
        "account_id": "acc_simulated",
        "event": event,
        "contains": contains,
        "payload": payload,
        "created_at": int(time.time()),
    }


def refund_event(*, payment_id: str, refund_id: str, amount_paise: int) -> dict:
    return {
        "entity": "event",
        "event": "refund.processed",
        "contains": ["refund", "payment"],
        "payload": {
            "refund": {
                "entity": {
                    "id": refund_id,
                    "entity": "refund",
                    "payment_id": payment_id,
                    "amount": amount_paise,
                    "status": "processed",
                }
            }
        },
        "created_at": int(time.time()),
    }


def signed_request(payload: dict, secret: str, event_id: str | None = None):
    """Return (raw_body, headers) for POSTing to the webhook endpoint."""
    body = json.dumps(payload).encode()
    headers = {
        "X-Razorpay-Signature": _hmac_hex(secret, body),
        "X-Razorpay-Event-Id": event_id or f"evt_{uuid.uuid4().hex[:14]}",
        "Content-Type": "application/json",
    }
    return body, headers
