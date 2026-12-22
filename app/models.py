"""Pydantic domain models for HostPilot."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class Stage(str, Enum):
    """Contact lifecycle stages stored in Kipps Contacts CRM."""

    NEW = "NEW"
    QUOTED = "QUOTED"
    PAYMENT_SENT = "PAYMENT_SENT"
    BOOKED = "BOOKED"
    STAYED = "STAYED"
    REPEAT_GUEST = "REPEAT_GUEST"
    ESCALATED = "ESCALATED"
    LOST = "LOST"


class Guest(BaseModel):
    """CRM contact record representing a guest in Kipps Contacts."""

    contact_id: str | None = None
    name: str | None = None
    phone: str
    language: str = "en"
    property_id: str = "villa-saffron-lonavala"
    check_in: str | None = None
    check_out: str | None = None
    guests: int | None = None
    budget: float | None = None
    quoted_price: float | None = None
    status: Stage = Stage.NEW
    last_message_at: datetime | None = None
    escalation_reason: str = ""
    tags: list[str] = Field(default_factory=list)

    # Extra operational metadata tracked in custom fields / SQLite
    discount_percent: float = 0.0
    payment_link: str | None = None
    booking_reference: str | None = None


class Property(BaseModel):
    """Homestay/villa configuration loaded from property.sample.json."""

    property_id: str
    name: str
    location: str
    rooms: int
    max_guests: int
    base_guests: int = 4
    price_per_night_inr: float
    weekend_surcharge_percent: float = 20.0
    extra_guest_fee_inr: float = 1200.0
    cleaning_fee_inr: float = 0.0
    check_in_time: str = "13:00"
    check_out_time: str = "11:00"
    rules: list[str] = Field(default_factory=list)
    parking: str = ""
    directions: str = ""
    amenities: list[str] = Field(default_factory=list)
    faqs: dict[str, str] = Field(default_factory=dict)


class Message(BaseModel):
    """Normalized inbound WhatsApp / Kipps webhook event."""

    message_id: str
    phone: str
    name: str | None = None
    property_id: str | None = None
    text: str = ""
    event_type: Literal[
        "message",
        "voice_note",
        "button_reply",
        "payment_success",
        "stay_completed",
    ] = "message"
    button_id: str | None = None
    button_title: str | None = None
    audio_url: str | None = None
    transcript: str | None = None
    payment_amount: float | None = None
    timestamp: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExtractedFields(BaseModel):
    """Structured slot values extracted from a guest turn."""

    check_in: str | None = None
    check_out: str | None = None
    guests: int | None = None
    budget: float | None = None
    name: str | None = None


class BrainDecision(BaseModel):
    """Strict JSON contract returned by the LLM / agent brain."""

    intent: Literal[
        "info",
        "booking",
        "price",
        "complaint",
        "discount",
        "special_request",
        "handoff",
        "other",
    ] = "other"
    language: str = "en"
    sentiment: Literal["positive", "neutral", "negative"] = "neutral"
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    extracted: ExtractedFields = Field(default_factory=ExtractedFields)
    reply: str = ""
    escalate: bool = False
    escalation_reason: str = ""


class WebhookResponse(BaseModel):
    """Structured response returned by the FastAPI webhook endpoint."""

    status: str
    message_id: str
    duplicate: bool = False
    stage: Stage | None = None
    reply_sent: str | None = None
    escalated: bool = False
    human_takeover: bool = False
    buttons_sent: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
