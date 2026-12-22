"""FastAPI application, security middleware, and autonomous booking pipeline."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse

from app.agent.brain import AgentBrain
from app.agent.languages import KippsVoiceTranscriber, MockVoiceTranscriber, detect_language, localize
from app.agent.rules import (
    detect_prompt_injection,
    evaluate_escalation,
    is_stop_or_unsubscribe,
)
from app.config import Settings, configure_logging, get_settings, redact_phone
from app.kipps.client import KippsClient
from app.kipps.mock_client import MockKippsClient
from app.kipps.real_client import RealKippsClient
from app.models import Guest, Message, Property, Stage, WebhookResponse
from app.services.availability import AvailabilityService
from app.services.demo import seed_demo_scenarios
from app.services.escalation import EscalationService
from app.services.followups import FollowUpService
from app.services.payments import PaymentService
from app.services.pricing import PricingService
from app.services.voice import VoiceFallbackService
from app.storage import IST, Clock, SQLiteStore

logger = logging.getLogger(__name__)


class SlidingWindowRateLimiter:
    """In-memory per-key sliding-window rate limiter for the webhook endpoint."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            dq = self._hits[key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                return False
            dq.append(now)
            return True


class HostPilotContainer:
    """Dependency container wiring KippsClient, services, clock, and SQLite store."""

    def __init__(self, settings: Settings, clock: Clock | None = None) -> None:
        self.settings = settings
        configure_logging(settings.log_level)
        self.clock = clock or Clock()
        self.store = SQLiteStore(settings.resolve_path(settings.database_path))

        prop_path = settings.resolve_path(settings.property_data_path)
        with prop_path.open("r", encoding="utf-8") as fh:
            self.prop = Property.model_validate(json.load(fh))

        self.kipps: KippsClient = (
            MockKippsClient(store=self.store)
            if settings.use_mock_kipps
            else RealKippsClient(settings)
        )
        self.transcriber = (
            MockVoiceTranscriber()
            if settings.use_mock_kipps
            else KippsVoiceTranscriber()
        )
        self.brain = AgentBrain(settings)
        self.availability = AvailabilityService(settings)
        self.pricing = PricingService()
        self.payments = PaymentService(settings)
        self.escalation = EscalationService(settings, self.kipps, self.store)
        self.voice = VoiceFallbackService(settings, self.kipps, self.store)
        self.followups = FollowUpService(
            settings=settings,
            kipps=self.kipps,
            store=self.store,
            clock=self.clock,
            prop=self.prop,
            availability=self.availability,
            pricing=self.pricing,
            payments=self.payments,
            voice=self.voice,
        )
        self.rate_limiter = SlidingWindowRateLimiter(
            settings.rate_limit_requests,
            settings.rate_limit_window_seconds,
        )

    def handle_webhook_event(self, payload: Message) -> WebhookResponse:
        """Execute TRIGGER -> DECIDE -> ACT -> FOLLOW-UP -> ESCALATE pipeline."""
        start_perf = time.perf_counter()
        now_utc = payload.timestamp or self.clock.now_utc()

        # 1. Idempotency check
        if self.store.is_message_processed(payload.message_id):
            existing = self.kipps.get_contact(payload.phone)
            return WebhookResponse(
                status="duplicate_ignored",
                message_id=payload.message_id,
                duplicate=True,
                stage=existing.status if existing else None,
                notes=["Duplicate webhook message_id ignored"],
            )
        self.store.mark_message_processed(payload.message_id, payload.phone, now_utc)

        # 2. Transcribe voice notes if needed
        text = payload.text.strip()
        if payload.event_type == "voice_note" and not text:
            text, _ = self.transcriber.transcribe(
                payload.audio_url or "",
                fallback_transcript=payload.transcript,
            )

        # 3. SAVE: Upsert contact in Kipps Contacts CRM
        existing = self.kipps.get_contact(payload.phone)
        lang = detect_language(text, fallback=existing.language if existing else "en")
        guest = (
            existing.model_copy(
                update={
                    "name": payload.name or existing.name,
                    "last_message_at": now_utc,
                    "language": lang if text else existing.language,
                }
            )
            if existing
            else Guest(
                name=payload.name,
                phone=payload.phone,
                language=lang,
                property_id=payload.property_id or self.prop.property_id,
                status=Stage.NEW,
                last_message_at=now_utc,
            )
        )
        guest = self.kipps.upsert_contact(guest)
        state = self.store.get_contact_state(guest.phone)
        self.store.update_contact_state(guest.phone, last_inbound_at=now_utc)

        # 4. Handle operational lifecycle events (payment_success, stay_completed)
        if payload.event_type == "payment_success":
            return self._handle_payment_success(guest, payload, now_utc, start_perf)

        if payload.event_type == "stay_completed":
            return self._handle_stay_completed(guest, payload, now_utc, start_perf)

        # 5. Human takeover guard: AI remains silent until released by host
        if state["human_takeover"]:
            self.store.record_event(
                now_utc,
                guest.phone,
                "ai_silenced_takeover",
                f"AI silent during human takeover for message: {text[:80]}",
                stage=guest.status.value,
            )
            return WebhookResponse(
                status="ignored_human_takeover",
                message_id=payload.message_id,
                stage=guest.status,
                human_takeover=True,
                notes=["Human takeover active; AI did not reply"],
            )

        # 6. Handle Handoff Menu quick-reply buttons
        if payload.event_type == "button_reply":
            choice = payload.button_id or payload.button_title or text
            reply, takeover = self.escalation.handle_handoff_choice(
                guest=guest,
                choice_id_or_title=choice,
                now_utc=now_utc,
            )
            updated = self.kipps.get_contact(guest.phone) or guest
            return WebhookResponse(
                status="handoff_choice_handled",
                message_id=payload.message_id,
                stage=updated.status,
                reply_sent=reply,
                escalated=updated.status == Stage.ESCALATED,
                human_takeover=takeover,
            )

        # 7. Deterministic STOP / unsubscribe rule
        if is_stop_or_unsubscribe(text):
            self.kipps.update_stage(guest.phone, Stage.LOST, reason="Guest opted out (STOP)")
            self.kipps.add_tag(guest.phone, "OPTED_OUT")
            self.store.update_contact_state(guest.phone, opted_out=True)
            cancelled = self.followups.cancel_all_for_guest(guest.phone)
            reply = localize(guest.language, "stopped")
            self.kipps.send_whatsapp(guest.phone, reply)
            self.store.record_event(
                now_utc,
                guest.phone,
                "opted_out",
                f"Guest opted out; cancelled {cancelled} follow-up(s)",
                stage=Stage.LOST.value,
            )
            return WebhookResponse(
                status="opted_out",
                message_id=payload.message_id,
                stage=Stage.LOST,
                reply_sent=reply,
                notes=[f"Cancelled {cancelled} follow-ups"],
            )

        # 8. Security: prompt-injection check before business actions
        injection_match = detect_prompt_injection(text)
        if injection_match:
            reply = localize(guest.language, "injection_refusal", property_name=self.prop.name)
            self.kipps.send_whatsapp(guest.phone, reply)
            self.store.record_event(
                now_utc,
                guest.phone,
                "security_prompt_injection",
                injection_match,
                stage=guest.status.value,
                response_time_ms=(time.perf_counter() - start_perf) * 1000,
            )
            return WebhookResponse(
                status="prompt_injection_refused",
                message_id=payload.message_id,
                stage=guest.status,
                reply_sent=reply,
                notes=["Blocked prompt injection attempt"],
            )

        # 9. DECIDE: initial classification & slot extraction
        decision = self.brain.decide(
            prop=self.prop,
            guest=guest,
            text=text,
            tool_results={},
            now_utc=now_utc,
        )

        # Merge extracted fields onto Kipps Contact
        guest_updates: dict[str, Any] = {"language": decision.language or guest.language}
        if decision.extracted.check_in:
            guest_updates["check_in"] = decision.extracted.check_in
        if decision.extracted.check_out:
            guest_updates["check_out"] = decision.extracted.check_out
        if decision.extracted.guests:
            guest_updates["guests"] = decision.extracted.guests
        if decision.extracted.budget:
            guest_updates["budget"] = decision.extracted.budget
        if decision.extracted.name:
            guest_updates["name"] = decision.extracted.name
        guest = self.kipps.upsert_contact(guest.model_copy(update=guest_updates))

        # Track hesitation & repeated failed topics
        state = self.store.get_contact_state(guest.phone)
        if decision.intent == "discount" or any(
            w in text.lower() for w in ("expensive", "costly", "think about it", "budget tight")
        ):
            state = self.store.update_contact_state(
                guest.phone,
                hesitation_count=int(state["hesitation_count"]) + 1,
            )

        if decision.confidence < 0.6:
            failures = dict(state.get("topic_failures", {}))
            topic = decision.intent or "general"
            failures[topic] = int(failures.get(topic, 0)) + 1
            state = self.store.update_contact_state(guest.phone, topic_failures=failures)

        # Check availability if dates are present
        avail: dict[str, Any] | None = None
        if guest.check_in and guest.check_out:
            avail = self.availability.check(guest.check_in, guest.check_out)

        # 10. ESCALATE: Deterministic escalation rules
        should_escalate, esc_reason = evaluate_escalation(
            decision=decision,
            raw_text=text,
            guest=guest,
            state=state,
            max_group_threshold=self.settings.escalation_group_threshold,
            max_discount_percent=self.settings.max_discount_percent,
            dates_are_slow=bool(avail["is_slow"]) if avail else False,
        )
        if should_escalate:
            esc_res = self.escalation.escalate(
                guest=guest,
                reason=esc_reason,
                latest_message=text,
                now_utc=now_utc,
                send_menu=True,
            )
            self.store.record_event(
                now_utc,
                guest.phone,
                "reply_sent",
                "Escalated to host and sent handoff menu",
                stage=Stage.ESCALATED.value,
                response_time_ms=(time.perf_counter() - start_perf) * 1000,
            )
            return WebhookResponse(
                status="escalated",
                message_id=payload.message_id,
                stage=Stage.ESCALATED,
                reply_sent=localize(guest.language, "escalation_handoff", host_name=self.settings.host_name),
                escalated=True,
                buttons_sent=esc_res["buttons_sent"],
                notes=[esc_reason],
            )

        # 11. ACT & FOLLOW-UP: Availability -> Quote -> Payment Link
        tool_results: dict[str, Any] = {}
        if avail is not None:
            tool_results["availability"] = avail

        wants_payment_link = (
            guest.status == Stage.QUOTED
            and any(
                w in text.lower()
                for w in ("yes", "book", "confirm", "payment", "link", "pay", "lock", "proceed", "haan", "bhej")
            )
        )

        if avail and avail["available"] and guest.guests:
            quote = self.pricing.calculate_quote(
                self.prop,
                guest.check_in,
                guest.check_out,
                guest.guests,
                discount_percent=guest.discount_percent,
            )
            tool_results["quote"] = quote

            if wants_payment_link:
                pay = self.payments.create_payment_link(guest, self.prop, quote["advance_inr"])
                tool_results["payment_link"] = pay["payment_link"]
                guest = self.kipps.upsert_contact(
                    guest.model_copy(
                        update={
                            "quoted_price": quote["total_inr"],
                            "payment_link": pay["payment_link"],
                            "status": Stage.PAYMENT_SENT,
                        }
                    )
                )
                self.kipps.update_stage(guest.phone, Stage.PAYMENT_SENT)
                self.kipps.add_tag(guest.phone, "PAYMENT_SENT")
                self.followups.schedule_quote_followups(guest.phone, now_utc)
            elif guest.status == Stage.NEW or guest.quoted_price != quote["total_inr"]:
                guest = self.kipps.upsert_contact(
                    guest.model_copy(
                        update={
                            "quoted_price": quote["total_inr"],
                            "status": Stage.QUOTED,
                        }
                    )
                )
                self.kipps.update_stage(guest.phone, Stage.QUOTED)
                self.kipps.add_tag(guest.phone, "QUOTED")
                if self.voice.is_high_value(guest):
                    self.kipps.add_tag(guest.phone, "HIGH_VALUE")
                self.followups.schedule_quote_followups(guest.phone, now_utc)

        # Ground final reply using tool results
        final_decision = (
            self.brain.decide(
                prop=self.prop,
                guest=guest,
                text=text,
                tool_results=tool_results,
                now_utc=now_utc,
            )
            if tool_results
            else decision
        )

        self.kipps.send_whatsapp(guest.phone, final_decision.reply)
        self.store.update_contact_state(guest.phone, last_outbound_at=now_utc)
        elapsed_ms = round((time.perf_counter() - start_perf) * 1000, 2)
        self.store.record_event(
            now_utc,
            guest.phone,
            "reply_sent",
            f"Intent={final_decision.intent} Lang={final_decision.language} Conf={final_decision.confidence:.2f}",
            stage=guest.status.value,
            response_time_ms=elapsed_ms,
        )
        return WebhookResponse(
            status="processed",
            message_id=payload.message_id,
            stage=guest.status,
            reply_sent=final_decision.reply,
        )

    def _handle_payment_success(
        self,
        guest: Guest,
        payload: Message,
        now_utc: Any,
        start_perf: float,
    ) -> WebhookResponse:
        if guest.check_in and guest.check_out:
            self.availability.mark_booked(guest.check_in, guest.check_out)
        booking_ref = payload.metadata.get("booking_reference") or f"BK-{payload.message_id[-6:].upper()}"
        guest = self.kipps.upsert_contact(
            guest.model_copy(
                update={
                    "status": Stage.BOOKED,
                    "booking_reference": booking_ref,
                }
            )
        )
        self.kipps.update_stage(guest.phone, Stage.BOOKED)
        self.kipps.add_tag(guest.phone, "BOOKED")
        self.followups.schedule_booking_followups(guest, now_utc)

        reply = localize(
            guest.language,
            "booked_confirmed",
            property_name=self.prop.name,
            check_in=guest.check_in or "",
            check_out=guest.check_out or "",
            booking_ref=booking_ref,
            check_in_time=self.prop.check_in_time,
        )
        self.kipps.send_whatsapp(guest.phone, reply)
        self.store.record_event(
            now_utc,
            guest.phone,
            "booking_confirmed",
            f"Booking {booking_ref} confirmed; check-in & review follow-ups scheduled",
            stage=Stage.BOOKED.value,
            response_time_ms=(time.perf_counter() - start_perf) * 1000,
        )
        return WebhookResponse(
            status="booked",
            message_id=payload.message_id,
            stage=Stage.BOOKED,
            reply_sent=reply,
        )

    def _handle_stay_completed(
        self,
        guest: Guest,
        payload: Message,
        now_utc: Any,
        start_perf: float,
    ) -> WebhookResponse:
        self.kipps.update_stage(guest.phone, Stage.STAYED)
        reply = localize(
            guest.language,
            "review_request",
            property_name=self.prop.name,
            name=guest.name or "there",
        )
        self.kipps.send_whatsapp(guest.phone, reply)
        self.kipps.add_tag(guest.phone, "REPEAT_GUEST")
        updated = self.kipps.update_stage(guest.phone, Stage.REPEAT_GUEST)
        self.store.record_event(
            now_utc,
            guest.phone,
            "post_stay_review",
            "Sent review request and promoted contact to REPEAT_GUEST",
            stage=Stage.REPEAT_GUEST.value,
            response_time_ms=(time.perf_counter() - start_perf) * 1000,
        )
        return WebhookResponse(
            status="repeat_guest_tagged",
            message_id=payload.message_id,
            stage=updated.status if updated else Stage.REPEAT_GUEST,
            reply_sent=reply,
        )


def verify_signature(raw_body: bytes, secret: str, sig_header: str | None, secret_header: str | None) -> bool:
    """Verify HMAC-SHA256 X-Kipps-Signature or constant-time X-Webhook-Secret."""
    if secret_header and hmac.compare_digest(secret_header, secret):
        return True
    if sig_header:
        provided = sig_header.removeprefix("sha256=").strip()
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(provided, expected)
    return False


def create_app(container: HostPilotContainer | None = None) -> FastAPI:
    """FastAPI application factory (accepts injected container for testing/simulation)."""
    state_container = container or HostPilotContainer(get_settings())

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        state_container.followups.start_scheduler()
        try:
            yield
        finally:
            state_container.followups.stop_scheduler()

    app = FastAPI(
        title="HostPilot",
        description="Autonomous WhatsApp booking agent for homestay/villa hosts in India",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.container = state_container

    async def require_webhook_security(
        request: Request,
        x_kipps_signature: str | None = Header(default=None),
        x_webhook_secret: str | None = Header(default=None),
    ) -> bytes:
        raw_body = await request.body()
        client_ip = request.client.host if request.client else "unknown"
        if not state_container.rate_limiter.allow(client_ip):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded",
            )
        if not verify_signature(
            raw_body,
            state_container.settings.kipps_webhook_secret,
            x_kipps_signature,
            x_webhook_secret,
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature or secret",
            )
        return raw_body

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "app": state_container.settings.app_name,
            "use_mock_kipps": state_container.settings.use_mock_kipps,
            "property": state_container.prop.property_id,
        }

    @app.post("/webhook/kipps", response_model=WebhookResponse)
    async def kipps_webhook(
        payload: Message,
        _: bytes = Depends(require_webhook_security),
    ) -> WebhookResponse:
        return state_container.handle_webhook_event(payload)

    @app.post("/api/contacts/{phone}/takeover")
    def takeover_contact(phone: str, reason: str = "Manual host takeover") -> dict[str, Any]:
        now_utc = state_container.clock.now_utc()
        state_container.escalation.activate_takeover(phone, reason, now_utc)
        return {"status": "takeover_active", "phone": redact_phone(phone)}

    @app.post("/api/contacts/{phone}/release")
    def release_contact(phone: str) -> dict[str, Any]:
        now_utc = state_container.clock.now_utc()
        state_container.escalation.release_takeover(phone, now_utc)
        return {"status": "takeover_released", "phone": redact_phone(phone)}

    @app.post("/api/followups/run")
    def run_due_followups() -> dict[str, Any]:
        executed = state_container.followups.run_due_jobs()
        return {"executed": executed}

    def _require_demo_mode() -> None:
        if not state_container.settings.use_mock_kipps and state_container.settings.app_env == "production":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo endpoints are disabled in live production mode",
            )

    @app.post("/demo/seed")
    def demo_seed(reset: bool = True) -> dict[str, Any]:
        _require_demo_mode()
        return seed_demo_scenarios(state_container, reset=reset)

    @app.post("/demo/fast-forward")
    def demo_fast_forward(hours: float = 25.0, days: float = 0.0) -> dict[str, Any]:
        _require_demo_mode()
        prev_ist = state_container.clock.now_ist().strftime("%Y-%m-%d %H:%M IST")
        new_utc = state_container.clock.advance(hours=hours, days=days)
        executed = state_container.followups.run_due_jobs()
        pending = [
            {
                "job_id": j["job_id"],
                "job_type": j["job_type"],
                "run_at": j["run_at"],
            }
            for j in state_container.store.list_jobs(status="pending")
        ]
        return {
            "status": "fast_forwarded",
            "previous_time_ist": prev_ist,
            "new_time_ist": new_utc.astimezone(IST).strftime("%Y-%m-%d %H:%M IST"),
            "executed_jobs": executed,
            "pending_jobs": pending,
        }

    @app.get("/api/dashboard")
    def dashboard_data() -> dict[str, Any]:
        contacts = state_container.kipps.list_contacts()
        stage_counts = {s.value: 0 for s in Stage}
        serialized_contacts = []
        for c in contacts:
            stage_counts[c.status.value] = stage_counts.get(c.status.value, 0) + 1
            d = c.model_dump(mode="json")
            d["masked_phone"] = redact_phone(c.phone)
            d.pop("phone", None)
            serialized_contacts.append(d)

        events = []
        for ev in state_container.store.list_events(limit=30):
            ev_copy = dict(ev)
            ev_copy["masked_phone"] = redact_phone(ev_copy.pop("phone", ""))
            events.append(ev_copy)

        return {
            "property": state_container.prop.model_dump(mode="json"),
            "use_mock_kipps": state_container.settings.use_mock_kipps,
            "stage_counts": stage_counts,
            "metrics": state_container.store.get_metrics(),
            "contacts": serialized_contacts,
            "events": events,
        }

    @app.get("/dashboard", response_class=HTMLResponse)
    @app.get("/", response_class=HTMLResponse)
    def dashboard_page() -> HTMLResponse:
        html_path = Path(__file__).resolve().parent / "dashboard" / "index.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    return app


app = create_app()
