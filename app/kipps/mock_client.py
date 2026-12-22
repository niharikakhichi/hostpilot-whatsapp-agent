"""In-memory mock KippsClient so HostPilot runs end-to-end without API keys."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from app.config import redact_phone
from app.kipps.client import KippsClient
from app.models import Guest, Stage
from app.storage import SQLiteStore

logger = logging.getLogger(__name__)


class MockKippsClient(KippsClient):
    """In-memory fake CRM + WhatsApp/Voice transport backed by SQLite snapshots."""

    def __init__(self, store: SQLiteStore | None = None) -> None:
        self._store = store
        self._contacts: dict[str, Guest] = {}
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_buttons: list[dict[str, Any]] = []
        self.voice_calls: list[dict[str, Any]] = []
        if store is not None:
            for raw in store.load_contact_snapshots():
                guest = Guest.model_validate(raw)
                self._contacts[guest.phone] = guest

    def _persist(self, guest: Guest) -> None:
        if self._store is not None:
            self._store.save_contact_snapshot(
                guest.phone,
                guest.model_dump(mode="json"),
                datetime.now(timezone.utc),
            )

    def upsert_contact(self, guest: Guest) -> Guest:
        existing = self._contacts.get(guest.phone)
        if existing is None:
            contact_id = guest.contact_id or f"kipps_mock_{uuid.uuid4().hex[:8]}"
            created = guest.model_copy(update={"contact_id": contact_id})
            self._contacts[guest.phone] = created
            self._persist(created)
            logger.info("MockKipps created contact %s (%s)", contact_id, redact_phone(guest.phone))
            return created

        merged_tags = list(dict.fromkeys([*existing.tags, *guest.tags]))
        update_data = guest.model_dump(exclude_none=True)
        update_data["contact_id"] = existing.contact_id
        update_data["tags"] = merged_tags
        if not guest.escalation_reason and existing.escalation_reason and guest.status == Stage.ESCALATED:
            update_data["escalation_reason"] = existing.escalation_reason
        updated = existing.model_copy(update=update_data)
        self._contacts[guest.phone] = updated
        self._persist(updated)
        return updated

    def update_stage(self, phone: str, stage: Stage, reason: str = "") -> Guest | None:
        existing = self._contacts.get(phone)
        if existing is None:
            return None
        updates: dict[str, Any] = {"status": stage}
        if reason:
            updates["escalation_reason"] = reason
        updated = existing.model_copy(update=updates)
        self._contacts[phone] = updated
        self._persist(updated)
        logger.info(
            "MockKipps stage update %s -> %s",
            redact_phone(phone),
            stage.value,
        )
        return updated

    def add_tag(self, phone: str, tag: str) -> Guest | None:
        existing = self._contacts.get(phone)
        if existing is None:
            return None
        if tag not in existing.tags:
            new_tags = [*existing.tags, tag]
            updated = existing.model_copy(update={"tags": new_tags})
            self._contacts[phone] = updated
            self._persist(updated)
            return updated
        return existing

    def get_contact(self, phone: str) -> Guest | None:
        return self._contacts.get(phone)

    def send_whatsapp(
        self,
        phone: str,
        message: str,
        *,
        is_template: bool = False,
        template_name: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "id": f"wamid_mock_{uuid.uuid4().hex[:10]}",
            "phone": phone,
            "message": message,
            "is_template": is_template,
            "template_name": template_name,
            "sent_at": datetime.now(timezone.utc).isoformat(),
        }
        self.sent_messages.append(payload)
        logger.info(
            "MockKipps WhatsApp -> %s (template=%s): %s",
            redact_phone(phone),
            template_name or "freeform",
            message[:80],
        )
        return payload

    def send_buttons(
        self,
        phone: str,
        message: str,
        buttons: list[dict[str, str]],
    ) -> dict[str, Any]:
        payload = {
            "id": f"btn_mock_{uuid.uuid4().hex[:10]}",
            "phone": phone,
            "message": message,
            "buttons": buttons,
            "sent_at": datetime.now(timezone.utc).isoformat(),
        }
        self.sent_buttons.append(payload)
        logger.info(
            "MockKipps Buttons -> %s: %s",
            redact_phone(phone),
            [b.get("title") for b in buttons],
        )
        return payload

    def trigger_voice_call(
        self,
        phone: str,
        script_context: dict[str, Any],
    ) -> dict[str, Any]:
        payload = {
            "call_id": f"call_mock_{uuid.uuid4().hex[:10]}",
            "phone": phone,
            "status": "queued",
            "script_context": script_context,
            "triggered_at": datetime.now(timezone.utc).isoformat(),
        }
        self.voice_calls.append(payload)
        logger.info("MockKipps Voice Call -> %s", redact_phone(phone))
        return payload

    def list_contacts(self) -> list[Guest]:
        return list(self._contacts.values())

    def reset(self) -> None:
        """Clear in-memory mock contacts and logs (used by /demo/seed)."""
        self._contacts.clear()
        self.sent_messages.clear()
        self.sent_buttons.clear()
        self.voice_calls.clear()
