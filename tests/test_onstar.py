"""Offline tests for the OnStar integration (GM is mocked)."""

from __future__ import annotations

import base64
from datetime import timedelta
import json
import re
import time
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.onstar import api
from custom_components.onstar.const import (
    CONF_DEVICE_ID,
    CONF_GM_TOKEN,
    CONF_MS_TOKENS,
    CONF_VIN,
    DOMAIN,
)

VIN = "1G1FZ6S0XL4100001"


def jwt(claims: dict) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{b64({'alg': 'none'})}.{b64(claims)}.sig"


GM_TOKEN = {"access_token": jwt({"uid": "me@example.com", "vehs": [{"vin": VIN}]}), "expires_in": 1800}
MS_TOKEN = {
    "access_token": jwt({"email": "me@example.com"}),
    "refresh_token": "R" * 200,
    "expires_in": 3600,
}
DETAILS = {
    "vin": VIN,
    "metadata": {"metadata": {"make": "Chevrolet", "model": "Silverado", "year": "2023"}},
    "commands": {"vehicleCommands": [{"name": n} for n in ("start", "cancelStart", "lockDoor", "unlockDoor", "alert")]},
}
DIAG = {
    "status": "GOOD",
    "diagnostics": [
        {
            "name": "ODOMETER",
            "diagnosticElements": [
                {"name": "ODOMETER", "displayName": "Odometer", "value": "12345.6", "uom": "km"}
            ],
        },
        {
            "name": "TIRE_PRESSURE",
            "diagnosticElements": [
                {"name": "TIRE_PRESSURE_LF", "displayName": "Tire pressure left front", "value": "240", "uom": "kPa"},
                {"name": "TIRE_PRESSURE_STATUS", "displayName": "Tire pressure status", "value": None, "status": "GREEN", "uom": None},
            ],
        },
    ],
}
LOC = {"telemetry": {"data": {"position": {"lat": "28.5", "lng": "-81.4"}, "velocity": {"spdInKph": 0}, "session": {}}}}

S = api.SERVICE_URL


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def fast_polling():
    with patch.object(api.OnStarClient, "__init__", _fast_init):
        yield


_orig_init = api.OnStarClient.__init__


def _fast_init(self, session, auth, vin, poll_interval=0, poll_timeout=5):
    _orig_init(self, session, auth, vin, poll_interval=0, poll_timeout=5)


def mock_gm(aioclient_mock, extra=None):
    aioclient_mock.post(api.TOKEN_URL, json=MS_TOKEN)
    aioclient_mock.post(api.GM_TOKEN_URL, json=GM_TOKEN)
    aioclient_mock.get(re.compile(r".*/vehicle-details/v1/.*"), json=DETAILS)
    aioclient_mock.get(re.compile(r".*/garage-assets/.*"), json={"vehicles": [{"vin": VIN, "year": 2023, "make": "Chevrolet", "model": "Silverado"}]})
    aioclient_mock.get(re.compile(r".*/healthstatus/.*"), json=DIAG)
    aioclient_mock.get(re.compile(r".*/digitaltwin/.*"), json=LOC)
    aioclient_mock.post(re.compile(r".*/veh/cmd/v3/.*"), json={"requestId": "1", "requestTime": "2026-01-01T00:00:00Z", "status": "IN_PROGRESS", "url": f"{S}/veh/cmd/v3/status/1"})
    aioclient_mock.get(f"{S}/veh/cmd/v3/status/1", json={"requestId": "1", "requestTime": "2026-01-01T00:00:00Z", "status": "SUCCESS", "url": f"{S}/veh/cmd/v3/status/1"})


def test_parse_redirect():
    assert api.parse_redirect("msauth.com.gm.myChevrolet://auth?code=abc123&state=x") == "abc123"
    with pytest.raises(api.OnStarAuthError):
        api.parse_redirect("msauth.com.gm.myChevrolet://auth?error=access_denied&error_description=nope")
    assert api.parse_token_json(json.dumps(MS_TOKEN))["refresh_token"] == "R" * 200


async def test_browser_flow(hass: HomeAssistant, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "browser"})
    assert result["type"] is FlowResultType.FORM
    assert "custlogin.gm.com" in result["description_placeholders"]["auth_url"]
    with patch("custom_components.onstar.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": "msauth.com.gm.myChevrolet://auth?code=XYZ&state=s"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "2023 Chevrolet Silverado"
    assert result["data"][CONF_VIN] == VIN
    sent = [c for c in aioclient_mock.mock_calls if str(c[1]) == api.TOKEN_URL][0][2]
    assert sent["grant_type"] == "authorization_code" and sent["code"] == "XYZ" and sent["code_verifier"]


def _entry(hass) -> MockConfigEntry:
    now = int(time.time())
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=VIN,
        title="2023 Chevrolet Silverado",
        data={
            CONF_VIN: VIN,
            CONF_DEVICE_ID: "dev",
            CONF_MS_TOKENS: {**MS_TOKEN, "expires_at": now - 10},  # force refresh path
            CONF_GM_TOKEN: None,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_setup_and_entities(hass: HomeAssistant, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    states = {s.entity_id: s for s in hass.states.async_all()}
    odo = next(s for e, s in states.items() if e.endswith("odometer"))
    assert float(odo.state) == 12345.6 and odo.attributes["unit_of_measurement"] == "km"
    tire = next(s for e, s in states.items() if e.endswith("tire_pressure_left_front"))
    assert tire.attributes["unit_of_measurement"] == "kPa"
    status = next(s for e, s in states.items() if e.endswith("tire_pressure_status"))
    assert status.state == "GREEN"
    tracker = next(s for e, s in states.items() if e.startswith("device_tracker."))
    assert tracker.attributes["latitude"] == 28.5
    assert any(e.startswith("lock.") for e in states)
    assert any(e.endswith("remote_start_run_time") for e in states)
    # tokens were refreshed and persisted
    assert entry.data[CONF_GM_TOKEN]["access_token"] == GM_TOKEN["access_token"]

    lock = next(e for e in states if e.startswith("lock."))
    await hass.services.async_call("lock", "lock", {"entity_id": lock}, blocking=True)
    assert hass.states.get(lock).state == "locked"
    assert any("/veh/cmd/v3/lock/" in str(c[1]) for c in aioclient_mock.mock_calls)


def _cmds(aioclient_mock, name):
    return [c for c in aioclient_mock.mock_calls if c[0] == "POST" and f"/veh/cmd/v3/{name}/" in str(c[1])]


@pytest.mark.parametrize(
    ("minutes", "starts", "cancel_after"),
    [
        (5, 1, 5),      # shorter than a cycle -> cancel at 5 min
        (15, 2, 15),    # extend at 8.5 min, cancel at 15
        (30, 2, None),  # capped at 18.5 min, car shuts itself off
        (10, 1, None),  # exactly one cycle
    ],
)
async def test_remote_start_run_time(hass, aioclient_mock, freezer, minutes, starts, cancel_after) -> None:
    mock_gm(aioclient_mock)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": minutes}, blocking=True)
    assert len(_cmds(aioclient_mock, "start")) == 1
    ends = next(s for s in hass.states.async_all() if s.entity_id.endswith("remote_start_ends"))
    assert ends.state not in ("unknown", "unavailable")

    for _ in range(0, 21 * 60, 30):
        freezer.tick(timedelta(seconds=30))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    assert len(_cmds(aioclient_mock, "start")) == starts
    assert len(_cmds(aioclient_mock, "cancelStart")) == (1 if cancel_after else 0)
    ends = next(s for s in hass.states.async_all() if s.entity_id.endswith("remote_start_ends"))
    assert ends.state == "unknown"


async def test_cancel_timing(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 6}, blocking=True)
    freezer.tick(timedelta(minutes=5, seconds=50))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not _cmds(aioclient_mock, "cancelStart")
    freezer.tick(timedelta(seconds=20))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(_cmds(aioclient_mock, "cancelStart")) == 1


async def test_auth_failure_starts_reauth(hass, aioclient_mock) -> None:
    aioclient_mock.post(api.TOKEN_URL, status=400, json={"error": "invalid_grant", "error_description": "AADB2C90080 expired"})
    entry = _entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_reauth_flow(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    entry = _entry(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "browser"})
    with patch("custom_components.onstar.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": "msauth.com.gm.myChevrolet://auth?code=NEW"}
        )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data[CONF_DEVICE_ID] == "dev"


async def test_v1_fallback(hass, aioclient_mock) -> None:
    aioclient_mock.post(re.compile(r".*/veh/cmd/v3/.*"), status=400, json={"message": "Bad Request"})
    aioclient_mock.post(re.compile(r".*/api/v1/account/vehicles/.*/commands/lockDoor"),
                        json={"commandResponse": {"status": "success", "requestTime": "x"}})
    aioclient_mock.post(api.TOKEN_URL, json=MS_TOKEN)
    aioclient_mock.post(api.GM_TOKEN_URL, json=GM_TOKEN)
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    auth = api.OnStarAuth(async_get_clientsession(hass), "dev", {**MS_TOKEN, "expires_at": 0})
    client = api.OnStarClient(async_get_clientsession(hass), auth, VIN)
    await client.lock()
    assert client._cmd_version == "v1"
