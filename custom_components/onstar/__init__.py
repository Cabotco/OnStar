"""OnStar integration for Home Assistant (unofficial)."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import OnStarAuth, OnStarAuthError, OnStarClient, OnStarError
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_MINUTES,
    CONF_DEVICE_ID,
    CONF_GM_TOKEN,
    CONF_MS_TOKENS,
    CONF_VIN,
    DOMAIN,
    SERVICE_CANCEL_REMOTE_START,
    SERVICE_REMOTE_START,
)
from .coordinator import OnStarConfigEntry, OnStarCoordinator, OnStarRuntimeData, RemoteStartManager

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BUTTON,
    Platform.DEVICE_TRACKER,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SENSOR,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _command_names(details: dict[str, Any]) -> set[str] | None:
    """Best-effort list of commands this vehicle supports."""
    raw = (details.get("commands") or {}).get("vehicleCommands")
    if not isinstance(raw, list) or not raw:
        return None
    names: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            names.add(item)
        elif isinstance(item, dict):
            for key in ("name", "commandName", "command"):
                if isinstance(item.get(key), str):
                    names.add(item[key])
    return {n.lower() for n in names} or None


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register services."""

    def _entry(call: ServiceCall) -> OnStarConfigEntry:
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        wanted = call.data.get(ATTR_CONFIG_ENTRY_ID)
        if wanted:
            entries = [e for e in entries if e.entry_id == wanted]
        if len(entries) != 1:
            raise ServiceValidationError(
                "Specify config_entry_id: zero or several OnStar vehicles are loaded"
            )
        return entries[0]

    async def remote_start(call: ServiceCall) -> None:
        entry = _entry(call)
        mgr = entry.runtime_data.remote_start
        minutes = call.data.get(ATTR_MINUTES) or mgr.run_minutes or mgr.per_start_minutes
        await mgr.async_start(minutes)

    async def cancel_remote_start(call: ServiceCall) -> None:
        await _entry(call).runtime_data.remote_start.async_cancel()

    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOTE_START,
        remote_start,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
                vol.Optional(ATTR_MINUTES): vol.All(vol.Coerce(float), vol.Range(min=1, max=40)),
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CANCEL_REMOTE_START,
        cancel_remote_start,
        schema=vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: OnStarConfigEntry) -> bool:
    session = async_get_clientsession(hass)

    def _save(ms_tokens: dict[str, Any], gm_token: dict[str, Any] | None) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_MS_TOKENS: ms_tokens, CONF_GM_TOKEN: gm_token}
        )

    auth = OnStarAuth(
        session,
        entry.data[CONF_DEVICE_ID],
        dict(entry.data[CONF_MS_TOKENS]),
        entry.data.get(CONF_GM_TOKEN),
        on_tokens_updated=_save,
    )
    client = OnStarClient(session, auth, entry.data[CONF_VIN])

    try:
        await auth.async_get_access_token()
        details = await client.get_vehicle_details()
    except OnStarAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except OnStarError as err:
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = OnStarCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = OnStarRuntimeData(
        client=client,
        coordinator=coordinator,
        remote_start=RemoteStartManager(hass, entry, client),
        details=details,
        commands=_command_names(details),
        options_snapshot=dict(entry.options),
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    entry.async_on_unload(entry.runtime_data.remote_start.async_shutdown)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: OnStarConfigEntry) -> None:
    # Token refreshes also update the entry; only reload when options change.
    if dict(entry.options) != entry.runtime_data.options_snapshot:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: OnStarConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
