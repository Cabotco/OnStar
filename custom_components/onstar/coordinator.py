"""Data coordinator and remote-start timer for OnStar."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import OnStarAuthError, OnStarClient, OnStarError, OnStarRateLimited
from .const import (
    CONF_ALLOW_EXTENSION,
    CONF_RUN_MINUTES_PER_START,
    CONF_SCAN_INTERVAL,
    DEFAULT_ALLOW_EXTENSION,
    DEFAULT_RUN_MINUTES_PER_START,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EXTEND_LEAD_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

type OnStarConfigEntry = ConfigEntry[OnStarRuntimeData]


@dataclass
class OnStarRuntimeData:
    client: OnStarClient
    coordinator: OnStarCoordinator
    remote_start: RemoteStartManager
    details: dict[str, Any]
    commands: set[str] | None  # None = unknown, assume everything
    options_snapshot: dict[str, Any] = field(default_factory=dict)


class OnStarCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls diagnostics and the (cached) digital-twin location."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: OnStarClient) -> None:
        minutes = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {client.vin}",
            update_interval=timedelta(minutes=minutes),
        )
        self.client = client
        self.units: dict[str, str] = {}  # last good unit per element (GM sometimes sends null)

    async def _async_update_data(self) -> dict[str, Any]:
        previous = self.data or {}
        results = await asyncio.gather(
            self.client.diagnostics(), self.client.location(refresh=False), return_exceptions=True
        )
        for res in results:
            if isinstance(res, OnStarAuthError):
                raise ConfigEntryAuthFailed(str(res)) from res
        diag, loc = results
        if isinstance(diag, Exception) and isinstance(loc, Exception):
            if isinstance(diag, OnStarRateLimited):
                raise UpdateFailed(f"Rate limited by GM: {diag}") from diag
            raise UpdateFailed(f"OnStar update failed: {diag}") from diag
        for name, res in (("diagnostics", diag), ("location", loc)):
            if isinstance(res, Exception):
                _LOGGER.warning("OnStar %s update failed, keeping last value: %s", name, res)
        return {
            "diagnostics": previous.get("diagnostics", {}) if isinstance(diag, Exception) else diag,
            "location": previous.get("location", {}) if isinstance(loc, Exception) else loc,
        }

    async def async_refresh_location(self) -> None:
        """Ask the car for a fresh position (slow, counts against GM limits)."""
        try:
            loc = await self.client.location(refresh=True)
        except OnStarAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except OnStarError as err:
            raise HomeAssistantError(f"Location refresh failed: {err}") from err
        self.async_set_updated_data({**(self.data or {}), "location": loc})


class RemoteStartManager:
    """Gives remote start an adjustable run time.

    GM's API has no duration parameter, so:
      * shorter than one cycle -> start, then send cancelStart at the requested time
      * longer than one cycle  -> start, send a second start shortly before the first
        cycle ends (GM allows one extension), then cancel at the requested time
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: OnStarClient) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.ends_at: datetime | None = None
        self.extended = False
        self.last_error: str | None = None
        self.run_minutes: float | None = None  # set by the run-time number entity
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []

    # ---- config ----------------------------------------------------------
    @property
    def per_start_minutes(self) -> int:
        return int(self.entry.options.get(CONF_RUN_MINUTES_PER_START, DEFAULT_RUN_MINUTES_PER_START))

    @property
    def allow_extension(self) -> bool:
        return bool(self.entry.options.get(CONF_ALLOW_EXTENSION, DEFAULT_ALLOW_EXTENSION))

    @property
    def max_minutes(self) -> float:
        per = self.per_start_minutes
        if not self.allow_extension:
            return per
        return per - EXTEND_LEAD_SECONDS / 60 + per

    @property
    def is_running(self) -> bool:
        return self.ends_at is not None and self.ends_at > dt_util.utcnow()

    # ---- listeners -------------------------------------------------------
    @callback
    def async_add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(cb)

        def _remove() -> None:
            self._listeners.remove(cb)

        return _remove

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    @callback
    def _clear_timers(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def async_shutdown(self) -> None:
        self._clear_timers()

    # ---- actions ---------------------------------------------------------
    async def async_start(self, minutes: float) -> None:
        if minutes <= 0:
            raise HomeAssistantError("Run time must be more than 0 minutes")
        capped = min(float(minutes), self.max_minutes)
        if capped < minutes:
            _LOGGER.info(
                "Requested %s min remote start; capping to %.1f min (vehicle limit)", minutes, capped
            )
        self._clear_timers()
        await self._send(self.client.start, "Remote start")

        per = self.per_start_minutes
        now = dt_util.utcnow()
        self.extended = False
        self.ends_at = now + timedelta(minutes=capped)

        extend_at = per * 60 - EXTEND_LEAD_SECONDS
        if capped * 60 > per * 60:
            self._unsubs.append(async_call_later(self.hass, extend_at, self._async_extend))
        if capped < per or (capped > per and capped < self.max_minutes):
            self._unsubs.append(async_call_later(self.hass, capped * 60, self._async_timed_cancel))
        else:
            # Let the car shut itself off; just clear our state afterwards.
            self._unsubs.append(async_call_later(self.hass, capped * 60, self._async_expired))
        self._notify()

    async def async_cancel(self) -> None:
        self._clear_timers()
        await self._send(self.client.cancel_start, "Cancel remote start")
        self.ends_at = None
        self._notify()

    async def _async_extend(self, _now: datetime) -> None:
        try:
            await self.client.start()
            self.extended = True
        except OnStarError as err:
            self.last_error = f"Extension failed: {err}"
            _LOGGER.error("OnStar remote start extension failed: %s", err)
            # The first cycle will end on its own; reflect that.
            self._clear_timers()
            self.ends_at = dt_util.utcnow() + timedelta(seconds=EXTEND_LEAD_SECONDS)
            self._unsubs.append(
                async_call_later(self.hass, EXTEND_LEAD_SECONDS, self._async_expired)
            )
        self._notify()

    async def _async_timed_cancel(self, _now: datetime) -> None:
        self._unsubs.clear()
        try:
            await self.client.cancel_start()
        except OnStarError as err:
            self.last_error = f"Timed shutoff failed: {err}"
            _LOGGER.error("OnStar timed remote start shutoff failed: %s", err)
        self.ends_at = None
        self._notify()

    @callback
    def _async_expired(self, _now: datetime) -> None:
        self._unsubs.clear()
        self.ends_at = None
        self._notify()

    async def _send(self, fn: Callable, label: str) -> None:
        try:
            await fn()
            self.last_error = None
        except OnStarAuthError as err:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError(f"{label} failed: sign-in expired") from err
        except OnStarError as err:
            self.last_error = f"{label} failed: {err}"
            raise HomeAssistantError(self.last_error) from err
