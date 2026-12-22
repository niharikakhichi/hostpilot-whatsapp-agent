"""Abstract KippsClient interface.

All HostPilot services depend exclusively on this interface so mock and real
Kipps implementations can be swapped cleanly via USE_MOCK_KIPPS.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from app.models import Guest, Stage


class KippsClient(ABC):
    """Interface for Kipps Contacts CRM, WhatsApp Agent, and Voice Calls."""

    @abstractmethod
    def upsert_contact(self, guest: Guest) -> Guest:
        """Create or update a guest contact with all custom fields."""

    @abstractmethod
    def update_stage(self, phone: str, stage: Stage, reason: str = "") -> Guest | None:
        """Transition a contact's lifecycle stage (and optional escalation reason)."""

    @abstractmethod
    def add_tag(self, phone: str, tag: str) -> Guest | None:
        """Attach a tag (e.g. REPEAT_GUEST, HIGH_VALUE, OPTED_OUT) to a contact."""

    @abstractmethod
    def get_contact(self, phone: str) -> Guest | None:
        """Retrieve a contact record by phone number."""

    @abstractmethod
    def send_whatsapp(
        self,
        phone: str,
        message: str,
        *,
        is_template: bool = False,
        template_name: str | None = None,
    ) -> dict[str, Any]:
        """Send a WhatsApp message (free-form inside 24h window or template outside)."""

    @abstractmethod
    def send_buttons(
        self,
        phone: str,
        message: str,
        buttons: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Send an interactive WhatsApp quick-reply button menu."""

    @abstractmethod
    def trigger_voice_call(
        self,
        phone: str,
        script_context: dict[str, Any],
    ) -> dict[str, Any]:
        """Initiate an outbound Kipps AI voice call to the guest."""

    def list_contacts(self) -> list[Guest]:
        """List contacts for dashboard views (optional override)."""
        return []
