"""Config flow for OnStar."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import secrets
from typing import Any
import uuid

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
)

from .api import (
    OnStarApiError,
    OnStarAuth,
    OnStarAuthError,
    OnStarClient,
    OnStarError,
    build_authorize_url,
    make_pkce,
    parse_redirect,
    parse_token_json,
)
from .const import (
    CONF_ALLOW_EXTENSION,
    CONF_DEVICE_ID,
    CONF_GM_TOKEN,
    CONF_MS_TOKENS,
    CONF_RUN_MINUTES_PER_START,
    CONF_SCAN_INTERVAL,
    CONF_VIN,
    DEFAULT_ALLOW_EXTENSION,
    DEFAULT_RUN_MINUTES_PER_START,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


class OnStarConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._verifier: str | None = None
        self._auth_url: str | None = None
        self._auth: OnStarAuth | None = None
        self._vehicles: dict[str, str] = {}

    # ---- entry points ----------------------------------------------------
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["browser", "tokens"])

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="reauth_confirm", menu_options=["browser", "tokens"])

    # ---- sign in through the user's own browser (PKCE) ------------------
    async def async_step_browser(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if self._verifier is None:
            self._verifier, challenge = make_pkce()
            self._auth_url = build_authorize_url(challenge, secrets.token_urlsafe(16))

        if user_input is not None:
            session = async_get_clientsession(self.hass)
            try:
                code = parse_redirect(user_input["redirect_url"])
                ms_tokens = await OnStarAuth.exchange_code(session, code, self._verifier)
                return await self._async_from_ms_tokens(ms_tokens)
            except OnStarAuthError as err:
                _LOGGER.warning("OnStar sign-in failed: %s", err)
                errors["base"] = "invalid_code"
                # A code can only be used once; start over with a fresh link.
                self._verifier, challenge = make_pkce()
                self._auth_url = build_authorize_url(challenge, secrets.token_urlsafe(16))
            except _NoVehicles:
                errors["base"] = "no_vehicles"
            except _WrongVehicle:
                errors["base"] = "wrong_account"
            except OnStarError as err:
                _LOGGER.warning("OnStar setup failed: %s", err)
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="browser",
            data_schema=vol.Schema(
                {vol.Required("redirect_url"): TextSelector(TextSelectorConfig(multiline=True))}
            ),
            description_placeholders={"auth_url": self._auth_url or ""},
            errors=errors,
        )

    # ---- paste microsoft_tokens.json ------------------------------------
    async def async_step_tokens(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                ms_tokens = parse_token_json(user_input["tokens"])
                ms_tokens.setdefault("expires_at", 0)  # force a refresh to validate
                return await self._async_from_ms_tokens(ms_tokens)
            except OnStarAuthError as err:
                _LOGGER.warning("OnStar token import failed: %s", err)
                errors["base"] = "invalid_tokens"
            except _NoVehicles:
                errors["base"] = "no_vehicles"
            except _WrongVehicle:
                errors["base"] = "wrong_account"
            except OnStarError as err:
                _LOGGER.warning("OnStar setup failed: %s", err)
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="tokens",
            data_schema=vol.Schema(
                {vol.Required("tokens"): TextSelector(TextSelectorConfig(multiline=True))}
            ),
            errors=errors,
        )

    # ---- shared ----------------------------------------------------------
    async def _async_from_ms_tokens(self, ms_tokens: dict[str, Any]) -> ConfigFlowResult:
        session = async_get_clientsession(self.hass)
        if self.source == SOURCE_REAUTH:
            device_id = self._get_reauth_entry().data[CONF_DEVICE_ID]
        else:
            device_id = str(uuid.uuid4())
        auth = OnStarAuth(session, device_id, ms_tokens)
        try:
            await auth.async_get_access_token()
        except OnStarApiError as err:
            if "no vehicles" in str(err):
                raise _NoVehicles from err
            raise
        vins = auth.vins
        if not vins:
            raise _NoVehicles
        self._auth = auth

        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            if entry.data[CONF_VIN] not in vins:
                raise _WrongVehicle
            return self.async_update_reload_and_abort(
                entry,
                data={**entry.data, CONF_MS_TOKENS: auth.ms_tokens, CONF_GM_TOKEN: auth.gm_token},
            )

        names: dict[str, str] = {vin: f"OnStar {vin[-6:]}" for vin in vins}
        try:
            for veh in await OnStarClient(session, auth, vins[0]).get_account_vehicles():
                vin = str(veh.get("vin", "")).upper()
                if vin in names:
                    label = " ".join(str(veh[k]) for k in ("year", "make", "model") if veh.get(k))
                    if label:
                        names[vin] = label
        except OnStarError as err:
            _LOGGER.debug("Could not read garage for vehicle names: %s", err)
        self._vehicles = names

        if len(vins) == 1:
            return await self._async_create(vins[0])
        return await self.async_step_vehicle()

    async def async_step_vehicle(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self._async_create(user_input[CONF_VIN])
        configured = {e.unique_id for e in self._async_current_entries()}
        options = [
            SelectOptionDict(value=vin, label=f"{name} ({vin})")
            for vin, name in self._vehicles.items()
            if vin not in configured
        ]
        if not options:
            return self.async_abort(reason="already_configured")
        return self.async_show_form(
            step_id="vehicle",
            data_schema=vol.Schema(
                {vol.Required(CONF_VIN): SelectSelector(SelectSelectorConfig(options=options))}
            ),
        )

    async def _async_create(self, vin: str) -> ConfigFlowResult:
        assert self._auth
        await self.async_set_unique_id(vin)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=self._vehicles.get(vin, f"OnStar {vin[-6:]}"),
            data={
                CONF_VIN: vin,
                CONF_DEVICE_ID: self._auth.device_id,
                CONF_MS_TOKENS: self._auth.ms_tokens,
                CONF_GM_TOKEN: self._auth.gm_token,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> OnStarOptionsFlow:
        return OnStarOptionsFlow()


class OnStarOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                    CONF_RUN_MINUTES_PER_START: int(user_input[CONF_RUN_MINUTES_PER_START]),
                    CONF_ALLOW_EXTENSION: user_input[CONF_ALLOW_EXTENSION],
                }
            )
        opts = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL, default=opts.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL, max=720, step=5, unit_of_measurement="min",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_RUN_MINUTES_PER_START,
                        default=opts.get(CONF_RUN_MINUTES_PER_START, DEFAULT_RUN_MINUTES_PER_START),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=5, max=20, step=1, unit_of_measurement="min",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_ALLOW_EXTENSION,
                        default=opts.get(CONF_ALLOW_EXTENSION, DEFAULT_ALLOW_EXTENSION),
                    ): BooleanSelector(),
                }
            ),
        )


class _NoVehicles(OnStarError):
    pass


class _WrongVehicle(OnStarError):
    pass
