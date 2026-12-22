"""Deterministic quote calculation from property configuration."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from app.models import Property


class PricingService:
    """Computes transparent nightly, weekend, extra-guest, and discounted quotes."""

    def calculate_quote(
        self,
        prop: Property,
        check_in: str,
        check_out: str,
        guests: int,
        discount_percent: float = 0.0,
    ) -> dict[str, Any]:
        start = date.fromisoformat(check_in)
        end = date.fromisoformat(check_out)
        nights = max(1, (end - start).days)

        base_amount = 0.0
        weekend_surcharge = 0.0
        weekend_nights = 0

        for i in range(nights):
            night_date = start + timedelta(days=i)
            night_rate = prop.price_per_night_inr
            base_amount += night_rate
            # Fri (4) and Sat (5) carry weekend surcharge
            if night_date.weekday() in (4, 5):
                weekend_nights += 1
                weekend_surcharge += night_rate * (prop.weekend_surcharge_percent / 100.0)

        extra_guests = max(0, guests - prop.base_guests)
        extra_guest_amount = extra_guests * prop.extra_guest_fee_inr * nights
        cleaning_fee = prop.cleaning_fee_inr

        subtotal = base_amount + weekend_surcharge + extra_guest_amount + cleaning_fee
        discount_amount = round(subtotal * (discount_percent / 100.0), 2) if discount_percent > 0 else 0.0
        total_inr = round(subtotal - discount_amount, 2)
        advance_inr = round(total_inr * 0.5, 2)

        parts = [f"{nights}x Rs.{prop.price_per_night_inr:,.0f} base"]
        if weekend_surcharge > 0:
            parts.append(f"Rs.{weekend_surcharge:,.0f} weekend ({weekend_nights}n)")
        if extra_guest_amount > 0:
            parts.append(f"Rs.{extra_guest_amount:,.0f} extra guests ({extra_guests})")
        if cleaning_fee > 0:
            parts.append(f"Rs.{cleaning_fee:,.0f} cleaning")
        if discount_amount > 0:
            parts.append(f"-Rs.{discount_amount:,.0f} ({discount_percent:.0f}% off)")

        return {
            "nights": nights,
            "base_amount": round(base_amount, 2),
            "weekend_surcharge": round(weekend_surcharge, 2),
            "extra_guest_amount": round(extra_guest_amount, 2),
            "cleaning_fee": round(cleaning_fee, 2),
            "discount_percent": discount_percent,
            "discount_amount": discount_amount,
            "total_inr": total_inr,
            "advance_inr": advance_inr,
            "breakdown_text": " + ".join(parts),
        }
