"""Automated follow-up scheduler (APScheduler + SQLite job table + time-travel support)."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler

from app.agent.languages import localize
from app.agent.rules import is_discount_allowed, is_within_whatsapp_24h_window
from app.config import Settings, redact_phone
from app.kipps.client import KippsClient
from app.models import Guest, Property, Stage
from app.services.availability import AvailabilityService
from app.services.payments import PaymentService
from app.services.pricing import PricingService
from app.services.voice import VoiceFallbackService
from app.storage import Clock, IST, SQLiteStore

logger = logging.getLogger(__name__)


class FollowUpService:
    """Schedules and executes time- and event-based guest follow-ups."""

    def __init__(
        self,
        *,
        settings: Settings,
        kipps: KippsClient,
        store: SQLiteStore,
        clock: Clock,
        prop: Property,
        availability: AvailabilityService,
        pricing: PricingService,
        payments: PaymentService,
        voice: VoiceFallbackService,
    ) -> None:
        self.settings = settings
        self.kipps = kipps
        self.store = store
        self.clock = clock
        self.prop = prop
        self.availability = availability
        self.pricing = pricing
        self.payments = payments
        self.voice = voice
        self._scheduler: BackgroundScheduler | None = None

    def start_scheduler(self) -> None:
        """Start APScheduler polling persisted SQLite jobs every 30 seconds."""
        if self._scheduler is not None:
            return
        self._scheduler = BackgroundScheduler(timezone="UTC")
        self._scheduler.add_job(
            self.run_due_jobs,
            trigger="interval",
            seconds=30,
            id="hostpilot_followup_poller",
            replace_existing=True,
        )
        self._scheduler.start()

    def stop_scheduler(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None

    def schedule_quote_followups(self, phone: str, now_utc: datetime) -> None:
        """Schedule 24h nudge and 72h slow-date offer after a quote is sent."""
        self.store.upsert_job(
            job_id=f"nudge_24h:{phone}",
            phone=phone,
            job_type="nudge_24h",
            run_at=now_utc + timedelta(hours=24),
            now_utc=now_utc,
        )
        self.store.upsert_job(
            job_id=f"offer_72h:{phone}",
            phone=phone,
            job_type="offer_72h",
            run_at=now_utc + timedelta(hours=72),
            now_utc=now_utc,
        )

    def schedule_booking_followups(self, guest: Guest, now_utc: datetime) -> None:
        """Cancel quote nudges and schedule check-in reminder + post-stay review."""
        self.store.cancel_jobs_for_phone(
            guest.phone,
            ["nudge_24h", "offer_72h", "voice_fallback"],
        )
        if guest.check_in:
            ci_date = date.fromisoformat(guest.check_in)
            reminder_ist = datetime.combine(ci_date - timedelta(days=1), time(10, 0), tzinfo=IST)
            reminder_utc = reminder_ist.astimezone(timezone.utc)
            if reminder_utc <= now_utc:
                reminder_utc = now_utc + timedelta(hours=1)
            self.store.upsert_job(
                job_id=f"checkin_reminder:{guest.phone}",
                phone=guest.phone,
                job_type="checkin_reminder",
                run_at=reminder_utc,
                now_utc=now_utc,
            )

        if guest.check_out:
            co_date = date.fromisoformat(guest.check_out)
            review_ist = datetime.combine(co_date + timedelta(days=1), time(11, 0), tzinfo=IST)
            review_utc = review_ist.astimezone(timezone.utc)
            self.store.upsert_job(
                job_id=f"review_request:{guest.phone}",
                phone=guest.phone,
                job_type="review_request",
                run_at=review_utc,
                now_utc=now_utc,
            )

    def cancel_all_for_guest(self, phone: str) -> int:
        return self.store.cancel_jobs_for_phone(phone)

    def run_due_jobs(self) -> list[dict[str, Any]]:
        """Execute all pending SQLite jobs whose run_at <= current clock time."""
        now_utc = self.clock.now_utc()
        results: list[dict[str, Any]] = []
        # Loop up to 5 passes so chained jobs due at <= now_utc (e.g. 24h nudge -> 25h voice) run cleanly.
        for _ in range(5):
            due = self.store.get_due_jobs(now_utc)
            if not due:
                break
            progressed = False
            for job in due:
                self.store.mark_job_executed(job["job_id"], now_utc)
                res = self._execute_job(job, now_utc)
                results.append({"job_id": job["job_id"], "job_type": job["job_type"], **res})
                progressed = True
            if not progressed:
                break
        return results

    def _send_respecting_24h_window(
        self,
        guest: Guest,
        message: str,
        template_name: str,
        now_utc: datetime,
    ) -> dict[str, Any]:
        state = self.store.get_contact_state(guest.phone)
        within_window = is_within_whatsapp_24h_window(state["last_inbound_at"], now_utc)
        return self.kipps.send_whatsapp(
            guest.phone,
            message,
            is_template=not within_window,
            template_name=None if within_window else template_name,
        )

    def _execute_job(self, job: dict[str, Any], now_utc: datetime) -> dict[str, Any]:
        phone = job["phone"]
        job_type = job["job_type"]
        guest = self.kipps.get_contact(phone)
        if guest is None:
            return {"status": "skipped", "reason": "Contact not found"}

        state = self.store.get_contact_state(phone)
        if state["opted_out"] or guest.status == Stage.LOST:
            return {"status": "skipped", "reason": "Guest opted out / LOST"}
        if state["human_takeover"]:
            return {"status": "skipped", "reason": "Human takeover active"}

        if job_type == "nudge_24h":
            if guest.status not in (Stage.QUOTED, Stage.PAYMENT_SENT):
                return {"status": "skipped", "reason": f"Stage is {guest.status.value}"}
            msg = localize(
                guest.language,
                "nudge_24h",
                name=guest.name or "there",
                property_name=self.prop.name,
                check_in=guest.check_in or "",
                check_out=guest.check_out or "",
            )
            self._send_respecting_24h_window(guest, msg, "quote_nudge_24h", now_utc)
            # Silence after quote counts as hesitation #1 for slow-date 72h offer eligibility
            self.store.update_contact_state(
                phone,
                hesitation_count=int(state["hesitation_count"]) + 1,
                last_outbound_at=now_utc,
            )
            self.store.record_event(now_utc, phone, "followup_24h", "Sent 24h WhatsApp nudge", stage=guest.status.value)

            # Bonus: schedule voice fallback 1h after the 24h nudge (25h after quote) if high-value
            if self.voice.is_high_value(guest):
                self.store.upsert_job(
                    job_id=f"voice_fallback:{phone}",
                    phone=phone,
                    job_type="voice_fallback",
                    run_at=job["run_at"] + timedelta(hours=1),
                    now_utc=now_utc,
                )
            return {"status": "sent", "template": "quote_nudge_24h"}

        if job_type == "voice_fallback":
            if guest.status not in (Stage.QUOTED, Stage.PAYMENT_SENT):
                return {"status": "skipped", "reason": f"Stage is {guest.status.value}"}
            # Only trigger if guest did NOT reply after the 24h nudge
            if state["last_inbound_at"] and state["last_outbound_at"] and state["last_inbound_at"] > state["last_outbound_at"]:
                return {"status": "skipped", "reason": "Guest replied to 24h nudge"}
            return self.voice.attempt_or_schedule(guest=guest, prop=self.prop, now_utc=now_utc)

        if job_type == "offer_72h":
            if guest.status not in (Stage.QUOTED, Stage.PAYMENT_SENT):
                return {"status": "skipped", "reason": f"Stage is {guest.status.value}"}
            if not (guest.check_in and guest.check_out and guest.guests):
                return {"status": "skipped", "reason": "Missing quote dates/guests"}
            avail = self.availability.check(guest.check_in, guest.check_out)
            allowed, discount_pct, reason = is_discount_allowed(
                hesitation_count=int(state["hesitation_count"]),
                dates_are_slow=bool(avail["is_slow"]),
                requested_percent=self.settings.max_discount_percent,
                max_discount_percent=self.settings.max_discount_percent,
            )
            if not allowed:
                self.store.record_event(
                    now_utc,
                    phone,
                    "followup_72h_skipped",
                    f"72h offer skipped: {reason}",
                    stage=guest.status.value,
                )
                return {"status": "skipped", "reason": reason}

            quote = self.pricing.calculate_quote(
                self.prop,
                guest.check_in,
                guest.check_out,
                guest.guests,
                discount_percent=discount_pct,
            )
            pay = self.payments.create_payment_link(guest, self.prop, quote["advance_inr"])
            updated = guest.model_copy(
                update={
                    "quoted_price": quote["total_inr"],
                    "discount_percent": discount_pct,
                    "payment_link": pay["payment_link"],
                }
            )
            self.kipps.upsert_contact(updated)
            msg = localize(
                guest.language,
                "offer_72h",
                name=guest.name or "there",
                check_in=guest.check_in,
                check_out=guest.check_out,
                discount=discount_pct,
                new_total=quote["total_inr"],
            )
            self._send_respecting_24h_window(updated, msg, "slow_dates_offer_72h", now_utc)
            self.store.record_event(
                now_utc,
                phone,
                "followup_72h",
                f"Sent {discount_pct:.0f}% slow-date offer (new quote Rs.{quote['total_inr']:,.0f})",
                stage=updated.status.value,
            )
            return {"status": "sent", "discount_percent": discount_pct}

        if job_type == "checkin_reminder":
            if guest.status != Stage.BOOKED:
                return {"status": "skipped", "reason": f"Stage is {guest.status.value}"}
            msg = localize(
                guest.language,
                "checkin_reminder",
                property_name=self.prop.name,
                check_in_time=self.prop.check_in_time,
                directions=self.prop.directions,
            )
            self._send_respecting_24h_window(guest, msg, "checkin_directions_reminder", now_utc)
            self.store.record_event(
                now_utc,
                phone,
                "checkin_reminder",
                "Sent day-before check-in reminder with directions",
                stage=guest.status.value,
            )
            return {"status": "sent", "template": "checkin_directions_reminder"}

        if job_type == "review_request":
            if guest.status not in (Stage.BOOKED, Stage.STAYED):
                return {"status": "skipped", "reason": f"Stage is {guest.status.value}"}
            self.kipps.update_stage(phone, Stage.STAYED)
            msg = localize(
                guest.language,
                "review_request",
                property_name=self.prop.name,
                name=guest.name or "there",
            )
            self._send_respecting_24h_window(guest, msg, "post_stay_review", now_utc)
            self.kipps.add_tag(phone, "REPEAT_GUEST")
            self.kipps.update_stage(phone, Stage.REPEAT_GUEST)
            self.store.record_event(
                now_utc,
                phone,
                "post_stay_review",
                "Sent review request and tagged REPEAT_GUEST",
                stage=Stage.REPEAT_GUEST.value,
            )
            return {"status": "sent", "stage": Stage.REPEAT_GUEST.value}

        logger.warning("Unknown job type %s for %s", job_type, redact_phone(phone))
        return {"status": "ignored"}
