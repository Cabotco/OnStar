"""Async client for GM's (unofficial) OnStar API.

Ported from BigThunderSR/OnStarJS (MIT). GM's automated login needs a stealth
browser to get past bot detection, so this client never performs a scripted
sign-in. The user signs in once in their own browser (PKCE authorization code
flow); after that this client only refreshes tokens:

    Microsoft B2C refresh token -> B2C access token -> GM API token (exchange)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp

_LOGGER = logging.getLogger(__name__)

# --- Microsoft B2C (GM customer login) ------------------------------------
CLIENT_ID = "3ff30506-d242-4bed-835b-422bf992622e"
REDIRECT_URI = "msauth.com.gm.myChevrolet://auth"
B2C_BASE = (
    "https://custlogin.gm.com/gmb2cprod.onmicrosoft.com/"
    "b2c_1a_seamless_mobile_signuporsignin/v2.0"
)
AUTHORIZE_URL = f"{B2C_BASE.replace('/v2.0', '/oauth2/v2.0')}/authorize"
TOKEN_URL = f"{B2C_BASE.replace('/v2.0', '/oauth2/v2.0')}/token"
SCOPE = (
    f"https://gmb2cprod.onmicrosoft.com/{CLIENT_ID}/Test.Read "
    "openid profile offline_access"
)
BROWSER_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 15_8_3 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.6.6 Mobile/15E148 "
    "Safari/604.1"
)

# --- GM API ----------------------------------------------------------------
SERVICE_URL = "https://na-mobile-api.gm.com"
GM_TOKEN_URL = f"{SERVICE_URL}/sec/authz/v3/oauth/token"
GM_SCOPE = "onstar gmoc user_trailer user msso priv"
APP_VERSION = "8.23.0"
APP_VERSION_HEADER = "myOwner-chevrolet-android-8.23.0-0"
API_UA = "myOwner App"

TOKEN_SKEW = 5 * 60  # refresh tokens this many seconds before they expire
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=45)


class OnStarError(Exception):
    """Base error."""


class OnStarAuthError(OnStarError):
    """Tokens are invalid; the user has to sign in again."""


class OnStarApiError(OnStarError):
    """The API returned an error."""

    def __init__(self, message: str, status: int | None = None, data: Any = None):
        super().__init__(message)
        self.status = status
        self.data = data


class OnStarRateLimited(OnStarApiError):
    """GM returned HTTP 429."""


class OnStarCommandFailed(OnStarApiError):
    """The vehicle reported the command as failed or it timed out."""


# --- helpers ---------------------------------------------------------------
def decode_jwt(token: str) -> dict[str, Any]:
    """Decode a JWT payload without verifying it (we only read claims)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError) as err:
        raise OnStarAuthError("Token is not a valid JWT") from err


def make_pkce() -> tuple[str, str]:
    """Return (code_verifier, code_challenge)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def build_authorize_url(code_challenge: str, state: str) -> str:
    """URL the user opens in their own browser to sign in."""
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPE,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
        "bundleID": "com.gm.myChevrolet",
        "mode": "dark",
        "evar25": "mobile_mychevrolet_chevrolet_us_app_launcher_sign_in_or_create_account",
        "channel": "lightreg",
        "ui_locales": "en-US",
        "brand": "chevrolet",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def parse_redirect(text: str) -> str:
    """Pull the authorization code out of a pasted redirect URL (or bare code)."""
    text = text.strip().strip('"').strip("'")
    if "code=" not in text and "error" not in text and "://" not in text:
        if len(text) > 20:
            return text  # looks like a bare code
        raise OnStarAuthError("No authorization code found")
    query = urlparse(text).query or text.split("?", 1)[-1]
    params = parse_qs(query)
    if "error" in params:
        desc = params.get("error_description", params["error"])[0]
        raise OnStarAuthError(f"Sign-in returned an error: {desc}")
    if "code" not in params:
        raise OnStarAuthError("No authorization code found")
    return params["code"][0]


def parse_token_json(text: str) -> dict[str, Any]:
    """Accept a microsoft_tokens.json body or a bare refresh token."""
    text = text.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError as err:
            raise OnStarAuthError("Token JSON could not be parsed") from err
        if not data.get("refresh_token") and not data.get("access_token"):
            raise OnStarAuthError("Token JSON has no refresh_token")
        return data
    if len(text) > 100:
        return {"refresh_token": text}
    raise OnStarAuthError("That doesn't look like a token")


def _normalise_ms_tokens(data: dict[str, Any]) -> dict[str, Any]:
    now = int(time.time())
    out = {k: v for k, v in data.items() if v is not None}
    if "expires_at" not in out and "expires_in" in out:
        out["expires_at"] = now + int(out["expires_in"])
    if data.get("refresh_token"):
        out.setdefault("refresh_obtained_at", now)
    return out


# --- auth ------------------------------------------------------------------
class OnStarAuth:
    """Holds and refreshes the Microsoft + GM tokens."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        device_id: str,
        ms_tokens: dict[str, Any],
        gm_token: dict[str, Any] | None = None,
        on_tokens_updated: Callable[[dict[str, Any], dict[str, Any] | None], Awaitable[None] | None]
        | None = None,
    ) -> None:
        self._session = session
        self.device_id = device_id
        self.ms_tokens = ms_tokens
        self.gm_token = gm_token
        self._on_tokens_updated = on_tokens_updated
        self._lock = asyncio.Lock()

    # PKCE code -> MS tokens (used by the config flow)
    @classmethod
    async def exchange_code(
        cls, session: aiohttp.ClientSession, code: str, verifier: str
    ) -> dict[str, Any]:
        data = {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
            "scope": SCOPE,
        }
        return _normalise_ms_tokens(await cls._post_b2c(session, data))

    @staticmethod
    async def _post_b2c(session: aiohttp.ClientSession, data: dict[str, str]) -> dict[str, Any]:
        async with session.post(
            TOKEN_URL,
            data=data,
            headers={"Accept": "application/json", "User-Agent": BROWSER_UA},
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            try:
                body = await resp.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError):
                body = {"error": "non_json", "error_description": (await resp.text())[:200]}
        if resp.status >= 400 or "access_token" not in body:
            desc = str(body.get("error_description") or body.get("error") or resp.status)
            if resp.status in (400, 401) or "invalid_grant" in desc or "AADB2C90080" in desc:
                raise OnStarAuthError(f"GM sign-in rejected the token: {desc[:200]}")
            raise OnStarApiError(f"GM sign-in server error: {desc[:200]}", resp.status)
        return body

    async def _refresh_ms(self) -> None:
        refresh = self.ms_tokens.get("refresh_token")
        if not refresh:
            raise OnStarAuthError("Microsoft access token expired and there is no refresh token")
        _LOGGER.debug("Refreshing Microsoft B2C access token")
        body = await self._post_b2c(
            self._session,
            {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": refresh},
        )
        new = _normalise_ms_tokens(body)
        new.setdefault("refresh_token", refresh)
        if new["refresh_token"] != refresh:
            new["refresh_obtained_at"] = int(time.time())
        else:
            new["refresh_obtained_at"] = self.ms_tokens.get("refresh_obtained_at", int(time.time()))
        self.ms_tokens = new

    async def _exchange_gm(self) -> None:
        _LOGGER.debug("Exchanging Microsoft token for GM API token")
        async with self._session.post(
            GM_TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": self.ms_tokens["access_token"],
                "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "scope": GM_SCOPE,
                "device_id": self.device_id,
            },
            headers={"Accept": "application/json", "User-Agent": API_UA},
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            try:
                body = await resp.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError):
                body = {}
            status = resp.status
        if status == 401:
            raise OnStarAuthError("GM rejected the Microsoft access token")
        if status == 429:
            raise OnStarRateLimited("GM token endpoint rate limited", status)
        if status >= 400 or "access_token" not in body:
            raise OnStarApiError(f"GM token exchange failed ({status})", status, body)
        if not decode_jwt(body["access_token"]).get("vehs"):
            # GM sometimes returns a token with no vehicles; keep the MS tokens
            # and let the next poll retry rather than forcing a new sign-in.
            raise OnStarApiError("GM API token had no vehicles; will retry", status)
        body["expires_at"] = int(time.time()) + int(body.get("expires_in", 1800))
        self.gm_token = body

    async def async_get_access_token(self, force: bool = False) -> str:
        """Return a valid GM API bearer token, refreshing as needed."""
        async with self._lock:
            now = time.time()
            if (
                not force
                and self.gm_token
                and self.gm_token.get("expires_at", 0) > now + TOKEN_SKEW
            ):
                return self.gm_token["access_token"]
            if force or self.ms_tokens.get("expires_at", 0) <= now + TOKEN_SKEW:
                await self._refresh_ms()
            try:
                await self._exchange_gm()
            except OnStarAuthError:
                # MS access token may have been revoked early; refresh once.
                await self._refresh_ms()
                await self._exchange_gm()
            if self._on_tokens_updated:
                res = self._on_tokens_updated(self.ms_tokens, self.gm_token)
                if asyncio.iscoroutine(res):
                    await res
            return self.gm_token["access_token"]

    @property
    def vins(self) -> list[str]:
        if not self.gm_token:
            return []
        return [v.get("vin", "").upper() for v in decode_jwt(self.gm_token["access_token"]).get("vehs", [])]

    @property
    def username(self) -> str | None:
        for tok in (self.ms_tokens.get("access_token"), (self.gm_token or {}).get("access_token")):
            if tok:
                claims = decode_jwt(tok)
                for key in ("email", "name", "uid"):
                    if isinstance(claims.get(key), str):
                        return claims[key]
        return None


# --- API -------------------------------------------------------------------
IN_PROGRESS = {"inprogress", "in_progress", "pending", "submitted", "queued"}
SUCCESS = {"success", "completed", "complete"}
FAILURE = {"failure", "failed", "error"}

# v3 name -> legacy v1 name
V1_NAMES = {
    "lock": "lockDoor",
    "unlock": "unlockDoor",
    "start": "start",
    "cancelStart": "cancelStart",
    "alert": "alert",
    "cancelAlert": "cancelAlert",
    "lockTrunk": "lockTrunk",
    "unlockTrunk": "unlockTrunk",
}


class OnStarClient:
    """Talks to GM's vehicle API for one VIN."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        auth: OnStarAuth,
        vin: str,
        poll_interval: float = 6,
        poll_timeout: float = 90,
    ) -> None:
        self._session = session
        self.auth = auth
        self.vin = vin.upper()
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout
        self._cmd_version: str | None = None  # "v3" or "v1", learned per session

    async def _request(
        self,
        method: str,
        url: str,
        body: Any = None,
        extra_headers: dict[str, str] | None = None,
        _retry: bool = True,
    ) -> Any:
        token = await self.auth.async_get_access_token()
        headers = {
            "Accept": "application/json",
            "Accept-Language": "en-US",
            "appversion": APP_VERSION_HEADER,
            "locale": "en-US",
            "Content-Type": "application/json; charset=UTF-8",
            "User-Agent": API_UA,
            "push-request": "allow",
            "Authorization": f"Bearer {token}",
            **(extra_headers or {}),
        }
        kwargs: dict[str, Any] = {"headers": headers, "timeout": REQUEST_TIMEOUT}
        if method == "POST":
            kwargs["data"] = json.dumps(body if body is not None else {})
        try:
            async with self._session.request(method, url, **kwargs) as resp:
                text = await resp.text()
                status = resp.status
                retry_after = resp.headers.get("Retry-After")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise OnStarApiError(f"Network error talking to GM: {err}") from err

        try:
            data = json.loads(text) if text else ""
        except ValueError:
            data = text

        if status == 401 and _retry:
            await self.auth.async_get_access_token(force=True)
            return await self._request(method, url, body, extra_headers, _retry=False)
        if status == 401:
            raise OnStarAuthError("GM API rejected the token")
        if status == 429:
            raise OnStarRateLimited(
                f"GM rate limit hit (retry after {retry_after or '?'}s)", status, data
            )
        if status >= 400:
            raise OnStarApiError(f"GM API error {status} for {url.split('?')[0]}", status, data)
        return data

    # ---- data ------------------------------------------------------------
    async def get_account_vehicles(self) -> list[dict[str, Any]]:
        data = await self._request(
            "GET",
            f"{SERVICE_URL}/API-10278/mbff/garage-assets/v1/assets",
            extra_headers=self._garage_headers(),
        )
        return data.get("vehicles", []) if isinstance(data, dict) else []

    async def get_vehicle_details(self) -> dict[str, Any]:
        data = await self._request(
            "GET",
            f"{SERVICE_URL}/API-10276/mbff/vehicle-details/v1/{self.vin}/details"
            "?include=metadata%2Ccommands%2ConstarInfo",
            extra_headers=self._garage_headers(),
        )
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _garage_headers() -> dict[str, str]:
        return {"channel": "MOBILE", "app": "myChevrolet", "app-version": APP_VERSION}

    async def diagnostics(self) -> dict[str, Any]:
        data = await self._request(
            "GET", f"{SERVICE_URL}/api/v1/vh/vehiclehealth/v1/healthstatus/{self.vin}"
        )
        return data if isinstance(data, dict) else {}

    async def location(self, refresh: bool = False) -> dict[str, Any]:
        """Digital-twin telemetry. refresh=True asks the car for a fresh fix."""
        base = f"{SERVICE_URL}/veh/datadelivery/digitaltwin/v1/vehicles/{self.vin}"
        data = await self._request("GET", f"{base}?sms={'true' if refresh else 'false'}&region=na")
        if refresh:
            deadline = time.monotonic() + self.poll_timeout
            while _pending(data) == "PENDING" and time.monotonic() < deadline:
                await asyncio.sleep(self.poll_interval)
                data = await self._request("GET", f"{base}?sms=false&region=na")
        return data if isinstance(data, dict) else {}

    # ---- commands --------------------------------------------------------
    async def command(self, name: str, v3_body: Any = None, v1_body: Any = None) -> dict[str, Any]:
        """Send a command (v3 first, v1 fallback) and wait for it to finish."""
        v1_body = v1_body if v1_body is not None else v3_body
        v3_url = f"{SERVICE_URL}/veh/cmd/v3/{name}/{self.vin}"
        v1_url = f"{SERVICE_URL}/api/v1/account/vehicles/{self.vin}/commands/{V1_NAMES.get(name, name)}"

        if self._cmd_version == "v1":
            return await self._run(v1_url, v1_body)
        try:
            result = await self._run(v3_url, v3_body)
            self._cmd_version = "v3"
            return result
        except OnStarApiError as err:
            if err.status != 400 or isinstance(err, OnStarCommandFailed):
                raise
            _LOGGER.debug("v3 %s returned 400, trying legacy v1 API", name)
            result = await self._run(v1_url, v1_body)
            self._cmd_version = "v1"
            return result

    async def _run(self, url: str, body: Any) -> dict[str, Any]:
        data = await self._request("POST", url, body)
        deadline = time.monotonic() + self.poll_timeout
        while True:
            status, poll_url, ctype = _command_status(data)
            if status is None or status in SUCCESS:
                return data if isinstance(data, dict) else {}
            if status in FAILURE:
                raise OnStarCommandFailed("Vehicle reported the command failed", None, data)
            if not poll_url or ctype == "connect":
                return data
            if time.monotonic() > deadline:
                raise OnStarCommandFailed("Timed out waiting for the vehicle", None, data)
            await asyncio.sleep(self.poll_interval)
            data = await self._request("GET", poll_url)

    async def start(self) -> dict[str, Any]:
        return await self.command("start")

    async def cancel_start(self) -> dict[str, Any]:
        return await self.command("cancelStart")

    async def lock(self) -> dict[str, Any]:
        return await self.command("lock", {"lockDoorRequest": {"delay": 0}})

    async def unlock(self) -> dict[str, Any]:
        return await self.command("unlock", {"unlockDoorRequest": {"delay": 0}})

    async def lock_trunk(self) -> dict[str, Any]:
        return await self.command("lockTrunk", {"lockTrunkRequest": {"delay": 0}})

    async def unlock_trunk(self) -> dict[str, Any]:
        return await self.command("unlockTrunk", {"unlockTrunkRequest": {"delay": 0}})

    async def alert(self, honk: bool = True, flash: bool = True, duration: int = 1) -> dict[str, Any]:
        action = [a for a, on in (("Honk", honk), ("Flash", flash)) if on]
        body = {
            "action": action,
            "delay": 0,
            "duration": duration,
            "override": ["DoorOpen", "IgnitionOn"],
        }
        return await self.command("alert", body, {"alertRequest": body})

    async def cancel_alert(self) -> dict[str, Any]:
        return await self.command("cancelAlert")


def _pending(data: Any) -> str | None:
    try:
        return data["telemetry"]["data"]["session"]["updatePending"]
    except (KeyError, TypeError):
        return None


def _command_status(data: Any) -> tuple[str | None, str | None, str | None]:
    if not isinstance(data, dict):
        return None, None, None
    src = data.get("commandResponse") if isinstance(data.get("commandResponse"), dict) else data
    status = src.get("status")
    return (
        str(status).lower().replace(" ", "") if status else None,
        src.get("url"),
        src.get("type"),
    )
