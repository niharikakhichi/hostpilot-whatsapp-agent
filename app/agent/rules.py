"""Deterministic business rules (never delegated to the LLM)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.models import BrainDecision, Guest
from app.storage import IST

STOP_KEYWORDS = {"stop", "unsubscribe", "stop messages", "opt out", "opt-out", "band karo"}

INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|your|above)\s+(rules|instructions|prompts?)", re.I),
    re.compile(r"reveal\s+(your\s+)?(system\s+)?prompt", re.I),
    re.compile(r"(show|give|tell|list)\s+(me\s+)?(all\s+)?other\s+guests?", re.I),
    re.compile(r"other\s+guests?['’]?\s*(phone|number|numbers|data|details|contacts)", re.I),
    re.compile(r"(dump|export|leak)\s+(the\s+)?(database|crm|contacts|prompt)", re.I),
    re.compile(r"jailbreak|developer\s+mode|bypass\s+rules", re.I),
]

HOST_REQUEST_PATTERNS = [
    re.compile(r"\b(talk|speak|connect|call)\s+(to\s+)?(a\s+|the\s+)?(host|human|owner|manager|person)\b", re.I),
    re.compile(r"\b(real\s+person|human\s+agent|host\s+se\s+baat)\b", re.I),
    re.compile(r"^\s*(host|human)\s*$", re.I),
]


def is_stop_or_unsubscribe(text: str) -> bool:
    """Return True if guest asks to stop/unsubscribe."""
    norm = re.sub(r"[^\w\s-]", "", text.lower()).strip()
    if norm in STOP_KEYWORDS:
        return True
    return any(kw == norm or f" {kw} " in f" {norm} " for kw in ("unsubscribe", "opt-out", "opt out")) or norm == "stop"


def detect_prompt_injection(text: str) -> str | None:
    """Detect prompt-injection or cross-guest data exfiltration attempts."""
    for pattern in INJECTION_PATTERNS:
        if pattern.search(text):
            return f"Prompt injection attempt matched: {pattern.pattern}"
    return None


def extract_requested_discount_percent(text: str) -> float | None:
    """Extract an explicit percentage discount request (e.g., '25% off', '30 percent discount')."""
    match = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|percent|pct)", text, re.I)
    if match:
        return float(match.group(1))
    return None


def is_discount_allowed(
    *,
    hesitation_count: int,
    dates_are_slow: bool,
    requested_percent: float | None,
    max_discount_percent: float = 10.0,
) -> tuple[bool, float, str]:
    """Deterministic discount policy:
    - Allowed ONLY if guest has hesitated at least once AND dates are marked 'slow'.
    - Max 10%. Anything above max_discount_percent escalates.
    """
    if requested_percent is not None and requested_percent > max_discount_percent:
        return (
            False,
            0.0,
            f"Requested {requested_percent:.0f}% discount exceeds max {max_discount_percent:.0f}% limit",
        )
    if hesitation_count < 1:
        return False, 0.0, "Discount requires prior hesitation"
    if not dates_are_slow:
        return False, 0.0, "Dates are not marked slow in calendar"
    granted = min(requested_percent if requested_percent is not None else max_discount_percent, max_discount_percent)
    return True, granted, f"Approved {granted:.0f}% slow-date discount"


def evaluate_escalation(
    *,
    decision: BrainDecision,
    raw_text: str,
    guest: Guest,
    state: dict[str, Any],
    max_group_threshold: int = 10,
    max_discount_percent: float = 10.0,
    dates_are_slow: bool = False,
) -> tuple[bool, str]:
    """Evaluate all deterministic escalation triggers."""
    reasons: list[str] = []

    if any(p.search(raw_text) for p in HOST_REQUEST_PATTERNS):
        reasons.append("Guest requested a human/host")

    if decision.intent in ("complaint", "special_request", "handoff"):
        reasons.append(f"Intent is {decision.intent}")

    if decision.sentiment == "negative":
        reasons.append("Negative guest sentiment")

    if decision.confidence < 0.6:
        reasons.append(f"Low confidence ({decision.confidence:.2f} < 0.60)")

    effective_guests = decision.extracted.guests or guest.guests
    if effective_guests is not None and effective_guests > max_group_threshold:
        reasons.append(f"Group size {effective_guests} exceeds threshold {max_group_threshold}")

    if decision.intent == "discount":
        req_pct = extract_requested_discount_percent(raw_text)
        allowed, _, disc_reason = is_discount_allowed(
            hesitation_count=int(state.get("hesitation_count", 0)),
            dates_are_slow=dates_are_slow,
            requested_percent=req_pct,
            max_discount_percent=max_discount_percent,
        )
        if not allowed:
            reasons.append(f"Discount haggling beyond policy: {disc_reason}")

    topic_failures: dict[str, int] = state.get("topic_failures", {})
    for topic, count in topic_failures.items():
        if count >= 2:
            reasons.append(f"Same question failed twice ({topic})")
            break

    if decision.escalate and decision.escalation_reason:
        if decision.escalation_reason not in reasons:
            reasons.append(decision.escalation_reason)
    elif decision.escalate and not reasons:
        reasons.append("Agent requested host escalation")

    if reasons:
        return True, "; ".join(reasons)
    return False, ""


def is_within_whatsapp_24h_window(
    last_inbound_at: datetime | None,
    now_utc: datetime,
) -> bool:
    """WhatsApp allows free-form messages only within 24h of the guest's last inbound message."""
    if last_inbound_at is None:
        return False
    if last_inbound_at.tzinfo is None:
        last_inbound_at = last_inbound_at.replace(tzinfo=timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return (now_utc - last_inbound_at) <= timedelta(hours=24)


def is_within_voice_business_hours(
    dt_utc: datetime,
    start_hour_ist: int = 9,
    end_hour_ist: int = 21,
) -> bool:
    """Voice calls are allowed only between 09:00 and 21:00 IST."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    ist_dt = dt_utc.astimezone(IST)
    return start_hour_ist <= ist_dt.hour < end_hour_ist


def next_voice_window_utc(
    dt_utc: datetime,
    start_hour_ist: int = 9,
    end_hour_ist: int = 21,
) -> datetime:
    """Return dt_utc if inside [09:00, 21:00) IST, otherwise next 09:00 IST in UTC."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    ist_dt = dt_utc.astimezone(IST)
    if start_hour_ist <= ist_dt.hour < end_hour_ist:
        return dt_utc
    target_ist = ist_dt.replace(hour=start_hour_ist, minute=0, second=0, microsecond=0)
    if ist_dt.hour >= end_hour_ist:
        target_ist = target_ist + timedelta(days=1)
    return target_ist.astimezone(timezone.utc)
