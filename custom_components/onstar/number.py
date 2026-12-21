"""Remote start run-time setting."""

from __future__ import annotations

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import OnStarConfigEntry
from .entity import device_info, supports


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnStarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if supports(entry, "start"):
        async_add_entities([RunTimeNumber(entry)])


class RunTimeNumber(RestoreNumber):
    """How long the Remote start button keeps the vehicle running."""

    _attr_has_entity_name = True
    _attr_translation_key = "remote_start_run_time"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_min_value = 1
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, entry: OnStarConfigEntry) -> None:
        self._mgr = entry.runtime_data.remote_start
        self._attr_unique_id = f"{entry.runtime_data.client.vin}_remote_start_run_time"
        self._attr_device_info = device_info(entry)
        self._attr_native_max_value = int(self._mgr.max_minutes)
        self._attr_native_value = float(self._mgr.per_start_minutes)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_number_data()) and last.native_value:
            self._attr_native_value = min(last.native_value, self.native_max_value)
        self._mgr.run_minutes = self._attr_native_value

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._mgr.run_minutes = value
        self.async_write_ha_state()
