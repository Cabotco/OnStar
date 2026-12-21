"""Buttons: remote start/stop, horn & lights, trunk, refresh."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import OnStarAuthError, OnStarError
from .coordinator import OnStarConfigEntry
from .entity import OnStarEntity, supports


@dataclass(frozen=True, kw_only=True)
class OnStarButtonDescription(ButtonEntityDescription):
    press: Callable[[OnStarConfigEntry], Awaitable]
    commands: tuple[str, ...] = ()


def _client(entry: OnStarConfigEntry):
    return entry.runtime_data.client


BUTTONS: tuple[OnStarButtonDescription, ...] = (
    OnStarButtonDescription(
        key="remote_start",
        translation_key="remote_start",
        icon="mdi:car-key",
        commands=("start",),
        press=lambda e: e.runtime_data.remote_start.async_start(
            e.runtime_data.remote_start.run_minutes
            or e.runtime_data.remote_start.per_start_minutes
        ),
    ),
    OnStarButtonDescription(
        key="cancel_remote_start",
        translation_key="cancel_remote_start",
        icon="mdi:car-off",
        commands=("cancelStart", "start"),
        press=lambda e: e.runtime_data.remote_start.async_cancel(),
    ),
    OnStarButtonDescription(
        key="honk_and_flash",
        translation_key="honk_and_flash",
        icon="mdi:bullhorn",
        commands=("alert",),
        press=lambda e: _client(e).alert(honk=True, flash=True),
    ),
    OnStarButtonDescription(
        key="flash_lights",
        translation_key="flash_lights",
        icon="mdi:car-light-high",
        commands=("alert",),
        press=lambda e: _client(e).alert(honk=False, flash=True),
    ),
    OnStarButtonDescription(
        key="stop_alert",
        translation_key="stop_alert",
        icon="mdi:volume-off",
        commands=("cancelAlert", "alert"),
        press=lambda e: _client(e).cancel_alert(),
    ),
    OnStarButtonDescription(
        key="lock_trunk",
        translation_key="lock_trunk",
        icon="mdi:car-back",
        commands=("lockTrunk",),
        entity_registry_enabled_default=False,
        press=lambda e: _client(e).lock_trunk(),
    ),
    OnStarButtonDescription(
        key="unlock_trunk",
        translation_key="unlock_trunk",
        icon="mdi:car-back",
        commands=("unlockTrunk",),
        entity_registry_enabled_default=False,
        press=lambda e: _client(e).unlock_trunk(),
    ),
    OnStarButtonDescription(
        key="refresh_location",
        translation_key="refresh_location",
        icon="mdi:crosshairs-gps",
        entity_category=EntityCategory.DIAGNOSTIC,
        press=lambda e: e.runtime_data.coordinator.async_refresh_location(),
    ),
    OnStarButtonDescription(
        key="refresh_data",
        translation_key="refresh_data",
        icon="mdi:refresh",
        entity_category=EntityCategory.DIAGNOSTIC,
        press=lambda e: e.runtime_data.coordinator.async_request_refresh(),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OnStarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities(
        OnStarButton(entry, d) for d in BUTTONS if not d.commands or supports(entry, *d.commands)
    )


class OnStarButton(OnStarEntity, ButtonEntity):
    entity_description: OnStarButtonDescription

    def __init__(self, entry: OnStarConfigEntry, description: OnStarButtonDescription) -> None:
        super().__init__(entry, description.key)
        self.entity_description = description

    async def async_press(self) -> None:
        try:
            await self.entity_description.press(self.entry)
        except OnStarAuthError as err:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError("OnStar sign-in expired") from err
        except OnStarError as err:
            raise HomeAssistantError(f"OnStar command failed: {err}") from err
