"""Payment link generator (mock demo link or Razorpay test-mode)."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx

from app.config import Settings, redact_phone
from app.models import Guest, Property

logger = logging.getLogger(__name__)


class PaymentService:
    """Generates booking advance payment links."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def create_payment_link(
        self,
        guest: Guest,
        prop: Property,
        amount_inr: float,
    ) -> dict[str, Any]:
        ref = f"HP-{uuid.uuid4().hex[:6].upper()}"
        if (
            not self.settings.use_mock_kipps
            and self.settings.razorpay_key_id
            and self.settings.razorpay_key_secret
        ):
            try:
                resp = httpx.post(
                    "https://api.razorpay.com/v1/payment_links",
                    auth=(self.settings.razorpay_key_id, self.settings.razorpay_key_secret),
                    json={
                        "amount": int(round(amount_inr * 100)),
                        "currency": "INR",
                        "description": f"{prop.name} stay ({guest.check_in} to {guest.check_out})",
                        "reference_id": ref,
                        "customer": {
                            "name": guest.name or "Guest",
                            "contact": guest.phone,
                        },
                    },
                    timeout=10.0,
                )
                resp.raise_for_status()
                data = resp.json()
                return {
                    "payment_link": data["short_url"],
                    "reference": ref,
                    "amount_inr": amount_inr,
                    "provider": "razorpay_test",
                }
            except Exception as exc:
                logger.warning("Razorpay test link failed (%s); using static demo link", exc)

        base = self.settings.payment_link_base_url.rstrip("/")
        link = f"{base}?ref={ref}&amt={int(round(amount_inr))}"
        logger.info("Generated demo payment link %s for %s", ref, redact_phone(guest.phone))
        return {
            "payment_link": link,
            "reference": ref,
            "amount_inr": amount_inr,
            "provider": "mock",
        }
