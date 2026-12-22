"""Live integration smoke test against the real Kipps.AI API.

Reads credentials strictly from .env (KIPPS_BASE_URL, KIPPS_EMAIL/KIPPS_PASSWORD
or KIPPS_API_KEY). Never prints secrets or tokens.

Usage:
  python scripts/test_kipps_live.py
  python scripts/test_kipps_live.py --send-to 9198XXXXXXXX --template hello_world
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import configure_logging, get_settings, redact_phone  # noqa: E402
from app.kipps.real_client import RealKippsClient  # noqa: E402
from app.models import Guest, Stage  # noqa: E402

TEST_PHONE = "919999900001"


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Kipps.AI API smoke test")
    parser.add_argument(
        "--send-to",
        default="",
        help="Optional recipient phone number to send one WhatsApp template message.",
    )
    parser.add_argument(
        "--template",
        default="",
        help="Approved WhatsApp template name (used with --send-to).",
    )
    args = parser.parse_args()

    settings = get_settings()
    configure_logging(settings.log_level)

    has_login = bool(settings.kipps_email and settings.kipps_password)
    has_key = bool(settings.kipps_api_key)
    if not (has_login or has_key):
        print(
            "Missing Kipps credentials in .env. Set KIPPS_EMAIL + KIPPS_PASSWORD "
            "or KIPPS_API_KEY, then re-run."
        )
        return 1

    client = RealKippsClient(settings)
    print(f"Connecting to Kipps at {settings.kipps_base_url} ...")
    client.login()
    print("Auth OK.")

    # 1. Create or update ONE test contact
    guest = Guest(
        name="HostPilot LiveTest",
        phone=TEST_PHONE,
        language="en",
        property_id="villa-saffron-lonavala",
        check_in="2027-01-10",
        check_out="2027-01-12",
        guests=4,
        budget=25000.0,
        quoted_price=25000.0,
        status=Stage.NEW,
        last_message_at=datetime.now(timezone.utc),
    )
    upserted = client.upsert_contact(guest)
    print(f"Upserted contact id={upserted.contact_id} phone={redact_phone(upserted.phone)}")

    # 2. Change stage -> QUOTED
    client.update_stage(TEST_PHONE, Stage.QUOTED, reason="")

    # 3. Add a tag
    client.add_tag(TEST_PHONE, "HOSTPILOT_LIVE_TEST")

    # 4. Read it back and print summary
    fetched = client.get_contact(TEST_PHONE)
    if fetched is None:
        print("ERROR: Could not read back test contact.")
        return 2

    print("\n--- Kipps Contact Read-Back Summary ---")
    print(f"  Contact ID : {fetched.contact_id}")
    print(f"  Name       : {fetched.name}")
    print(f"  Phone      : {redact_phone(fetched.phone)}")
    print(f"  Stage      : {fetched.status.value}")
    print(f"  Dates      : {fetched.check_in} -> {fetched.check_out} ({fetched.guests} guests)")
    print(f"  Quote INR  : {fetched.quoted_price}")
    print(f"  Tags       : {fetched.tags}")

    # 5. Optional WhatsApp template send
    if args.send_to:
        template_name = args.template
        if not template_name:
            templates = client.list_whatsapp_templates(settings.kipps_agent_id or None)
            if templates:
                template_name = templates[0].get("name", "")
                print(f"\nFound template '{template_name}' via Kipps API.")
            else:
                print(
                    "\nNo approved WhatsApp templates found for this account/agent. "
                    "Pass --template <name> once a template is approved in Kipps."
                )
                return 0
        res = client.send_whatsapp(
            args.send_to,
            "HostPilot live integration test message.",
            is_template=True,
            template_name=template_name,
        )
        print(f"WhatsApp template send result for {redact_phone(args.send_to)}: {res}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
