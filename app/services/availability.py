"""Availability checking via Google Calendar (optional) with local JSON calendar fallback."""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Any

from app.config import Settings

logger = logging.getLogger(__name__)


class AvailabilityService:
    """Checks villa date availability and whether dates fall in a 'slow' window."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        cal_path = settings.resolve_path(settings.calendar_data_path)
        with cal_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.booked_dates: set[str] = set(data.get("booked_dates", []))
        self.slow_dates: set[str] = set(data.get("slow_dates", []))
        self.slow_weekdays: set[int] = set(data.get("slow_weekdays_default", [0, 1, 2]))

    def check(self, check_in: str, check_out: str) -> dict[str, Any]:
        """Return availability, conflict dates, nights, and whether dates are slow."""
        if (
            not self.settings.use_mock_kipps
            and self.settings.google_calendar_id
            and self.settings.google_service_account_json
        ):
            # TODO(gcal): Query Google Calendar FreeBusy API when credentials are provided.
            logger.info("Google Calendar configured; falling back to local calendar in demo")

        start = date.fromisoformat(check_in)
        end = date.fromisoformat(check_out)
        if end <= start:
            return {
                "available": False,
                "conflicts": ["Check-out must be after check-in"],
                "nights": 0,
                "dates": [],
                "is_slow": False,
            }

        nights = (end - start).days
        stay_dates = [(start + timedelta(days=i)) for i in range(nights)]
        date_strs = [d.isoformat() for d in stay_dates]
        conflicts = [ds for ds in date_strs if ds in self.booked_dates]

        # Slow if explicitly listed in slow_dates OR every night is a slow mid-week day (Mon-Wed)
        explicit_slow = all(ds in self.slow_dates for ds in date_strs)
        weekday_slow = all(d.weekday() in self.slow_weekdays for d in stay_dates)
        is_slow = explicit_slow or weekday_slow

        return {
            "available": len(conflicts) == 0,
            "conflicts": conflicts,
            "nights": nights,
            "dates": date_strs,
            "is_slow": is_slow,
        }

    def mark_booked(self, check_in: str, check_out: str) -> None:
        """Reserve nights in the local calendar upon confirmed payment."""
        start = date.fromisoformat(check_in)
        end = date.fromisoformat(check_out)
        for i in range(max(0, (end - start).days)):
            self.booked_dates.add((start + timedelta(days=i)).isoformat())
