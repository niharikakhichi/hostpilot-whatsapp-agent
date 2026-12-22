"""Real Kipps client: Contacts CRM (live API) + WhatsApp templates.

Auth format confirmed on a live account: Authorization: Api-Key <key>
Custom fields match the Kipps account: stage, checkin_date, checkout_date,
guest_count, preferred_language, property_name, special_requests, stay_count, budget.
Free-form WhatsApp send, buttons and direct voice calls are not in the public
API, so they fall back to clearly logged mock behaviour.
"""

from __future__ import annotations

import logging
import re
import ssl
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import Settings, redact_phone
from app.kipps.client import KippsClient
from app.models import Guest, Stage

logger = logging.getLogger(__name__)


def _digits_only(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


def _plus_phone(phone: str) -> str:
    return "+" + _digits_only(phone)


def _split_name(full_name: str | None) -> tuple[str, str]:
    if not full_name or not full_name.strip():
        return "Guest", "-"
    parts = full_name.strip().split(maxsplit=1)
    return parts[0][:255], (parts[1][:255] if len(parts) > 1 else "-")


class RealKippsClient(KippsClient):
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._base_url = settings.kipps_base_url.rstrip("/")
        self._access_token: str | None = None
        self._org_id: str | None = getattr(settings, "kipps_organization_id", None) or None
        self._http = httpx.Client(
            base_url=self._base_url,
            verify=ssl.create_default_context(),
            timeout=20.0,
        )

    # ---------- auth ----------
    def _login(self) -> None:
        resp = self._http.post(
            "/api/login/",
            json={"username": self._settings.kipps_email, "password": self._settings.kipps_password},
        )
        resp.raise_for_status()
        self._access_token = resp.json()["access"]

    def _headers(self) -> dict[str, str]:
        key = (self._settings.kipps_api_key or "").strip()
        if key:
            auth = f"Api-Key {key}"
        else:
            if not self._access_token:
                if not (self._settings.kipps_email and self._settings.kipps_password):
                    raise RuntimeError("Set KIPPS_API_KEY (or KIPPS_EMAIL + KIPPS_PASSWORD) in .env")
                self._login()
            auth = f"Bearer {self._access_token}"
        headers = {"Authorization": auth, "Content-Type": "application/json"}
        if self._org_id:
            headers["X-Organization-ID"] = self._org_id
        return headers

    def _request(self, method: str, path: str, *, params: dict | None = None,
                 json_body: dict | None = None) -> Any:
        resp = self._http.request(method, path, params=params, json=json_body,
                                  headers=self._headers())
        if resp.status_code >= 400:
            raise RuntimeError(f"Kipps {method} {path} -> {resp.status_code}: {resp.text[:300]}")
        return resp.json() if resp.content else {}

    # ---------- helpers ----------
    def _find_raw_contact(self, phone: str) -> dict[str, Any] | None:
        target = _digits_only(phone)
        if not target:
            return None
        tail = target[-10:]
        data = self._request("GET", "/api/v1/contacts/contacts/",
                             params={"search": tail, "page_size": 25})
        results = data.get("results", []) if isinstance(data, dict) else []
        for item in results:
            d = _digits_only(item.get("phone_number", ""))
            if d == target or d.endswith(tail):
                return item
        return None

    @staticmethod
    def _tag_names(raw_tags: Any) -> list[str]:
        names: list[str] = []
        for t in raw_tags or []:
            if isinstance(t, dict) and t.get("name"):
                names.append(str(t["name"]))
            elif isinstance(t, str) and t:
                names.append(t)
        return list(dict.fromkeys(names))

    def _to_guest(self, raw: dict[str, Any], fallback_phone: str = "") -> Guest:
        cf = raw.get("custom_fields") if isinstance(raw.get("custom_fields"), dict) else {}
        name = " ".join(p for p in (raw.get("first_name"), raw.get("last_name")) if p and p != "-").strip() or None
        try:
            stage = Stage(str(cf.get("stage") or Stage.NEW.value))
        except ValueError:
            stage = Stage.NEW

        def to_int(v):
            try:
                return int(float(v))
            except (TypeError, ValueError):
                return None

        def to_float(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        return Guest(
            contact_id=str(raw["id"]) if raw.get("id") else None,
            name=name,
            phone=raw.get("phone_number") or fallback_phone,
            language=str(cf.get("preferred_language") or "en"),
            property_id="villa-saffron-lonavala",
            check_in=cf.get("checkin_date"),
            check_out=cf.get("checkout_date"),
            guests=to_int(cf.get("guest_count")),
            budget=to_float(cf.get("budget")),
            quoted_price=None,
            status=stage,
            last_message_at=None,
            escalation_reason=str(cf.get("special_requests") or ""),
            tags=self._tag_names(raw.get("tags")),
            discount_percent=0.0,
            payment_link=None,
            booking_reference=None,
        )

    @staticmethod
    def _custom_fields(guest: Guest, existing: dict[str, Any] | None = None) -> dict[str, Any]:
        merged = dict(existing) if isinstance(existing, dict) else {}
        mapped = {
            "stage": guest.status.value,
            "checkin_date": guest.check_in,
            "checkout_date": guest.check_out,
            "guest_count": guest.guests,
            "preferred_language": guest.language,
            "property_name": "Saffron Hills Villa",
            "budget": guest.budget,
        }
        for k, v in mapped.items():
            if v is not None and v != "":
                merged[k] = str(v)
        if guest.escalation_reason:
            merged["special_requests"] = guest.escalation_reason
        merged.setdefault("stay_count", "0")
        return merged

    # ---------- contacts ----------
    def upsert_contact(self, guest: Guest) -> Guest:
        existing = self._find_raw_contact(guest.phone)
        first, last = _split_name(guest.name)

        if existing is None:
            payload = {
                "phone_number": _plus_phone(guest.phone),
                "first_name": first,
                "last_name": last,
                "tags": list(dict.fromkeys(guest.tags)),
                "custom_fields": self._custom_fields(guest),
            }
            created = self._request("POST", "/api/v1/contacts/contacts/", json_body=payload)
            logger.info("Kipps created contact %s", redact_phone(guest.phone))
            if isinstance(created, dict) and created.get("id"):
                return self._to_guest(created, guest.phone)
            return self.get_contact(guest.phone) or guest

        tags = list(dict.fromkeys([*self._tag_names(existing.get("tags")), *guest.tags]))
        body: dict[str, Any] = {
            "tags": tags,
            "custom_fields": self._custom_fields(guest, existing.get("custom_fields")),
        }
        if guest.name:
            body["first_name"], body["last_name"] = first, last
        self._request("PATCH", f"/api/v1/contacts/contacts/{existing['id']}/", json_body=body)
        logger.info("Kipps updated contact %s", redact_phone(guest.phone))
        return self.get_contact(guest.phone) or guest

    def update_stage(self, phone: str, stage: Stage, reason: str = "") -> Guest | None:
        existing = self._find_raw_contact(phone)
        if existing is None:
            return None
        cf = dict(existing.get("custom_fields") or {})
        cf["stage"] = stage.value
        if reason:
            cf["special_requests"] = reason
        self._request("PATCH", f"/api/v1/contacts/contacts/{existing['id']}/",
                      json_body={"custom_fields": cf})
        logger.info("Kipps stage %s -> %s", redact_phone(phone), stage.value)
        return self.get_contact(phone)

    def add_tag(self, phone: str, tag: str) -> Guest | None:
        existing = self._find_raw_contact(phone)
        if existing is None:
            return None
        current = self._tag_names(existing.get("tags"))
        if tag not in current:
            try:
                self._request("POST", "/api/v1/contacts/tags/", json_body={"name": tag})
            except RuntimeError:
                pass  # tag probably exists already
            self._request("PATCH", f"/api/v1/contacts/contacts/{existing['id']}/",
                          json_body={"tags": [*current, tag]})
        return self.get_contact(phone)

    def get_contact(self, phone: str) -> Guest | None:
        raw = self._find_raw_contact(phone)
        return self._to_guest(raw, phone) if raw else None

    def list_contacts(self) -> list[Guest]:
        try:
            data = self._request("GET", "/api/v1/contacts/contacts/", params={"page_size": 50})
            return [self._to_guest(i) for i in data.get("results", [])]
        except Exception as exc:
            logger.warning("Failed to list Kipps contacts: %s", exc)
            return []

    # ---------- WhatsApp / voice ----------
    def list_whatsapp_agents(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/integrations/external/whatsapp/agents/")
        return res if isinstance(res, list) else []

    def list_whatsapp_templates(self, agent_uuid: str | None = None) -> list[dict[str, Any]]:
        params = {"agent_uuid": agent_uuid} if agent_uuid else None
        res = self._request("GET", "/integrations/external/whatsapp/templates/", params=params)
        return res if isinstance(res, list) else []

    def send_whatsapp(self, phone: str, message: str, *, is_template: bool = False,
                      template_name: str | None = None) -> dict[str, Any]:
        if is_template and template_name:
            payload: dict[str, Any] = {
                "to": phone,
                "template_name": template_name,
                "parameters": {"message": message},
            }
            if self._settings.kipps_agent_id:
                payload["agent_uuid"] = self._settings.kipps_agent_id
            if self._settings.kipps_whatsapp_number:
                payload["whatsapp_number"] = self._settings.kipps_whatsapp_number
                endpoint = "/integrations/whatsapp-agent/send-template/"
            else:
                endpoint = "/integrations/external/whatsapp/send-template/"
            return self._request("POST", endpoint, json_body=payload)

        logger.warning("No free-form WhatsApp send in Kipps API; mock fallback for %s",
                       redact_phone(phone))
        return {"status": "mock_fallback", "phone": redact_phone(phone), "message": message,
                "sent_at": datetime.now(timezone.utc).isoformat()}

    def send_buttons(self, phone: str, message: str, buttons: list[dict[str, str]]) -> dict[str, Any]:
        logger.warning("No interactive buttons endpoint in Kipps API; mock fallback for %s",
                       redact_phone(phone))
        return {"status": "mock_fallback", "phone": redact_phone(phone),
                "buttons": [b.get("title") for b in buttons],
                "sent_at": datetime.now(timezone.utc).isoformat()}

    def trigger_voice_call(self, phone: str, script_context: dict[str, Any]) -> dict[str, Any]:
        uuid = self._settings.kipps_voice_campaign_uuid
        if uuid:
            return self._request("POST", f"/campaign/webhook/{uuid}/inbound/",
                                 json_body={"phone_number": phone, **script_context})
        logger.warning("No direct voice-call endpoint and no campaign UUID; mock fallback for %s",
                       redact_phone(phone))
        return {"status": "mock_fallback", "phone": redact_phone(phone),
                "triggered_at": datetime.now(timezone.utc).isoformat()}