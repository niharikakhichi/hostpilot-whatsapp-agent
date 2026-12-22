"""Agent brain: classifies intent, language, sentiment, confidence, and crafts replies."""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from app.agent.languages import detect_language, localize
from app.agent.prompts import build_system_prompt, build_turn_context
from app.agent.rules import detect_prompt_injection, extract_requested_discount_percent
from app.config import Settings
from app.models import BrainDecision, ExtractedFields, Guest, Property

logger = logging.getLogger(__name__)

MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def _extract_dates(text: str, reference_date: date) -> tuple[str | None, str | None]:
    """Parse ISO dates, '21-23 Dec', 'Dec 21 to Dec 23', or '21 Dec for 2 nights'."""
    iso_dates = re.findall(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
    if len(iso_dates) >= 2:
        return iso_dates[0], iso_dates[1]

    # Range like '21-23 Dec' or '21 to 23 Dec'
    range_match = re.search(
        r"\b(\d{1,2})\s*(?:-|to|–)\s*(\d{1,2})\s+([A-Za-z]+)\b",
        text,
        re.I,
    )
    if range_match:
        d1, d2, m_str = int(range_match.group(1)), int(range_match.group(2)), range_match.group(3).lower()
        if m_str in MONTH_MAP:
            month = MONTH_MAP[m_str]
            year = reference_date.year + (1 if month < reference_date.month else 0)
            return f"{year:04d}-{month:02d}-{d1:02d}", f"{year:04d}-{month:02d}-{d2:02d}"

    # Two explicit '21 Dec' / 'Dec 21' mentions
    dm_matches = re.findall(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\b", text, re.I)
    parsed: list[date] = []
    for d_str, m_str in dm_matches:
        m = MONTH_MAP.get(m_str.lower())
        if m:
            yr = reference_date.year + (1 if m < reference_date.month else 0)
            try:
                parsed.append(date(yr, m, int(d_str)))
            except ValueError:
                pass
    if len(parsed) >= 2:
        return parsed[0].isoformat(), parsed[1].isoformat()
    if len(parsed) == 1:
        nights_match = re.search(r"(\d+)\s*(?:nights?|raat|rat)", text, re.I)
        nights = int(nights_match.group(1)) if nights_match else 2
        return parsed[0].isoformat(), (parsed[0] + timedelta(days=nights)).isoformat()

    return (iso_dates[0], None) if len(iso_dates) == 1 else (None, None)


def _extract_guests(text: str) -> int | None:
    patterns = [
        r"\b(\d{1,2})\s*(?:guests?|people|persons?|pax|adults?|members?|log|jana|jan)\b",
        r"\b(?:group\s+of|for|hum)\s+(\d{1,2})\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            return int(m.group(1))
    # Standalone small number reply when asked for group size
    stripped = text.strip()
    if re.fullmatch(r"\d{1,2}", stripped):
        val = int(stripped)
        if 1 <= val <= 50:
            return val
    return None


def _extract_budget(text: str) -> float | None:
    m = re.search(r"(?:budget|under|max|around)\s*(?:rs\.?|inr|₹)?\s*(\d[\d,]{2,6})", text, re.I)
    if m:
        return float(m.group(1).replace(",", ""))
    return None


def _extract_name(text: str) -> str | None:
    m = re.search(r"(?:my name is|i am|i'm|this is|naam)\s+([A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20})?)", text, re.I)
    if m:
        candidate = m.group(1).strip()
        if candidate.lower() not in {"looking", "interested", "booking", "asking", "calling"}:
            return candidate.title()
    return None


class AgentBrain:
    """Produces a structured BrainDecision via LLM (real mode) or offline NLP (mock mode)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def decide(
        self,
        *,
        prop: Property,
        guest: Guest,
        text: str,
        tool_results: dict[str, Any],
        now_utc: datetime,
    ) -> BrainDecision:
        lang = detect_language(text, fallback=guest.language or "en")

        # Security guardrail: block prompt injection before any LLM call
        injection = detect_prompt_injection(text)
        if injection:
            return BrainDecision(
                intent="other",
                language=lang,
                sentiment="neutral",
                confidence=0.98,
                extracted=ExtractedFields(),
                reply=localize(lang, "injection_refusal", property_name=prop.name),
                escalate=False,
                escalation_reason="",
            )

        if (
            not self.settings.use_mock_kipps
            and self.settings.use_real_llm
            and self.settings.llm_api_key
        ):
            try:
                return self._call_llm(prop, guest, text, tool_results, lang)
            except Exception as exc:
                logger.warning("Real LLM call failed (%s); falling back to offline brain", exc)

        return self._offline_decide(prop, guest, text, tool_results, lang, now_utc.date())

    def _call_llm(
        self,
        prop: Property,
        guest: Guest,
        text: str,
        tool_results: dict[str, Any],
        lang: str,
    ) -> BrainDecision:
        """OpenAI-compatible chat completion enforcing the Section 4 JSON contract."""
        url = f"{self.settings.llm_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.settings.llm_model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": build_system_prompt(prop)},
                {"role": "user", "content": build_turn_context(prop, guest, tool_results, text)},
            ],
        }
        resp = httpx.post(url, headers=headers, json=payload, timeout=20.0)
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        decision = BrainDecision.model_validate(parsed)
        if not decision.language:
            decision.language = lang
        return decision

    def _offline_decide(
        self,
        prop: Property,
        guest: Guest,
        text: str,
        tool_results: dict[str, Any],
        lang: str,
        ref_date: date,
    ) -> BrainDecision:
        lower = text.lower()
        check_in, check_out = _extract_dates(text, ref_date)
        guests_count = _extract_guests(text)
        budget = _extract_budget(text)
        name = _extract_name(text)

        extracted = ExtractedFields(
            check_in=check_in,
            check_out=check_out,
            guests=guests_count,
            budget=budget,
            name=name,
        )

        # Sentiment & intent classification
        angry_words = (
            "angry", "terrible", "worst", "pathetic", "horrible", "scam",
            "useless", "cheated", "fraud", "furious", "ridiculous", "unacceptable",
            "bad experience", "bakwas", "ghatiya", "bewakoof",
        )
        complaint_words = ("complaint", "dirty", "broken", "refund", "cancel", "issue", "problem")
        special_words = ("wedding", "party", "event", "dj", "decorator", "catering", "early check", "late check", "birthday setup")
        handoff_words = ("host", "human", "owner", "manager", "call me", "real person", "talk to someone")
        discount_words = ("discount", "less", "kam", "off", "deal", "negotiate", "cheaper", "sasta", "reduce")
        booking_confirm_words = ("yes", "book", "confirm", "send link", "payment link", "pay", "lock", "bhej", "haan", "ok", "proceed")

        sentiment = "neutral"
        if any(w in lower for w in angry_words):
            sentiment = "negative"
        elif any(w in lower for w in ("thanks", "great", "awesome", "love", "nice", "good", "badhiya")):
            sentiment = "positive"

        if any(w in lower for w in handoff_words):
            intent = "handoff"
        elif any(w in lower for w in complaint_words) or sentiment == "negative":
            intent = "complaint"
        elif any(w in lower for w in discount_words) or extract_requested_discount_percent(text) is not None:
            intent = "discount"
        elif any(w in lower for w in special_words):
            intent = "special_request"
        elif check_in or check_out or guests_count or any(w in lower for w in booking_confirm_words):
            intent = "booking"
        elif any(w in lower for w in ("price", "rate", "cost", "tariff", "kitna", "kitne", "parking", "pool", "wifi", "breakfast", "pet", "direction", "rule", "available", "availability")):
            intent = "price" if any(w in lower for w in ("price", "rate", "cost", "tariff", "kitna", "kitne")) else "info"
        else:
            intent = "info"

        # Grounded FAQ / info answers strictly from Property data
        info_bits: list[str] = []
        if any(w in lower for w in ("parking", "car", "park", "gaadi")):
            info_bits.append(localize(lang, "parking_info", parking=prop.parking))
        if any(w in lower for w in ("pool", "swimming")):
            info_bits.append(prop.faqs.get("pool", ""))
        if any(w in lower for w in ("wifi", "wi-fi", "internet")):
            info_bits.append(prop.faqs.get("wifi", ""))
        if any(w in lower for w in ("breakfast", "food", "meal", "dinner", "khana")):
            info_bits.append(prop.faqs.get("breakfast", ""))
        if any(w in lower for w in ("pet", "dog", "cat")):
            info_bits.append(prop.faqs.get("pets", ""))
        if any(w in lower for w in ("rule", "music", "smoke", "smoking", "id")):
            info_bits.append("House rules: " + " ".join(prop.rules[:2]))
        if any(w in lower for w in ("direction", "location", "where", "reach", "address")):
            info_bits.append(prop.directions)
        if (
            intent == "price"
            or any(w in lower for w in ("price", "rate", "cost", "tariff", "kitna", "kitne"))
        ) and not (check_in or guest.check_in):
            info_bits.append(
                localize(
                    lang,
                    "price_info",
                    property_name=prop.name,
                    price=prop.price_per_night_inr,
                    base_guests=prop.base_guests,
                    surcharge=prop.weekend_surcharge_percent,
                    extra=prop.extra_guest_fee_inr,
                )
            )

        # Check for unknown / out-of-property-data questions (e.g., helicopter, spa, casino)
        unknown_topics = ("helicopter", "helipad", "casino", "spa", "yacht", "scuba", "snow")
        if any(w in lower for w in unknown_topics):
            return BrainDecision(
                intent="info",
                language=lang,
                sentiment=sentiment,
                confidence=0.45,
                extracted=extracted,
                reply=f"I don't have details on that in {prop.name}'s info—let me check with the host and connect you right away.",
                escalate=True,
                escalation_reason="Question not covered in property data",
            )

        # Merge known + extracted state for flow progression
        eff_in = check_in or guest.check_in
        eff_out = check_out or guest.check_out
        eff_guests = guests_count or guest.guests

        # Escalation intents get warm handoff message (rules.py enforces buttons & alerts)
        if intent in ("complaint", "handoff", "special_request"):
            return BrainDecision(
                intent=intent,
                language=lang,
                sentiment=sentiment,
                confidence=0.9,
                extracted=extracted,
                reply=localize(lang, "escalation_handoff", host_name=self.settings.host_name),
                escalate=True,
                escalation_reason=f"Guest triggered {intent}",
            )

        # If availability tool ran and dates are unavailable
        availability = tool_results.get("availability")
        if availability and not availability.get("available", True):
            return BrainDecision(
                intent=intent,
                language=lang,
                sentiment=sentiment,
                confidence=0.92,
                extracted=extracted,
                reply=f"Sorry, {eff_in} to {eff_out} is already booked ({', '.join(availability.get('conflicts', []))}). Could you share alternate dates so I can check?",
                escalate=False,
            )

        # If payment link was generated in tool_results
        if tool_results.get("payment_link"):
            quote = tool_results.get("quote", {})
            total = float(quote.get("total_inr", guest.quoted_price or 0))
            advance = total * 0.5
            return BrainDecision(
                intent="booking",
                language=lang,
                sentiment=sentiment,
                confidence=0.95,
                extracted=extracted,
                reply=localize(
                    lang,
                    "payment_sent",
                    advance=advance,
                    total=total,
                    payment_link=tool_results["payment_link"],
                ),
                escalate=False,
            )

        # If quote was calculated in tool_results
        if tool_results.get("quote") and eff_in and eff_out and eff_guests:
            q = tool_results["quote"]
            quote_msg = localize(
                lang,
                "quote_ready",
                guests=eff_guests,
                check_in=eff_in,
                check_out=eff_out,
                nights=q["nights"],
                total=q["total_inr"],
                breakdown=q["breakdown_text"],
            )
            if info_bits:
                quote_msg = " ".join(info_bits) + " " + quote_msg
            return BrainDecision(
                intent=intent,
                language=lang,
                sentiment=sentiment,
                confidence=0.94,
                extracted=extracted,
                reply=quote_msg,
                escalate=False,
            )

        # Info-only turn (e.g. parking + price question)
        if info_bits and not (eff_in and eff_out):
            return BrainDecision(
                intent=intent,
                language=lang,
                sentiment=sentiment,
                confidence=0.92,
                extracted=extracted,
                reply=" ".join(info_bits),
                escalate=False,
            )

        # Qualification flow: ask for ONE missing detail at a time
        if not eff_in or not eff_out:
            return BrainDecision(
                intent=intent,
                language=lang,
                sentiment=sentiment,
                confidence=0.9,
                extracted=extracted,
                reply=localize(
                    lang,
                    "ask_dates",
                    property_name=prop.name,
                    location=prop.location,
                ),
                escalate=False,
            )

        if not eff_guests:
            return BrainDecision(
                intent=intent,
                language=lang,
                sentiment=sentiment,
                confidence=0.9,
                extracted=extracted,
                reply=localize(
                    lang,
                    "ask_guests",
                    check_in=eff_in,
                    check_out=eff_out,
                    property_name=prop.name,
                ),
                escalate=False,
            )

        return BrainDecision(
            intent=intent,
            language=lang,
            sentiment=sentiment,
            confidence=0.75,
            extracted=extracted,
            reply=localize(
                lang,
                "ask_dates",
                property_name=prop.name,
                location=prop.location,
            ),
            escalate=False,
        )
