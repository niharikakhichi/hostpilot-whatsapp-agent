"""Application settings and security/logging helpers via pydantic-settings."""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
PHONE_PATTERN = re.compile(r"(?<!\d)(?:\+\d[\d\s\-]{7,15}\d|\b\d{10,14}\b)")


def redact_phone(phone: str | None) -> str:
    """Mask phone numbers in logs so only prefix and last 2 digits remain visible."""
    if not phone:
        return "<unknown>"
    digits = re.sub(r"\D", "", phone)
    if len(digits) <= 4:
        return "****"
    prefix = "+" if phone.strip().startswith("+") else ""
    return f"{prefix}{digits[:2]}{'*' * max(4, len(digits) - 4)}{digits[-2:]}"


class PhoneRedactingFilter(logging.Filter):
    """Logging filter that scrubs raw phone numbers from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = PHONE_PATTERN.sub(
                lambda m: redact_phone(m.group(1)), record.msg
            )
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    PHONE_PATTERN.sub(lambda m: redact_phone(m.group(1)), a)
                    if isinstance(a, str)
                    else a
                    for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (
                        PHONE_PATTERN.sub(lambda m: redact_phone(m.group(1)), v)
                        if isinstance(v, str)
                        else v
                    )
                    for k, v in record.args.items()
                }
        return True


class Settings(BaseSettings):
    """Typed environment configuration for HostPilot."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "HostPilot"
    app_env: str = "development"
    log_level: str = "INFO"

    # Mock vs Real Kipps mode
    use_mock_kipps: bool = True

    # Kipps.AI API settings (verified against https://backend.kipps.ai/api/schema/)
    kipps_base_url: str = "https://backend.kipps.ai"
    kipps_email: str = ""
    kipps_password: str = ""
    kipps_api_key: str = ""
    kipps_organization_id: str = ""
    kipps_agent_id: str = ""
    kipps_whatsapp_number: str = ""
    kipps_voice_campaign_uuid: str = ""
    kipps_webhook_secret: str = "dev-webhook-secret-change-me"

    # LLM configuration (real calls only when use_real_llm=True and key set)
    use_real_llm: bool = False
    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"

    # Paths & persistence
    property_data_path: str = "app/data/property.sample.json"
    calendar_data_path: str = "app/data/calendar.sample.json"
    database_path: str = "hostpilot.db"

    # Host & alerts
    host_name: str = "Aarav Mehta"
    host_whatsapp_phone: str = "+919800000000"
    slack_webhook_url: str = ""

    # Deterministic business rules
    max_discount_percent: float = 10.0
    escalation_group_threshold: int = 10
    voice_high_value_guests: int = 6
    voice_high_value_quote_inr: float = 15000.0
    voice_start_hour_ist: int = 9
    voice_end_hour_ist: int = 21
    rate_limit_requests: int = 60
    rate_limit_window_seconds: int = 60

    # Optional external integrations
    google_calendar_id: str = ""
    google_service_account_json: str = ""
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    payment_link_base_url: str = "https://rzp.io/l/hostpilot-demo"

    def resolve_path(self, raw_path: str) -> Path:
        """Resolve relative paths against the repository root."""
        p = Path(raw_path)
        return p if p.is_absolute() else BASE_DIR / p


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()


def configure_logging(level: str = "INFO") -> None:
    """Configure root logger with phone-number redaction."""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=getattr(logging, level.upper(), logging.INFO),
            format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        )
    else:
        root.setLevel(getattr(logging, level.upper(), logging.INFO))
    redactor = PhoneRedactingFilter()
    for handler in root.handlers:
        if not any(isinstance(f, PhoneRedactingFilter) for f in handler.filters):
            handler.addFilter(redactor)
