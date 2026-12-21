"""Door lock via OnStar (state is assumed: GM doesn't report lock status)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .api import OnStarAuthError, OnStarError
from .coordinator import OnStarConfigEntry
from .entity import OnStarEntity, supports


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnStarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if supports(entry, "lockDoor", "lock", "unlockDoor", "unlock"):
        async_add_entities([OnStarDoorLock(entry)])


class OnStarDoorLock(OnStarEntity, LockEntity, RestoreEntity):
    _attr_translation_key = "doors"
    _attr_assumed_state = True

    def __init__(self, entry: OnStarConfigEntry) -> None:
        super().__init__(entry, "door_lock")
        self._attr_is_locked = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and last.state in ("locked", "unlocked"):
            self._attr_is_locked = last.state == "locked"

    async def _run(self, coro, locking: bool) -> None:
        if locking:
            self._attr_is_locking = True
        else:
            self._attr_is_unlocking = True
        self.async_write_ha_state()
        try:
            await coro
            self._attr_is_locked = locking
        except OnStarAuthError as err:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError("OnStar sign-in expired") from err
        except OnStarError as err:
            raise HomeAssistantError(f"OnStar {'lock' if locking else 'unlock'} failed: {err}") from err
        finally:
            self._attr_is_locking = self._attr_is_unlocking = False
            self.async_write_ha_state()

    async def async_lock(self, **kwargs: Any) -> None:
        await self._run(self.entry.runtime_data.client.lock(), True)

    async def async_unlock(self, **kwargs: Any) -> None:
        await self._run(self.entry.runtime_data.client.unlock(), False)
