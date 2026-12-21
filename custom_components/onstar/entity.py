"""Base entity for OnStar."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import OnStarConfigEntry, OnStarCoordinator


def vehicle_meta(entry: OnStarConfigEntry) -> dict[str, Any]:
    details = entry.runtime_data.details
    meta = ((details.get("metadata") or {}).get("metadata")) or {}
    return meta if isinstance(meta, dict) else {}


def device_info(entry: OnStarConfigEntry) -> DeviceInfo:
    meta = vehicle_meta(entry)
    vin = entry.runtime_data.client.vin
    model = " ".join(str(x) for x in (meta.get("year"), meta.get("model")) if x)
    return DeviceInfo(
        identifiers={(DOMAIN, vin)},
        name=entry.title,
        manufacturer=str(meta.get("make") or "General Motors"),
        model=model or None,
        serial_number=vin,
    )


class OnStarEntity(CoordinatorEntity[OnStarCoordinator]):
    """Coordinator-backed OnStar entity."""

    _attr_has_entity_name = True

    def __init__(self, entry: OnStarConfigEntry, key: str) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self.entry = entry
        self._attr_unique_id = f"{entry.runtime_data.client.vin}_{key}"
        self._attr_device_info = device_info(entry)


def supports(entry: OnStarConfigEntry, *names: str) -> bool:
    """True if the vehicle lists any of these commands (or we don't know)."""
    cmds = entry.runtime_data.commands
    if cmds is None:
        return True
    return any(n.lower() in cmds for n in names)
