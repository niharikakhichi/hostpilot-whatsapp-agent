"""Host escalation alerts (Slack/WhatsApp), 3-line summary, handoff menu, and takeover state."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from app.agent.languages import localize
from app.config import Settings, redact_phone
from app.kipps.client import KippsClient
from app.models import Guest, Stage
from app.storage import SQLiteStore

logger = logging.getLogger(__name__)

HANDOFF_BUTTONS = [
    {"id": "handoff_call_now", "title": "Host calls me now"},
    {"id": "handoff_call_later", "title": "Call me later"},
    {"id": "handoff_keep_chatting", "title": "Keep chatting"},
]


class EscalationService:
    """Coordinates host notifications, guest handoff buttons, and human takeover."""

    def __init__(
        self,
        settings: Settings,
        kipps: KippsClient,
        store: SQLiteStore,
    ) -> None:
        self.settings = settings
        self.kipps = kipps
        self.store = store
        self.slack_alerts: list[dict[str, Any]] = []

    def build_three_line_summary(
        self,
        guest: Guest,
        reason: str,
        latest_message: str,
    ) -> str:
        """Build a concise 3-line escalation summary for the host."""
        line1 = (
            f"[HostPilot Escalation] Guest: {guest.name or 'Unknown'} "
            f"({redact_phone(guest.phone)}) | Reason: {reason}"
        )
        line2 = (
            f"Stay: {guest.check_in or '?'} to {guest.check_out or '?'} | "
            f"Guests: {guest.guests or '?'} | Quote: Rs.{guest.quoted_price or 0:,.0f} | Lang: {guest.language}"
        )
        snippet = latest_message.strip().replace("\n", " ")[:140]
        line3 = f"Latest message: \"{snippet}\""
        return f"{line1}\n{line2}\n{line3}"

    def escalate(
        self,
        *,
        guest: Guest,
        reason: str,
        latest_message: str,
        now_utc: datetime,
        send_menu: bool = True,
    ) -> dict[str, Any]:
        """Update contact to ESCALATED, alert host via Slack/WhatsApp, and send handoff menu."""
        summary = self.build_three_line_summary(guest, reason, latest_message)

        updated_guest = guest.model_copy(
            update={"status": Stage.ESCALATED, "escalation_reason": reason}
        )
        self.kipps.upsert_contact(updated_guest)
        self.kipps.update_stage(guest.phone, Stage.ESCALATED, reason=reason)
        self.kipps.add_tag(guest.phone, "ESCALATED")

        # Slack webhook alert (live only when not mock and URL provided)
        alert_record = {
            "phone": guest.phone,
            "reason": reason,
            "summary": summary,
            "sent_at": now_utc.isoformat(),
        }
        self.slack_alerts.append(alert_record)
        if not self.settings.use_mock_kipps and self.settings.slack_webhook_url:
            try:
                httpx.post(
                    self.settings.slack_webhook_url,
                    json={"text": summary},
                    timeout=8.0,
                ).raise_for_status()
            except Exception as exc:
                logger.warning("Slack webhook delivery failed: %s", exc)

        # Optional WhatsApp alert to host
        if self.settings.host_whatsapp_phone:
            self.kipps.send_whatsapp(
                self.settings.host_whatsapp_phone,
                summary,
                is_template=False,
            )

        # Send quick-reply Handoff Menu to guest
        buttons_sent: list[str] = []
        if send_menu:
            prompt_msg = localize(
                guest.language,
                "escalation_handoff",
                host_name=self.settings.host_name,
            )
            self.kipps.send_buttons(guest.phone, prompt_msg, HANDOFF_BUTTONS)
            buttons_sent = [b["title"] for b in HANDOFF_BUTTONS]

        self.store.record_event(
            now_utc,
            guest.phone,
            "escalation",
            f"{reason} | {summary.splitlines()[0]}",
            stage=Stage.ESCALATED.value,
        )

        return {
            "summary": summary,
            "buttons_sent": buttons_sent,
        }

    def handle_handoff_choice(
        self,
        *,
        guest: Guest,
        choice_id_or_title: str,
        now_utc: datetime,
    ) -> tuple[str, bool]:
        """Handle guest selection from the Handoff Menu. Returns (reply, human_takeover)."""
        norm = choice_id_or_title.strip().lower()

        if "now" in norm or norm == "handoff_call_now":
            self.activate_takeover(guest.phone, "Guest selected: Host calls me now", now_utc)
            self.store.update_contact_state(guest.phone, callback_preference="call_now")
            self.kipps.add_tag(guest.phone, "CALL_NOW_REQUESTED")
            if self.settings.host_whatsapp_phone:
                self.kipps.send_whatsapp(
                    self.settings.host_whatsapp_phone,
                    f"URGENT CALLBACK REQUESTED: {guest.name or 'Guest'} ({redact_phone(guest.phone)}) chose 'Host calls me now'.",
                )
            reply = (
                f"Got it! I've alerted {self.settings.host_name} for an immediate call, "
                "and paused automated replies so the host can speak with you directly."
            )
            self.kipps.send_whatsapp(guest.phone, reply)
            return reply, True

        if "later" in norm or norm == "handoff_call_later":
            self.activate_takeover(guest.phone, "Guest selected: Call me later", now_utc)
            self.store.update_contact_state(guest.phone, callback_preference="call_later")
            self.kipps.add_tag(guest.phone, "CALLBACK_LATER")
            if self.settings.host_whatsapp_phone:
                self.kipps.send_whatsapp(
                    self.settings.host_whatsapp_phone,
                    f"CALLBACK SCHEDULED: {guest.name or 'Guest'} ({redact_phone(guest.phone)}) chose 'Call me later'.",
                )
            reply = (
                f"No problem! {self.settings.host_name} has your summary and will call you back later today. "
                "Automated replies are paused until the host connects with you."
            )
            self.kipps.send_whatsapp(guest.phone, reply)
            return reply, True

        # "Keep chatting"
        self.store.update_contact_state(
            guest.phone,
            human_takeover=False,
            callback_preference="keep_chatting",
        )
        self.store.record_event(
            now_utc,
            guest.phone,
            "handoff_keep_chatting",
            "Guest chose to keep chatting with AI",
            stage=guest.status.value,
        )
        reply = "Sure, I'm right here! Tell me what else you'd like to check for your stay."
        self.kipps.send_whatsapp(guest.phone, reply)
        return reply, False

    def activate_takeover(self, phone: str, reason: str, now_utc: datetime) -> None:
        """Pause AI replies for this contact until a human releases takeover."""
        self.store.update_contact_state(phone, human_takeover=True)
        self.kipps.add_tag(phone, "HUMAN_TAKEOVER")
        self.store.record_event(
            now_utc,
            phone,
            "human_takeover",
            reason,
            stage=Stage.ESCALATED.value,
        )

    def release_takeover(self, phone: str, now_utc: datetime) -> None:
        """Release human takeover so the AI can resume handling the contact."""
        self.store.update_contact_state(phone, human_takeover=False)
        self.store.record_event(
            now_utc,
            phone,
            "takeover_released",
            "Host released conversation back to HostPilot AI",
        )
