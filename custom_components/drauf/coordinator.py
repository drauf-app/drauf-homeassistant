"""Update coordinator polling the drauf plan."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import DraufApiClient, DraufAuthError, DraufError
from .const import DOMAIN, FUTURE_DAYS, PAST_DAYS, UPDATE_INTERVAL

_LOGGER = logging.getLogger(__name__)

# Entries without a slot sort after all labeled ones.
_NO_SLOT_ORDER = 10_000_000


@dataclass(frozen=True)
class PlanEntry:
    """One plan entry, with its slot resolved to a name."""

    id: str
    date: date
    slot_id: str | None
    slot_name: str | None
    slot_order: int
    text: str | None
    link: str | None
    image_url: str | None
    cook_id: str | None
    # Embedded by the server since v0.1.26 (drauf#105); None on older servers.
    cook_name: str | None = None
    cook_avatar_url: str | None = None

    @property
    def title(self) -> str:
        """Human-readable title: the text, falling back to the bare link."""
        return self.text or self.link or ""


@dataclass(frozen=True)
class MealSlot:
    """A meal label (Frühstück, Abendessen, …)."""

    id: str
    name: str
    sort_order: int


@dataclass
class DraufData:
    """Snapshot of the plan window around today."""

    entries: list[PlanEntry] = field(default_factory=list)
    slots: dict[str, MealSlot] = field(default_factory=dict)

    def entries_on(self, day: date) -> list[PlanEntry]:
        """The day's entries, in slot order."""
        return [entry for entry in self.entries if entry.date == day]


def parse_slots(raw_slots: list[dict]) -> dict[str, MealSlot]:
    """Map raw /api/plan/slots rows by id."""
    return {
        raw["id"]: MealSlot(
            id=raw["id"], name=raw["name"], sort_order=raw.get("sortOrder", 0)
        )
        for raw in raw_slots
    }


def parse_entries(
    raw_entries: list[dict], slots: dict[str, MealSlot], base_url: str | None = None
) -> list[PlanEntry]:
    """Map raw /api/plan/entries rows, resolving slots; sorted by date and slot order.

    The avatar comes from the server as a path on the public /avatars route;
    base_url makes it absolute so consumers can use it directly.
    """
    entries: list[PlanEntry] = []
    for raw in raw_entries:
        slot_id = raw.get("slotId")
        slot = slots.get(slot_id) if slot_id else None
        try:
            entry_date = date.fromisoformat(raw["date"])
        except (KeyError, ValueError):
            continue
        cook = raw.get("cook") or {}
        avatar: str | None = cook.get("avatarUrl")
        if avatar is not None and base_url is not None and avatar.startswith("/"):
            avatar = f"{base_url}{avatar}"
        entries.append(
            PlanEntry(
                id=raw["id"],
                date=entry_date,
                slot_id=slot_id,
                slot_name=slot.name if slot else None,
                slot_order=slot.sort_order if slot else _NO_SLOT_ORDER,
                text=raw.get("text"),
                link=raw.get("link"),
                image_url=raw.get("imageUrl"),
                cook_id=raw.get("cookId"),
                cook_name=cook.get("displayName"),
                cook_avatar_url=avatar,
            )
        )
    entries.sort(key=lambda entry: (entry.date, entry.slot_order, entry.id))
    return entries


type DraufConfigEntry = ConfigEntry[DraufCoordinator]


class DraufCoordinator(DataUpdateCoordinator[DraufData]):
    """Polls slots and entries for a window around today."""

    config_entry: DraufConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: DraufConfigEntry, client: DraufApiClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client

    async def _async_update_data(self) -> DraufData:
        today = dt_util.now().date()
        start = today - timedelta(days=PAST_DAYS)
        end = today + timedelta(days=FUTURE_DAYS)
        try:
            raw_slots = await self.client.async_get_slots()
            raw_entries = await self.client.async_get_entries(start, end)
        except DraufAuthError as err:
            raise ConfigEntryAuthFailed("API token was rejected") from err
        except DraufError as err:
            raise UpdateFailed(f"Error talking to drauf: {err}") from err

        slots = parse_slots(raw_slots)
        return DraufData(
            entries=parse_entries(raw_entries, slots, self.client.base_url),
            slots=slots,
        )
