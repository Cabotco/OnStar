"""Sensors for OnStar: every diagnostic element GM reports, plus remote start state."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import OnStarConfigEntry
from .entity import OnStarEntity, device_info

# GM unit string -> (HA unit, device class)
UNIT_MAP: dict[str, tuple[str, SensorDeviceClass | None]] = {
    "°c": (UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE),
    "cel": (UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE),
    "°f": (UnitOfTemperature.FAHRENHEIT, SensorDeviceClass.TEMPERATURE),
    "km": (UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE),
    "mi": (UnitOfLength.MILES, SensorDeviceClass.DISTANCE),
    "miles": (UnitOfLength.MILES, SensorDeviceClass.DISTANCE),
    "kpa": (UnitOfPressure.KPA, SensorDeviceClass.PRESSURE),
    "psi": (UnitOfPressure.PSI, SensorDeviceClass.PRESSURE),
    "%": (PERCENTAGE, None),
    "l": (UnitOfVolume.LITERS, SensorDeviceClass.VOLUME_STORAGE),
    "lit": (UnitOfVolume.LITERS, SensorDeviceClass.VOLUME_STORAGE),
    "gal": (UnitOfVolume.GALLONS, SensorDeviceClass.VOLUME_STORAGE),
    "kwh": (UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY_STORAGE),
    "v": (UnitOfElectricPotential.VOLT, SensorDeviceClass.VOLTAGE),
    "volts": (UnitOfElectricPotential.VOLT, SensorDeviceClass.VOLTAGE),
    "km/l": ("km/L", None),
    "km/l(e)": ("km/L", None),
    "kmpl": ("km/L", None),
    "l/100km": ("L/100km", None),
    "mpg": ("mpg", None),
}
NON_UNITS = {"", "stat", "n/a", "na", "none"}


def _elements(data: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Flatten diagnostics[].diagnosticElements[] into {key: element}."""
    out: dict[str, dict[str, Any]] = {}
    for diag in ((data or {}).get("diagnostics") or {}).get("diagnostics") or []:
        for el in diag.get("diagnosticElements") or []:
            name = el.get("name")
            if name:
                out[re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")] = el
    return out


def _parse(value: Any) -> float | None:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnStarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        new = []
        for key, el in _elements(coordinator.data).items():
            if key not in known:
                known.add(key)
                new.append(DiagnosticSensor(entry, key, el))
        if new:
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))
    async_add_entities([HealthSensor(entry), RemoteStartEndsSensor(entry)])


class DiagnosticSensor(OnStarEntity, SensorEntity):
    """One diagnostic element (odometer, tire pressure, oil life, fuel...)."""

    def __init__(self, entry: OnStarConfigEntry, key: str, element: dict[str, Any]) -> None:
        super().__init__(entry, f"diag_{key}")
        self._key = key
        self._attr_name = element.get("displayName") or key.replace("_", " ").title()
        units = entry.runtime_data.coordinator.units
        raw_unit = (element.get("uom") or "").strip()
        if raw_unit.lower() not in NON_UNITS:
            units[key] = raw_unit
        raw_unit = units.get(key, "")
        mapped = UNIT_MAP.get(raw_unit.lower())
        numeric = _parse(element.get("value")) is not None
        if mapped and numeric:
            self._attr_native_unit_of_measurement, self._attr_device_class = mapped
            self._attr_state_class = (
                SensorStateClass.TOTAL_INCREASING if "odometer" in key else SensorStateClass.MEASUREMENT
            )
        elif numeric and raw_unit:
            self._attr_native_unit_of_measurement = raw_unit
            self._attr_state_class = SensorStateClass.MEASUREMENT
        self._numeric = numeric and bool(raw_unit)

    @property
    def _element(self) -> dict[str, Any] | None:
        return _elements(self.coordinator.data).get(self._key)

    @property
    def available(self) -> bool:
        return super().available and self._element is not None

    @property
    def native_value(self) -> Any:
        el = self._element
        if not el:
            return None
        value = el.get("value")
        if self._numeric:
            return _parse(value)
        if value in (None, ""):
            return el.get("status")
        return str(value)[:255]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        el = self._element or {}
        attrs = {
            k: el.get(k)
            for k in ("status", "statusColor", "description", "cts")
            if el.get(k) not in (None, "")
        }
        return attrs or None


class HealthSensor(OnStarEntity, SensorEntity):
    """Overall vehicle health status."""

    _attr_translation_key = "vehicle_health"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: OnStarConfigEntry) -> None:
        super().__init__(entry, "vehicle_health")

    @property
    def native_value(self) -> str | None:
        diag = (self.coordinator.data or {}).get("diagnostics") or {}
        return diag.get("status") or diag.get("displayName")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        diag = (self.coordinator.data or {}).get("diagnostics") or {}
        attrs = {
            "recommended_action": diag.get("recommendedAction"),
            "status_color": diag.get("statusColor"),
            "updated": diag.get("cts"),
        }
        adv = diag.get("advDiagnostics") or {}
        if adv:
            attrs["advanced_status"] = adv.get("advDiagnosticsStatus")
            attrs["advanced_recommended_action"] = adv.get("recommendedAction")
        return {k: v for k, v in attrs.items() if v not in (None, "")} or None


class RemoteStartEndsSensor(SensorEntity):
    """When the current remote start will end (unknown when not running)."""

    _attr_has_entity_name = True
    _attr_translation_key = "remote_start_ends"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_should_poll = False

    def __init__(self, entry: OnStarConfigEntry) -> None:
        self._mgr = entry.runtime_data.remote_start
        self._attr_unique_id = f"{entry.runtime_data.client.vin}_remote_start_ends"
        self._attr_device_info = device_info(entry)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._mgr.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> datetime | None:
        return self._mgr.ends_at if self._mgr.is_running else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "running": self._mgr.is_running,
            "extended": self._mgr.extended,
            "max_minutes": round(self._mgr.max_minutes, 1),
            "last_error": self._mgr.last_error,
        }
