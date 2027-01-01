"""Async Tuya Smart App API client for the Tuya Peephole Camera integration.

Ports the synchronous prototype (auth_example.py) to fully async aiohttp,
replacing hand-rolled RSA with the cryptography library.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_der_public_key

from .const import API_TIMEOUT, MQTT_WEBRTC_CACHE_TTL
from .exceptions import TuyaApiError, TuyaAuthError

_LOGGER = logging.getLogger(__name__)

# Error codes/messages Tuya returns when the web session (cookie) has expired
# or was replaced by a login elsewhere. Recoverable by logging in again.
_SESSION_INVALID_ERRORS = frozenset({"USER_SESSION_INVALID", "USER_SESSION_LOSS"})

# Endpoints used by async_login itself; they must never trigger a re-login.
_LOGIN_PATHS = frozenset({"/api/login/token", "/api/private/email/login"})


class TuyaSessionExpiredError(TuyaApiError):
    """Raised when the Tuya web session is no longer valid."""


class TuyaSmartAPI:
    """Async Tuya Smart App API client.

    Handles authentication (RSA+MD5+PEM flow), WebRTC config retrieval,
    and MQTT credential retrieval for the Tuya Smart platform.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        email: str,
        password: str,
        country_code: str = "EU",
    ) -> None:
        """Initialize the API client.

        Args:
            session: aiohttp.ClientSession (from async_create_clientsession).
            host: Tuya Smart API host (e.g. protect-eu.ismartlife.me).
            email: User email for Tuya Smart App account.
            password: User password (encrypted before sending).
            country_code: Region code (e.g. EU, US, CN).
        """
        self._session = session
        self._host = host
        self._email = email
        self._password = password
        self._country_code = country_code

        # Public session state (populated after login)
        self.sid: str | None = None
        self.uid: str | None = None
        self.mqtt_url: str | None = None

        # Login lock to prevent concurrent login race conditions
        self._login_lock = asyncio.Lock()
        # Bumped on every successful login, so concurrent callers that hit an
        # expired session re-login only once.
        self._login_generation = 0

        # Caches for WebRTC and MQTT config (5-minute TTL)
        self._webrtc_cache: dict[str, Any] | None = None
        self._webrtc_cache_time: float = 0
        self._mqtt_cache: dict[str, Any] | None = None
        self._mqtt_cache_time: float = 0

        # Message center cache (event history)

    async def _post(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        """POST JSON to Tuya Smart API, re-logging in once if the session expired.

        Tuya can invalidate the web session before the proactive refresh
        (e.g. when the same account logs in elsewhere). On
        USER_SESSION_INVALID the client logs in again and retries the
        request once.
        """
        generation = self._login_generation
        try:
            return await self._request(path, data)
        except TuyaSessionExpiredError:
            if path in _LOGIN_PATHS:
                raise
            _LOGGER.debug("Tuya session expired, logging in again")
            await self.async_login(stale_generation=generation)
            return await self._request(path, data)

    async def _request(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        """POST JSON to Tuya Smart API and return parsed response.

        Args:
            path: API endpoint path (e.g. /api/login/token).
            data: Request body as dict.

        Returns:
            Parsed JSON response dict.

        Raises:
            TuyaAuthError: On authentication failures (USER_PASSWD_WRONG, USER_NOT_EXISTS).
            TuyaApiError: On network errors, timeouts, or non-auth API errors.
        """
        url = f"https://{self._host}{path}"
        timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)

        try:
            async with self._session.post(
                url,
                json=data,
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "Accept": "*/*",
                    "Origin": f"https://{self._host}",
                },
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    # The portal answers unknown endpoints with an empty
                    # non-JSON body (e.g. 501 Not Implemented).
                    raise TuyaApiError(
                        f"HTTP {resp.status} from {path}"
                    )
                result: dict[str, Any] = await resp.json(content_type=None)
        except aiohttp.ClientError as err:
            raise TuyaApiError(f"API request failed: {err}") from err
        except TimeoutError as err:
            raise TuyaApiError(f"API request timed out: {path}") from err
        except ValueError as err:
            raise TuyaApiError(f"Invalid JSON from {path}: {err}") from err

        if not result.get("success"):
            error_code = result.get("errorCode", "unknown")
            error_msg = result.get("errorMsg", str(result))
            if error_code in ("USER_PASSWD_WRONG", "USER_NOT_EXISTS"):
                raise TuyaAuthError(f"Authentication failed: {error_msg}")
            if (
                error_code in _SESSION_INVALID_ERRORS
                or error_msg in _SESSION_INVALID_ERRORS
            ):
                raise TuyaSessionExpiredError(
                    f"API error {error_code}: {error_msg}"
                )
            raise TuyaApiError(f"API error {error_code}: {error_msg}")

        return result

    async def async_login(
        self, max_retries: int = 3, stale_generation: int | None = None
    ) -> dict[str, Any]:
        """Perform full Tuya login: token -> RSA encrypt password -> login.

        Step 1: POST /api/login/token to get token + RSA public key (pbKey).
        Step 2: MD5(password) -> RSA PKCS1v15 encrypt -> hex.
        Step 3: POST /api/private/email/login to get sid, uid, mobileMqttsUrl.

        Retries on SYSTEM_ERROR (Tuya API is intermittent for some regions).

        Args:
            max_retries: Attempts on SYSTEM_ERROR.
            stale_generation: When re-logging in after an expired session,
                the login generation the failed request used. If another
                caller already logged in since then, the login is skipped.

        Returns:
            Login result dict containing sid, uid, domain info.

        Raises:
            TuyaAuthError: On wrong credentials.
            TuyaApiError: On network or API errors after all retries.
        """
        async with self._login_lock:
            if (
                stale_generation is not None
                and stale_generation != self._login_generation
            ):
                return {}

            last_error: Exception | None = None

            for attempt in range(1, max_retries + 1):
                try:
                    # Step 1: Get token + RSA public key (fresh each attempt)
                    token_resp = await self._post(
                        "/api/login/token",
                        {
                            "countryCode": self._country_code,
                            "username": self._email,
                            "isUid": False,
                        },
                    )
                    td = token_resp["result"]
                    token = td["token"]
                    pb_key = td.get("pbKey", td.get("publicKey"))

                    # Step 2: RSA encrypt MD5(password)
                    der_bytes = base64.b64decode(pb_key)
                    public_key = load_der_public_key(der_bytes)
                    passwd_md5 = hashlib.md5(self._password.encode()).hexdigest()
                    encrypted = public_key.encrypt(
                        passwd_md5.encode(), padding.PKCS1v15()
                    )
                    encrypted_hex = encrypted.hex()

                    # Step 3: Login
                    login_resp = await self._post(
                        "/api/private/email/login",
                        {
                            "countryCode": self._country_code,
                            "email": self._email,
                            "passwd": encrypted_hex,
                            "token": token,
                            "ifencrypt": 1,
                            "options": '{"group":1}',
                        },
                    )

                    result = login_resp["result"]
                    self.sid = result["sid"]
                    self.uid = result["uid"]
                    self.mqtt_url = result["domain"]["mobileMqttsUrl"]
                    self._login_generation += 1

                    _LOGGER.debug("Tuya login successful (attempt=%d)", attempt)
                    return result

                except TuyaAuthError:
                    raise  # Wrong password — don't retry
                except TuyaApiError as err:
                    last_error = err
                    if "SYSTEM_ERROR" in str(err) and attempt < max_retries:
                        _LOGGER.warning(
                            "Tuya SYSTEM_ERROR on attempt %d/%d, retrying in %ds...",
                            attempt, max_retries, attempt * 2,
                        )
                        await asyncio.sleep(attempt * 2)
                        continue
                    raise

            raise last_error or TuyaApiError("Login failed after retries")

    async def async_get_device_list(self) -> list[dict[str, Any]]:
        """Get list of user's devices from Tuya Smart App API.

        Returns list of devices with id, name, localKey, category, etc.
        Used during config flow to let user pick their camera device.
        """
        resp = await self._post(
            "/api/discovery/pns/device/list",
            {"type": "all"},
        )
        result = resp.get("result", [])
        # API may return list directly or nested in "list" key
        if isinstance(result, dict):
            devices = result.get("list", result.get("devices", []))
        else:
            devices = result
        _LOGGER.debug("Device list: found %d devices", len(devices))
        return devices

    async def async_get_device_list_fallback(self) -> list[dict[str, Any]]:
        """Fallback: get devices via home list → device list per home."""
        _LOGGER.debug("Trying fallback: /api/home/list → per-home device list")
        homes_resp = await self._post("/api/home/list", {})
        homes = homes_resp.get("result", [])
        if isinstance(homes, dict):
            homes = homes.get("list", [])

        all_devices: list[dict[str, Any]] = []
        for home in homes:
            home_id = home.get("homeId") or home.get("id")
            if not home_id:
                continue
            try:
                dev_resp = await self._post(
                    "/api/home/devices",
                    {"homeId": home_id},
                )
                result = dev_resp.get("result", [])
                if isinstance(result, dict):
                    devs = result.get("list", result.get("devices", []))
                else:
                    devs = result
                all_devices.extend(devs)
            except TuyaApiError:
                _LOGGER.debug("Failed to get devices for home %s", home_id)
                continue

        _LOGGER.debug("Fallback found %d devices across %d homes", len(all_devices), len(homes))
        return all_devices

    async def async_get_webrtc_config(self, device_id: str) -> dict[str, Any]:
        """Get WebRTC configuration for a device.

        Retrieves motoId, auth, skill, and supportsWebrtc from the Tuya API.
        Results are cached for MQTT_WEBRTC_CACHE_TTL seconds.

        Args:
            device_id: Tuya device ID.

        Returns:
            WebRTC config dict with motoId, auth, skill keys.
        """
        if (
            self._webrtc_cache is not None
            and (time.time() - self._webrtc_cache_time) < MQTT_WEBRTC_CACHE_TTL
        ):
            return self._webrtc_cache

        resp = await self._post("/api/jarvis/config", {"devId": device_id})
        self._webrtc_cache = resp["result"]
        self._webrtc_cache_time = time.time()
        return self._webrtc_cache

    async def async_get_mqtt_config(self, device_id: str) -> dict[str, Any]:
        """Get MQTT credentials for WebRTC signaling.

        Retrieves msid and password from the Tuya API.
        Results are cached for MQTT_WEBRTC_CACHE_TTL seconds.

        Args:
            device_id: Tuya device ID.

        Returns:
            MQTT config dict with msid and password keys.
        """
        if (
            self._mqtt_cache is not None
            and (time.time() - self._mqtt_cache_time) < MQTT_WEBRTC_CACHE_TTL
        ):
            return self._mqtt_cache

        resp = await self._post("/api/jarvis/mqtt", {"devId": device_id})
        self._mqtt_cache = resp["result"]
        self._mqtt_cache_time = time.time()
        return self._mqtt_cache

    @property
    def cached_webrtc_config(self) -> dict[str, Any] | None:
        """Return the last jarvis/config result without fetching it."""
        return self._webrtc_cache

    def invalidate_cache(self) -> None:
        """Clear cached WebRTC and MQTT config.

        Used when re-fetching config for new streams.
        """
        self._webrtc_cache = None
        self._mqtt_cache = None
