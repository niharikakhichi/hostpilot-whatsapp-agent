"""Real Kipps Contacts client for HostPilot (based on the live API response shape)."""
import os
import httpx
from dotenv import load_dotenv

load_dotenv(override=True)

BASE = os.getenv("KIPPS_BASE_URL", "https://backend.kipps.ai")
KEY = os.getenv("KIPPS_API_KEY", "").strip()
PREFIX = "Api-Key "   # confirmed working format
STAGES = ["NEW", "QUOTED", "PAYMENT_SENT", "BOOKED", "STAYED", "REPEAT_GUEST", "ESCALATED", "LOST"]


class KippsContacts:
    def __init__(self):
        if not KEY:
            raise RuntimeError("KIPPS_API_KEY missing in .env")
        self.http = httpx.Client(base_url=BASE, timeout=20)

    def _headers(self):
        return {"Authorization": f"{PREFIX}{KEY}", "Content-Type": "application/json"}

    def _request(self, method, path, **kw):
        r = self.http.request(method, path, headers=self._headers(), **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"Kipps {method} {path} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.text else {}
    @staticmethod
    def norm_phone(phone: str) -> str:
        digits = "".join(c for c in phone if c.isdigit())
        return "+" + digits

    def find(self, phone: str):
        """Find a contact by phone number (walks the paginated list)."""
        target = self.norm_phone(phone)
        path = "/api/v1/contacts/contacts/"
        while path:
            data = self._request("GET", path)
            for c in data.get("results", []):
                if self.norm_phone(c.get("phone_number", "")) == target:
                    return c
            nxt = data.get("next")
            path = nxt.replace(BASE, "") if nxt else None
        return None

    def upsert(self, phone, name="", fields=None, tags=None):
        fields = {k: str(v) for k, v in (fields or {}).items() if v is not None}
        existing = self.find(phone)
        first, _, last = (name or "Guest").partition(" ")
        if existing:
            merged = {**(existing.get("custom_fields") or {}), **fields}
            body = {"custom_fields": merged}
            if tags is not None:
                body["tags"] = tags
            return self._request("PATCH", f"/api/v1/contacts/contacts/{existing['id']}/", json=body)
        body = {
            "first_name": first, "last_name": last or "-",
            "phone_number": self.norm_phone(phone),
            "custom_fields": {"stage": "NEW", **fields},
            "tags": tags or [],
        }
        return self._request("POST", "/api/v1/contacts/contacts/", json=body)

    def update_stage(self, phone, stage):
        assert stage in STAGES, f"unknown stage {stage}"
        return self.upsert(phone, fields={"stage": stage})