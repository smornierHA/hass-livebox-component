"""Call log calendar for Livebox SIP gateway."""

from __future__ import annotations

import datetime
import logging

from homeassistant.components.calendar import (
    CalendarEntity,
    CalendarEntityDescription,
    CalendarEvent,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LiveboxConfigEntry
from .coordinator import LiveboxDataUpdateCoordinator
from .entity import LiveboxEntity

PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: LiveboxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the call log calendar."""

    coordinator = config_entry.runtime_data
    async_add_entities([LiveboxCallLogCalendar(coordinator)])


class LiveboxCallLogCalendarEntityDescription(CalendarEntityDescription):
    """A class that describes livebox call-log calendar entities."""

    initial_color: str = "#ff6600"


class LiveboxCallLogCalendar(  # pyrefly: ignore[inconsistent-inheritance]
    LiveboxEntity, CalendarEntity
):
    """A homeassistant calendar entity that represents the calls in the call log."""

    def __init__(self, coordinator: LiveboxDataUpdateCoordinator) -> None:
        """Initialize calendar."""

        entity_description = LiveboxCallLogCalendarEntityDescription(
            key="call_log_calendar",
            name="Call Log",
        )

        super().__init__(coordinator, entity_description)

        self._previous_uptime: int | None = None
        self._calls: dict[int, CalendarEvent] = {}

    @property
    def event(self) -> CalendarEvent | None:
        """Returns None since there will never be a 'next event'."""
        return None

    async def async_get_events(
        self,
        hass: HomeAssistant,
        start_date: datetime.datetime,
        end_date: datetime.datetime,
    ) -> list[CalendarEvent]:
        """Return calls overlapping the requested range."""
        assert start_date < end_date

        data = self.coordinator.data or {}
        uptime = (data.get("infos") or {}).get("UpTime")
        try:
            current_uptime = int(uptime)
        except (TypeError, ValueError, OverflowError):
            pass
        else:
            if (
                self._previous_uptime is not None
                and current_uptime < self._previous_uptime
            ):
                self._calls.clear()
                _LOGGER.warning("Livebox has reset, clearing up call log")
            self._previous_uptime = current_uptime

        for call in data.get("callers") or ():
            try:
                call_id = int(call.get("id"))
                call_time = datetime.datetime.fromisoformat(call.get("date"))
            except (TypeError, ValueError, OverflowError):
                continue
            if call_id <= 0 or call_id in self._calls or call_time.tzinfo is None:
                continue

            try:
                duration = max(0, int(call.get("duration") or 0))
                call_end = call_time + datetime.timedelta(seconds=duration)
            except (TypeError, ValueError, OverflowError):
                call_end = call_time

            call_type = "Call" if call.get("status") == "succeeded" else "Missed "
            call_direction = "to" if call.get("origin") == "local" else "from"
            self._calls[call_id] = CalendarEvent(
                start=call_time,
                end=call_end,
                summary=f"{call_type} {call_direction} {call.get('phone_number')}",
            )

        return sorted(
            (
                event
                for event in self._calls.values()
                if event.start < end_date
                and (event.end > start_date or event.start == event.end == start_date)
            ),
            key=lambda event: event.start,
        )
