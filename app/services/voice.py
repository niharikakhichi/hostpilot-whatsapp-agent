"""Bonus voice fallback service with 09:00-21:00 IST business-hours enforcement."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from app.agent.rules import is_within_voice_business_hours, next_voice_window_utc
from app.config import Settings, redact_phone
from app.kipps.client import KippsClient
from app.models import Guest, Property
from app.storage import IST, SQLiteStore

logger = logging.getLogger(__name__)


class VoiceFallbackService:
    """Triggers Kipps outbound voice calls for silent high-value leads during IST hours."""

    def __init__(
        self,
        settings: Settings,
        kipps: KippsClient,
        store: SQLiteStore,
    ) -> None:
        self.settings = settings
        self.kipps = kipps
        self.store = store

    def is_high_value(self, guest: Guest) -> bool:
        guests_ok = (guest.guests or 0) >= self.settings.voice_high_value_guests
        quote_ok = (guest.quoted_price or 0.0) >= self.settings.voice_high_value_quote_inr
        return guests_ok or quote_ok

    def attempt_or_schedule(
        self,
        *,
        guest: Guest,
        prop: Property,
        now_utc: datetime,
    ) -> dict[str, Any]:
        """Trigger a voice call if inside 09:00-21:00 IST; otherwise schedule next window."""
        if not self.is_high_value(guest):
            return {"status": "skipped", "reason": "Guest is not high-value"}

        if is_within_voice_business_hours(
            now_utc,
            self.settings.voice_start_hour_ist,
            self.settings.voice_end_hour_ist,
        ):
            context = {
                "guest_name": guest.name or "Guest",
                "language": guest.language,
                "property_name": prop.name,
                "check_in": guest.check_in,
                "check_out": guest.check_out,
                "guests": guest.guests,
                "quoted_price_inr": guest.quoted_price,
                "goal": "Warm follow-up on unanswered quote and offer to answer questions",
            }
            call_res = self.kipps.trigger_voice_call(guest.phone, context)
            self.kipps.add_tag(guest.phone, "VOICE_FOLLOWUP_TRIGGERED")
            self.store.record_event(
                now_utc,
                guest.phone,
                "voice_call_triggered",
                f"Kipps voice call triggered at {now_utc.astimezone(IST).strftime('%H:%M IST')}",
                stage=guest.status.value,
            )
            return {"status": "called", "call": call_res}

        next_utc = next_voice_window_utc(
            now_utc,
            self.settings.voice_start_hour_ist,
            self.settings.voice_end_hour_ist,
        )
        job_id = f"voice_fallback:{guest.phone}"
        self.store.upsert_job(
            job_id=job_id,
            phone=guest.phone,
            job_type="voice_fallback",
            run_at=next_utc,
            now_utc=now_utc,
            payload={"deferred_from": now_utc.isoformat()},
        )
        next_ist_str = next_utc.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
        logger.info(
            "Voice call for %s outside IST window; scheduled for %s",
            redact_phone(guest.phone),
            next_ist_str,
        )
        self.store.record_event(
            now_utc,
            guest.phone,
            "voice_call_deferred",
            f"Outside 09:00-21:00 IST; scheduled for {next_ist_str}",
            stage=guest.status.value,
        )
        return {"status": "scheduled", "run_at_ist": next_ist_str, "run_at_utc": next_utc.isoformat()}
