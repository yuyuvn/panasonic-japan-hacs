"""API client for Panasonic Japan Kitchen Appliances."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from datetime import datetime
from typing import Any, Callable

import aiohttp

from .const import (
    API_KEY,
    AUTH0_CLIENT_ID,
    KAPF_API_BASE_URL,
    KAPF_REQUEST_TIMEOUT,
    KAPF_USER_AGENT,
    USER_AGENT,
    YEN_PER_KWH,
)
from .utils import (
    auth0_token_url,
    auth0_userinfo_url,
    device_url,
    product_url,
    push_new_term_url,
    user_info_url,
)

_LOGGER = logging.getLogger(__name__)

DEFAULT_TOKEN_MARGIN_SECONDS = 300
DEFAULT_REQUEST_TIMEOUT = 60

AUTH0_PERMANENT_ERROR_CODES = frozenset(
    {
        "invalid_grant",
        "invalid_token",
        "unauthorized_client",
        "access_denied",
        "invalid_request",
    }
)


class PanasonicAPIError(Exception):
    """Base exception for Panasonic API errors."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.error_message = error_message


class PanasonicAuthError(PanasonicAPIError):
    """Authentication or authorization failure."""


class PanasonicConnectionError(PanasonicAPIError):
    """Network-level failure (timeout, connection refused, etc.)."""


class PanasonicTimeoutError(PanasonicConnectionError):
    """Device or API communication timeout (e.g. R2E11-5-01507)."""


class PanasonicRequestError(PanasonicAPIError):
    """HTTP request failed with a non-auth error status."""


class PanasonicServerError(PanasonicRequestError):
    """Transient 5xx server error."""


class PanasonicMaintenanceError(PanasonicServerError):
    """Server or LP maintenance error (HTTP 503 / R2E05-0-M0001)."""


class PanasonicVersionUnsupportedError(PanasonicRequestError):
    """Client app version / User-Agent unsupported (HTTP 400 / E400Z999)."""


def _parse_error_payload(text: str) -> tuple[str | None, str | None]:
    """Extract (error_code, error_message) from Panasonic or Auth0 JSON error bodies."""
    if not text or not text.strip():
        return None, None
    try:
        data = json.loads(text)
    except Exception:
        return None, None
    if not isinstance(data, dict):
        return None, None

    err_obj = data.get("error")
    if isinstance(err_obj, dict):
        code = err_obj.get("code")
        msg = err_obj.get("message") or err_obj.get("description")
        return (
            str(code) if code is not None else None,
            str(msg) if msg is not None else None,
        )
    if isinstance(err_obj, str):
        msg = data.get("error_description") or data.get("message") or data.get("description")
        return err_obj, (str(msg) if msg is not None else None)

    code = data.get("code")
    msg = data.get("message") or data.get("description")
    return (
        str(code) if code is not None else None,
        str(msg) if msg is not None else None,
    )


def _build_http_error(
    status: int,
    method: str,
    url: str,
    text: str,
    *,
    is_auth_request: bool = False,
) -> PanasonicAPIError:
    """Parse HTTP error response body and map it to a structured PanasonicAPIError."""
    error_code, error_message = _parse_error_payload(text)
    if error_code and error_message:
        detail = f" [{error_code}] {error_message}"
    elif error_code:
        detail = f" [{error_code}]"
    elif error_message:
        detail = f" ({error_message})"
    else:
        detail = ""

    kwargs: dict[str, Any] = {
        "status_code": status,
        "error_code": error_code,
        "error_message": error_message,
    }

    if is_auth_request:
        if status == 503:
            return PanasonicMaintenanceError(
                f"Auth0 service under maintenance (HTTP {status}){detail}", **kwargs
            )
        if status >= 500:
            return PanasonicServerError(
                f"Auth0 temporary server error (HTTP {status}){detail}", **kwargs
            )
        if status in (400, 401, 403) or error_code in AUTH0_PERMANENT_ERROR_CODES:
            return PanasonicAuthError(
                f"Token refresh rejected by Auth0 (HTTP {status}){detail}", **kwargs
            )
        return PanasonicRequestError(
            f"HTTP {status} for {method} {url}{detail}", **kwargs
        )

    if status in (401, 403) or error_code == "E400Z000":
        return PanasonicAuthError(f"Authentication failed: {status}{detail}", **kwargs)

    if error_code == "R2E11-5-01507":
        return PanasonicTimeoutError(
            f"Device or API communication timed out (HTTP {status}){detail}", **kwargs
        )

    if status == 400 and error_code == "E400Z999":
        return PanasonicVersionUnsupportedError(
            f"Client version / User-Agent unsupported (HTTP {status}){detail}", **kwargs
        )

    if status == 503:
        return PanasonicMaintenanceError(
            f"Service under maintenance (HTTP {status}){detail}", **kwargs
        )

    if status >= 500:
        return PanasonicServerError(
            f"HTTP {status} for {method} {url}{detail}", **kwargs
        )

    return PanasonicRequestError(
        f"HTTP {status} for {method} {url}{detail}", **kwargs
    )


class PanasonicAPI:
    """API client for Panasonic Japan Kitchen Appliances."""

    def __init__(
        self,
        session: aiohttp.ClientSession | None = None,
        access_token: str | None = None,
        refresh_token: str | None = None,
        token_updated_callback: Callable[[str, str | None], None] | None = None,
    ) -> None:
        self._session = session
        self._internal_session: aiohttp.ClientSession | None = None
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._token_updated_callback = token_updated_callback
        self._lock = asyncio.Lock()

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create an aiohttp ClientSession."""
        if self._session and not self._session.closed:
            return self._session
        if self._internal_session is None or self._internal_session.closed:
            self._internal_session = aiohttp.ClientSession()
        return self._internal_session

    async def close(self) -> None:
        """Close the internal session if created."""
        if self._internal_session and not self._internal_session.closed:
            await self._internal_session.close()

    def reset_session(self) -> None:
        """No-op for aiohttp shared session compatibility."""
        pass

    def prepare_request_cycle(self) -> None:
        """No-op for aiohttp shared session compatibility."""
        pass

    async def ensure_token_valid(self, margin_seconds: int = DEFAULT_TOKEN_MARGIN_SECONDS) -> None:
        """Proactively refresh the access token if it is expiring soon."""
        if self.is_token_expiring(margin_seconds=margin_seconds):
            _LOGGER.debug("Access token is expiring soon — refreshing proactively")
            await self.refresh_access_token()

    async def retry_after_auth_failure(self) -> bool:
        """Attempt token refresh after an auth failure."""
        try:
            await self.refresh_access_token()
            return True
        except PanasonicAuthError as err:
            _LOGGER.error("Token refresh after auth failure failed: %s", err)
            return False

    def handle_connection_error(self) -> None:
        """Log connection error (aiohttp manages reconnection automatically)."""
        _LOGGER.warning("Network error encountered — aiohttp will handle reconnection on next request")

    def _get_reizo_date(self) -> str:
        """Get current date in Japan timezone for X-Reizo-Date header."""
        try:
            from zoneinfo import ZoneInfo

            tz = ZoneInfo("Asia/Tokyo")
        except ImportError:
            import pytz

            tz = pytz.timezone("Asia/Tokyo")

        return datetime.now(tz).strftime("%Y-%m-%dT%H:%M:%S")

    def _get_headers(self, include_reizo_date: bool = True) -> dict[str, str]:
        """Get default headers for API requests."""
        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "Accept": "application/json",
            "X-API-Key": API_KEY,
            "User-Agent": USER_AGENT,
        }

        if include_reizo_date:
            headers["X-Reizo-Date"] = self._get_reizo_date()

        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"

        return headers

    def _get_kapf_headers(self, *, user_agent: str = KAPF_USER_AGENT) -> dict[str, str]:
        """Get headers for KAPF common platform requests (without X-Reizo-Date)."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-API-Key": API_KEY,
            "User-Agent": user_agent,
        }
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    async def _make_kapf_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_payload: dict[str, Any] | None = None,
        timeout: int = KAPF_REQUEST_TIMEOUT,
        user_agent: str = KAPF_USER_AGENT,
    ) -> Any:
        """Execute a KAPF API request using common KAPF headers."""
        url = f"{KAPF_API_BASE_URL}/{path.lstrip('/')}"
        return await self._make_request(
            method,
            url,
            headers=self._get_kapf_headers(user_agent=user_agent),
            params=params,
            json=json_payload,
            timeout=timeout,
        )

    async def _make_request(
        self,
        method: str,
        url: str,
        is_auth_request: bool = False,
        retry_on_401: bool = True,
        **kwargs: Any,
    ) -> Any:
        """Make an API request with standardized error handling and automatic retry on 401."""
        session = await self._get_session()
        timeout_sec = kwargs.pop("timeout", DEFAULT_REQUEST_TIMEOUT)
        timeout = aiohttp.ClientTimeout(total=timeout_sec)

        try:
            async with session.request(method, url, timeout=timeout, **kwargs) as response:
                if response.status in (401, 403):
                    if not is_auth_request and retry_on_401 and self._refresh_token:
                        _LOGGER.debug(
                            "HTTP %s on %s - attempting token refresh and retry",
                            response.status,
                            url,
                        )
                        old_token = self._access_token
                        async with self._lock:
                            if self._access_token == old_token:
                                await self._refresh_access_token_locked(force=True)

                        req_headers = dict(kwargs.get("headers", {}))
                        # Update Authorization header (case-insensitive key handling)
                        auth_key = next((k for k in req_headers if k.lower() == "authorization"), "Authorization")
                        req_headers[auth_key] = f"Bearer {self._access_token}"
                        if "X-Reizo-Date" in req_headers:
                            req_headers["X-Reizo-Date"] = self._get_reizo_date()
                        kwargs["headers"] = req_headers

                        return await self._make_request(
                            method,
                            url,
                            is_auth_request=False,
                            retry_on_401=False,
                            timeout=timeout_sec,
                            **kwargs,
                        )

                    err_text = await response.text()
                    raise _build_http_error(
                        response.status,
                        method,
                        url,
                        err_text,
                        is_auth_request=is_auth_request,
                    )

                if response.status >= 400:
                    err_text = await response.text()
                    raise _build_http_error(
                        response.status,
                        method,
                        url,
                        err_text,
                        is_auth_request=is_auth_request,
                    )

                if response.status == 204:
                    return None

                text = await response.text()
                if not text or not text.strip():
                    return {}

                try:
                    return json.loads(text)
                except Exception:
                    return text

        except (asyncio.TimeoutError, aiohttp.ClientConnectorError, aiohttp.ServerTimeoutError) as err:
            raise PanasonicConnectionError(f"Request timed out / connection error: {err}") from err
        except aiohttp.ClientError as err:
            raise PanasonicConnectionError(f"Network error: {err}") from err

    async def get_auth0_user_info(self) -> dict[str, Any]:
        """Get Auth0 user info including app_metadata and member_user_id."""
        url = auth0_userinfo_url()
        return await self._make_request("GET", url, headers=self._get_headers(), timeout=DEFAULT_REQUEST_TIMEOUT)

    async def get_user_info(self) -> dict[str, Any]:
        """Get user information and list of appliances."""
        return await self._make_kapf_request(
            "GET",
            "user/info",
            timeout=DEFAULT_REQUEST_TIMEOUT,
            user_agent=USER_AGENT,
        )

    async def get_registered_devices(
        self, is_iot_device: bool | None = None
    ) -> dict[str, Any]:
        """GET device/registered — get registered appliances from KAPF."""
        params = (
            {"isIotDevice": "true" if is_iot_device else "false"}
            if is_iot_device is not None
            else None
        )
        res = await self._make_kapf_request("GET", "device/registered", params=params)
        return res if isinstance(res, dict) else {}

    async def get_device_status(self, appliance_id: str) -> dict[str, Any]:
        """Get device status."""
        url = device_url(appliance_id, "status")
        return await self._make_request(
            "GET", url, headers=self._get_headers(), params={"usages": "1"}, timeout=DEFAULT_REQUEST_TIMEOUT
        )

    async def get_device_settings(self, appliance_id: str) -> dict[str, Any]:
        """Get device control settings (usages=2 = VIEWED_SETTING_SCREEN)."""
        url = device_url(appliance_id, "status")
        return await self._make_request(
            "GET", url, headers=self._get_headers(), params={"usages": "2"}, timeout=DEFAULT_REQUEST_TIMEOUT
        )

    async def control_device(self, appliance_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """PUT /devices/{id}/status — send a control command to the fridge."""
        await self.ensure_token_valid()
        url = device_url(appliance_id, "status")
        return await self._make_request(
            "PUT", url, headers=self._get_headers(), json=payload, timeout=DEFAULT_REQUEST_TIMEOUT
        )

    async def get_electricity_reduction(self, appliance_id: str) -> dict[str, Any]:
        """Get electricity cost reduction data."""
        url = device_url(appliance_id, "reduction")
        return await self._make_request(
            "GET", url, headers=self._get_headers(), timeout=DEFAULT_REQUEST_TIMEOUT
        )

    def calculate_electricity_usage(self, cost_reduction: int) -> float:
        """Calculate electricity usage in kWh/month."""
        return (750 - cost_reduction) / YEN_PER_KWH

    async def get_device_functions(self, appliance_id: str) -> dict[str, Any]:
        """Get device functions list."""
        url = product_url(appliance_id, "functions")
        return await self._make_request(
            "GET", url, headers=self._get_headers(), timeout=DEFAULT_REQUEST_TIMEOUT
        )

    async def get_door_open_info(self, appliance_id: str) -> dict[str, Any]:
        """Get door open count and monitoring information."""
        url = device_url(appliance_id, "dooropeninfo")
        return await self._make_request(
            "GET", url, headers=self._get_headers(), timeout=DEFAULT_REQUEST_TIMEOUT
        )

    async def get_notification_settings(self, appliance_id: str, term_id: str) -> dict[str, Any]:
        """GET /devices/{id}/settings — get current notification settings."""
        if not term_id:
            return {}

        url = device_url(appliance_id, "settings")
        res = await self._make_request(
            "GET", url, headers=self._get_headers(), params={"term_id": term_id}, timeout=DEFAULT_REQUEST_TIMEOUT
        )
        return res if isinstance(res, dict) else {}

    async def update_notification_settings(self, appliance_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """PUT /devices/{id}/settings — update notification settings."""
        url = device_url(appliance_id, "settings")
        res = await self._make_request(
            "PUT", url, headers=self._get_headers(), json=payload, timeout=DEFAULT_REQUEST_TIMEOUT
        )
        return res if isinstance(res, dict) else None

    async def _request_optional_dict(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an optional endpoint request, returning {} on 400/404 or empty response."""
        try:
            res = await self._make_request(
                method,
                url,
                headers=self._get_headers(),
                params=params,
                json=json_payload,
                timeout=DEFAULT_REQUEST_TIMEOUT,
            )
            return res if isinstance(res, dict) else {}
        except PanasonicRequestError as err:
            if (
                not isinstance(err, (PanasonicServerError, PanasonicVersionUnsupportedError))
                and err.status_code in (400, 404)
            ):
                _LOGGER.debug(
                    "Optional endpoint %s returned HTTP %s: %s",
                    url,
                    err.status_code,
                    err,
                )
                return {}
            raise

    async def get_device_error(self, appliance_id: str) -> dict[str, Any]:
        """GET /devices/{id}/error — get fridge error information."""
        url = device_url(appliance_id, "error")
        return await self._request_optional_dict("GET", url)

    async def get_device_mac_address(self, appliance_id: str) -> dict[str, Any]:
        """GET /devices/{id}/macaddress — get fridge MAC address."""
        url = device_url(appliance_id, "macaddress")
        return await self._request_optional_dict("GET", url)

    async def get_ai_econavi_settings(
        self, appliance_id: str, term_id: str = ""
    ) -> dict[str, Any]:
        """GET /devices/{id}/aieconavi/settings — get AI EcoNavi settings."""
        url = device_url(appliance_id, "aieconavi", "settings")
        params = {"term_id": term_id} if term_id else None
        return await self._request_optional_dict("GET", url, params=params)

    async def update_ai_econavi_settings(
        self, appliance_id: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """PUT /devices/{id}/aieconavi/settings — update AI EcoNavi settings."""
        await self.ensure_token_valid()
        url = device_url(appliance_id, "aieconavi", "settings")
        res = await self._make_request(
            "PUT",
            url,
            headers=self._get_headers(),
            json=payload,
            timeout=DEFAULT_REQUEST_TIMEOUT,
        )
        return res if isinstance(res, dict) else None

    async def control_ai_econavi(
        self, appliance_id: str, aieconavi_id: str, aieconavi_control: str
    ) -> dict[str, Any] | None:
        """PUT /devices/{id}/aieconavi/control — start or stop AI EcoNavi mode."""
        await self.ensure_token_valid()
        url = device_url(appliance_id, "aieconavi", "control")
        payload = {
            "aieconavi_id": aieconavi_id,
            "aieconavi_control": aieconavi_control,
        }
        res = await self._make_request(
            "PUT",
            url,
            headers=self._get_headers(),
            json=payload,
            timeout=DEFAULT_REQUEST_TIMEOUT,
        )
        return res if isinstance(res, dict) else None

    async def get_ai_econavi_condition(
        self, appliance_id: str, aieconavi_id: str, term_id: str = ""
    ) -> dict[str, Any]:
        """GET /devices/{id}/aieconavi/condition — get AI EcoNavi operating condition."""
        url = device_url(appliance_id, "aieconavi", "condition")
        params: dict[str, str] = {"aieconavi_id": aieconavi_id}
        if term_id:
            params["term_id"] = term_id
        return await self._request_optional_dict("GET", url, params=params)

    async def get_ai_cooling_settings(self, appliance_id: str) -> dict[str, Any]:
        """GET /devices/{id}/aicooling/settings — get AI Cooling settings."""
        url = device_url(appliance_id, "aicooling", "settings")
        return await self._request_optional_dict("GET", url)

    async def update_ai_cooling_settings(
        self, appliance_id: str, aicooling_status: bool
    ) -> dict[str, Any] | None:
        """PUT /devices/{id}/aicooling/settings — update AI Cooling settings."""
        await self.ensure_token_valid()
        url = device_url(appliance_id, "aicooling", "settings")
        res = await self._make_request(
            "PUT",
            url,
            headers=self._get_headers(),
            json={"aicooling_status": bool(aicooling_status)},
            timeout=DEFAULT_REQUEST_TIMEOUT,
        )
        return res if isinstance(res, dict) else None

    async def register_push_term(
        self, term_id: str, fcm_token: str, firebase_install_id: str
    ) -> dict[str, Any] | None:
        """Register FCM push token with Panasonic API."""
        from .const import PUSH_TYPE

        url = push_new_term_url()
        headers = self._get_headers(include_reizo_date=False)
        headers["X-API-Key"] = API_KEY
        headers["User-Agent"] = USER_AGENT

        data = {
            "smpLocale": "ja",
            "termId": term_id,
            "token": fcm_token,
            "type": PUSH_TYPE,
            "firebaseInstallId": firebase_install_id,
        }

        try:
            return await self._make_request(
                "POST", url, json=data, headers=headers, timeout=DEFAULT_REQUEST_TIMEOUT
            )
        except PanasonicAPIError as err:
            _LOGGER.exception("Error registering push term: %s", err)
            return None

    async def link_push_to_device(self, appliance_id: str, term_id: str) -> dict[str, Any] | None:
        """GET /devices/{id}/settings?term_id=... — links the push term to the fridge."""
        url = device_url(appliance_id, "settings")
        try:
            return await self._make_request(
                "GET",
                url,
                headers=self._get_headers(),
                params={"term_id": term_id},
                timeout=DEFAULT_REQUEST_TIMEOUT,
            )
        except PanasonicAPIError as err:
            _LOGGER.exception("Error linking push term to device: %s", err)
            return None

    async def _refresh_access_token_locked(self, force: bool = False) -> dict[str, Any]:
        """Internal helper to execute token refresh while holding self._lock."""
        if not force and not self.is_token_expiring(margin_seconds=DEFAULT_TOKEN_MARGIN_SECONDS):
            return {
                "access_token": self._access_token,
                "refresh_token": self._refresh_token,
            }

        if not self._refresh_token:
            raise PanasonicAuthError("No refresh token available")

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
        }

        data = {
            "grant_type": "refresh_token",
            "client_id": AUTH0_CLIENT_ID,
            "refresh_token": self._refresh_token,
        }

        try:
            token_data = await self._make_request(
                "POST",
                auth0_token_url(),
                data=data,
                headers=headers,
                timeout=DEFAULT_REQUEST_TIMEOUT,
                is_auth_request=True,
                retry_on_401=False,
            )
        except PanasonicConnectionError as err:
            raise PanasonicConnectionError(
                f"Network error during token refresh: {err}",
                status_code=err.status_code,
                error_code=err.error_code,
                error_message=err.error_message,
            ) from err

        if not isinstance(token_data, dict):
            raise PanasonicAuthError("Token refresh returned invalid response format")

        self._access_token = token_data.get("access_token")
        if "refresh_token" in token_data:
            self._refresh_token = token_data.get("refresh_token")

        if not self._access_token:
            raise PanasonicAuthError("Token refresh returned empty access token")

        if self._token_updated_callback:
            self._token_updated_callback(self._access_token, self._refresh_token)

        return token_data

    async def refresh_access_token(self, force: bool = False) -> dict[str, Any]:
        """Refresh the access token using refresh token with robust error handling."""
        async with self._lock:
            return await self._refresh_access_token_locked(force=force)

    def is_token_expiring(self, margin_seconds: int = DEFAULT_TOKEN_MARGIN_SECONDS) -> bool:
        """Return True if the access token expires within margin_seconds."""
        if not self._access_token:
            return True
        try:
            payload_b64 = self._access_token.split(".")[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64))
            exp = payload.get("exp", 0)
            return time.time() + margin_seconds >= exp
        except Exception:
            return True

    @property
    def access_token(self) -> str | None:
        """Get current access token."""
        return self._access_token

    @property
    def refresh_token(self) -> str | None:
        """Get current refresh token."""
        return self._refresh_token