"""Offline contract tests for RealKippsClient against the Kipps OpenAPI schema."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import Settings  # noqa: E402
from app.kipps.real_client import RealKippsClient  # noqa: E402
from app.models import Guest, Stage  # noqa: E402


def test_real_client_auth_401_refresh_and_contacts_crud() -> None:
    calls: list[tuple[str, str]] = []
    login_count = 0
    contact_store: dict[str, dict] = {}
    force_401_once = {"flag": True}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_count
        calls.append((request.method, request.url.path))
        path = request.url.path

        if path == "/api/login/":
            login_count += 1
            return httpx.Response(
                200,
                json={"access": f"jwt_access_{login_count}", "refresh": "jwt_refresh_1"},
            )

        if path == "/tenant/organizations/":
            return httpx.Response(
                200,
                json=[{"id": "11111111-1111-1111-1111-111111111111", "name": "Demo Org"}],
            )

        if path == "/api/v1/contacts/contacts/" and request.method == "GET":
            if force_401_once["flag"]:
                force_401_once["flag"] = False
                return httpx.Response(401, json={"detail": "Token expired"})
            search = request.url.params.get("search", "")
            matches = [c for c in contact_store.values() if search in c["phone_number"]]
            return httpx.Response(200, json={"count": len(matches), "results": matches})

        if path == "/api/v1/contacts/contacts/" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            cid = "22222222-2222-2222-2222-222222222222"
            record = {
                "id": cid,
                "first_name": body.get("first_name"),
                "last_name": body.get("last_name"),
                "phone_number": body["phone_number"],
                "tags": [{"id": "t1", "name": t} for t in body.get("tags", [])],
                "custom_fields": body.get("custom_fields", {}),
                "source": body.get("source"),
            }
            contact_store[cid] = record
            return httpx.Response(201, json=body)

        if path.startswith("/api/v1/contacts/contacts/") and request.method == "PATCH":
            cid = path.rstrip("/").split("/")[-1]
            body = json.loads(request.content.decode("utf-8"))
            rec = contact_store[cid]
            if "tags" in body:
                rec["tags"] = [{"id": f"t_{i}", "name": t} for i, t in enumerate(body["tags"])]
            if "custom_fields" in body:
                rec["custom_fields"] = body["custom_fields"]
            if "first_name" in body:
                rec["first_name"] = body["first_name"]
            if "last_name" in body:
                rec["last_name"] = body["last_name"]
            return httpx.Response(200, json=rec)

        if path == "/api/v1/contacts/tags/" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(201, json={"id": "t_new", "name": body["name"]})

        if path == "/integrations/external/whatsapp/send-template/" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(200, json={"status": "sent", "to": body["to"], "template_name": body["template_name"]})

        return httpx.Response(404, json={"detail": "Not found"})

    settings = Settings(
        use_mock_kipps=False,
        kipps_base_url="https://backend.kipps.ai",
        kipps_email="host@example.com",
        kipps_password="secret-password",
        kipps_agent_id="33333333-3333-3333-3333-333333333333",
    )
    client = RealKippsClient(settings)
    client._http = httpx.Client(
        base_url="https://backend.kipps.ai",
        transport=httpx.MockTransport(handler),
    )

    guest = Guest(
        name="Test Guest",
        phone="919999900001",
        language="en",
        check_in="2027-01-10",
        check_out="2027-01-12",
        guests=4,
        quoted_price=25000.0,
        status=Stage.NEW,
        last_message_at=datetime.now(timezone.utc),
    )
    created = client.upsert_contact(guest)
    assert created.contact_id == "22222222-2222-2222-2222-222222222222"
    assert login_count == 2  # initial login + automatic 401 refresh

    updated = client.update_stage("919999900001", Stage.QUOTED)
    assert updated is not None and updated.status == Stage.QUOTED

    tagged = client.add_tag("919999900001", "HOSTPILOT_LIVE_TEST")
    assert tagged is not None and "HOSTPILOT_LIVE_TEST" in tagged.tags

    # Supported template send vs unsupported freeform/buttons/voice mock fallbacks
    tpl_res = client.send_whatsapp("919999900001", "Hello", is_template=True, template_name="quote_nudge_24h")
    assert tpl_res["status"] == "sent"

    free_res = client.send_whatsapp("919999900001", "Freeform test", is_template=False)
    assert free_res["status"] == "mock_fallback"

    btn_res = client.send_buttons("919999900001", "Choose", [{"id": "1", "title": "Call me later"}])
    assert btn_res["status"] == "mock_fallback"

    voice_res = client.trigger_voice_call("919999900001", {"goal": "Follow up"})
    assert voice_res["status"] == "mock_fallback"
