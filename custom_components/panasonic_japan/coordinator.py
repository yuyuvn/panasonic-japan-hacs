"""Data update coordinator for Panasonic Japan."""
from __future__ import annotations

import logging
from datetime import timedelta

from typing import TYPE_CHECKING, Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    PanasonicAPI,
    PanasonicAPIError,
    PanasonicAuthError,
    PanasonicConnectionError,
    PanasonicMaintenanceError,
    PanasonicServerError,
    PanasonicVersionUnsupportedError,
)
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN
from .cooling_assist import (
    clamp_cooling_assist_values,
    get_cooling_assist_bounds,
    get_default_cooling_assist_time,
)
from .handlers import APIHandlerFactory

if TYPE_CHECKING:
    from .data import PanasonicConfigEntry

_LOGGER = logging.getLogger(__name__)


class PanasonicDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the Panasonic API."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PanasonicConfigEntry,
        appliance_info: dict,
        api: PanasonicAPI,
    ) -> None:
        """Initialize."""
        self.api = api
        self.appliance_id = appliance_info["appliance_id"]
        self.product_code = appliance_info.get("product_code", "Unknown")
        self.eoj = appliance_info.get("eoj")
        self.config_entry = config_entry
        self.hass = hass

        self.handler = APIHandlerFactory.create(self.eoj, self.api)

        # Cooling assist state managed per appliance
        self.cooling_assist_mode: str = "off"
        self.cooling_assist_time: int = 0
        self.cooling_assist_second: int = 0
        self._cooling_assist_listeners: list[Callable[[], None]] = []
        self._consecutive_failures: int = 0
        self._cached_mac_address: str | None = None

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{self.appliance_id}",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )

    def is_function_supported(self, function_id: str | None, default: bool = True) -> bool:
        """Check if a specific function_id is supported and enabled on this appliance."""
        if not function_id:
            return True
        data = self.data or {}
        functions = data.get("functions")
        if functions is None:
            return default
        return functions.get(function_id, False)

    def get_spec(self, spec_id: str, default: Any = None) -> Any:
        """Get spec value for a given spec_id."""
        data = self.data or {}
        specs = data.get("specs")
        if specs is None:
            return default
        return specs.get(spec_id, default)

    def register_cooling_assist_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a listener for cooling assist state changes."""
        self._cooling_assist_listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._cooling_assist_listeners:
                self._cooling_assist_listeners.remove(listener)

        return unsubscribe

    def _notify_cooling_assist_listeners(self) -> None:
        """Notify registered listeners of cooling assist changes."""
        for listener in list(self._cooling_assist_listeners):
            try:
                listener()
            except Exception as err:
                _LOGGER.warning("Error notifying cooling assist listener: %s", err)

    def set_cooling_assist_mode(self, mode: str) -> None:
        """Update cooling assist mode and set default duration."""
        self.cooling_assist_mode = mode
        def_time, def_sec = get_default_cooling_assist_time(mode)
        self.cooling_assist_time = def_time
        self.cooling_assist_second = def_sec
        self._notify_cooling_assist_listeners()

    def set_cooling_assist_time(self, time_min: int | float) -> None:
        """Update cooling assist minutes with clamping."""
        bounds = get_cooling_assist_bounds(self.cooling_assist_mode)
        self.cooling_assist_time = max(bounds["min_time"], min(bounds["max_time"], int(time_min)))
        self._notify_cooling_assist_listeners()

    def set_cooling_assist_second(self, time_sec: int | float) -> None:
        """Update cooling assist seconds with step snapping and clamping."""
        bounds = get_cooling_assist_bounds(self.cooling_assist_mode)
        if bounds["max_sec"] > 0:
            clamped = (round(int(time_sec) / 10)) * 10
            self.cooling_assist_second = max(bounds["min_sec"], min(bounds["max_sec"], clamped))
        else:
            self.cooling_assist_second = 0
        self._notify_cooling_assist_listeners()

    async def _async_execute_control(
        self, action_coro: Any, *, action_desc: str = "controlling device"
    ) -> dict[str, Any] | None:
        """Execute a device control call with standardized auth/maintenance/error handling."""
        try:
            result = await action_coro
        except PanasonicAuthError as err:
            _LOGGER.warning(
                "Authentication failed while %s; re-authentication is required: %s",
                action_desc,
                err,
            )
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                f"Authentication failed while {action_desc} (re-auth required): {err}"
            ) from err
        except PanasonicMaintenanceError as err:
            raise HomeAssistantError(
                f"Panasonic service is under maintenance while {action_desc}: {err}"
            ) from err
        except PanasonicVersionUnsupportedError as err:
            raise HomeAssistantError(
                f"Client version unsupported while {action_desc}: {err}"
            ) from err
        except PanasonicConnectionError as err:
            raise HomeAssistantError(
                f"Network error while {action_desc}: {err}"
            ) from err
        except PanasonicServerError as err:
            raise HomeAssistantError(
                f"Temporary server error while {action_desc}: {err}"
            ) from err
        except Exception as err:
            raise HomeAssistantError(
                f"Failed while {action_desc}: {err}"
            ) from err

        await self.async_request_refresh()
        return result

    async def async_control_device(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Control device with automatic token refresh, safe error handling, and refresh."""
        return await self._async_execute_control(
            self.api.control_device(self.appliance_id, payload),
            action_desc="controlling device",
        )

    async def async_set_ai_cooling(self, enabled: bool) -> dict[str, Any] | None:
        """Enable or disable AI Cooling."""
        return await self._async_execute_control(
            self.api.update_ai_cooling_settings(self.appliance_id, enabled),
            action_desc="updating AI Cooling settings",
        )

    async def async_set_ai_econavi_setting(
        self, param_name: str, enabled: bool
    ) -> dict[str, Any] | None:
        """Update an AI EcoNavi setting item and persist via PUT aieconavi/settings."""
        current = dict((self.data or {}).get("ai_econavi", {}))
        param_list = [
            dict(item)
            for item in current.get("param_list", [])
            if isinstance(item, dict)
        ]
        updated = False
        for item in param_list:
            if item.get("param_name") == param_name:
                item["param_value"] = bool(enabled)
                updated = True
                break
        if not updated:
            param_list.append({"param_name": param_name, "param_value": bool(enabled)})

        payload = {
            "term_id": self.config_entry.data.get("push_term_id", ""),
            "param_list": param_list,
        }
        return await self._async_execute_control(
            self.api.update_ai_econavi_settings(self.appliance_id, payload),
            action_desc="updating AI EcoNavi settings",
        )

    async def async_control_ai_econavi(
        self, aieconavi_id: str, action: str
    ) -> dict[str, Any] | None:
        """Start or stop an AI EcoNavi mode (houseSitting, preCooling, winterSetting)."""
        return await self._async_execute_control(
            self.api.control_ai_econavi(self.appliance_id, aieconavi_id, action),
            action_desc=f"controlling AI EcoNavi ({aieconavi_id})",
        )

    async def async_control_cooling_assist(
        self, mode: str, time_min: int | float = 0, time_sec: int | float = 0
    ) -> None:
        """Send cooling assist command to the device and refresh status with auto-recovery."""
        clamped_time, clamped_sec = clamp_cooling_assist_values(mode, time_min, time_sec)
        payload: dict[str, Any] = {"cooloven_mode": mode}
        if mode != "off":
            payload["cooloven_time"] = clamped_time
            payload["cooloven_second"] = clamped_sec

        await self.async_control_device(payload)

    async def async_execute_cooling_assist(self) -> None:
        """Execute cooling assist using currently configured settings."""
        if (
            self.cooling_assist_mode == "quench"
            and self.cooling_assist_time == 0
            and self.cooling_assist_second == 0
        ):
            raise HomeAssistantError("Time and seconds cannot both be 0 in quench mode.")

        await self.async_control_cooling_assist(
            self.cooling_assist_mode,
            self.cooling_assist_time,
            self.cooling_assist_second,
        )

    async def _async_persist_tokens(self) -> bool:
        """Persist refreshed tokens from the shared API client to the config entry."""
        if not self.api.access_token:
            _LOGGER.error("Token refresh returned empty response")
            return False

        new_data = dict(self.config_entry.data)
        new_data["access_token"] = self.api.access_token
        if self.api.refresh_token:
            new_data["refresh_token"] = self.api.refresh_token
        self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
        _LOGGER.info("Access token refreshed and persisted successfully")
        return True

    def _get_backoff_seconds(
        self, base_seconds: int = 60, max_seconds: int = 3600
    ) -> float:
        """Compute bounded exponential backoff based on consecutive failures."""
        exponent = max(0, self._consecutive_failures - 1)
        return float(min(max_seconds, base_seconds * (2**exponent)))

    def _raise_transient_update_failed(
        self, err: Exception, *, context: str = "fetch"
    ) -> None:
        """Record failure and raise UpdateFailed with appropriate retry_after backoff."""
        self._consecutive_failures += 1

        if isinstance(err, PanasonicMaintenanceError):
            retry_after = max(600.0, self._get_backoff_seconds(300, 3600))
            _LOGGER.warning(
                "Panasonic service maintenance during %s (retry in %ss): %s",
                context,
                int(retry_after),
                err,
            )
            raise UpdateFailed(
                f"Service under maintenance (will retry): {err}",
                retry_after=retry_after,
            ) from err

        if isinstance(err, PanasonicVersionUnsupportedError):
            retry_after = 3600.0
            _LOGGER.error(
                "Panasonic API rejected client version/User-Agent during %s (update integration): %s",
                context,
                err,
            )
            raise UpdateFailed(
                f"Client version unsupported by API (update required): {err}",
                retry_after=retry_after,
            ) from err

        if isinstance(err, PanasonicConnectionError):
            self.api.handle_connection_error()
            retry_after = self._get_backoff_seconds(60, 900)
            raise UpdateFailed(
                f"Network/timeout error during {context} (will retry): {err}",
                retry_after=retry_after,
            ) from err

        if isinstance(err, PanasonicServerError):
            retry_after = self._get_backoff_seconds(60, 1800)
            _LOGGER.warning(
                "Transient server error during %s (retry in %ss): %s",
                context,
                int(retry_after),
                err,
            )
            raise UpdateFailed(
                f"Temporary server error during {context} (will retry): {err}",
                retry_after=retry_after,
            ) from err

        if isinstance(err, PanasonicAPIError):
            raise UpdateFailed(f"Error communicating with API: {err}") from err

        raise UpdateFailed(f"Unexpected error: {err}") from err

    async def _async_refresh_and_persist(self) -> bool:
        """Refresh tokens via the API client and persist them.

        Returns False only on permanent auth rejection or missing refresh token.
        Transient network/server errors are re-raised so callers avoid false reauth.
        """
        if not self.api.refresh_token:
            _LOGGER.error("No refresh token available — re-authentication required")
            return False

        _LOGGER.info("Refreshing Panasonic access token")
        try:
            await self.api.refresh_access_token()
        except PanasonicAuthError as err:
            _LOGGER.error("Token refresh failed: %s — re-authentication required", err)
            return False
        except PanasonicAPIError as err:
            _LOGGER.warning("Transient API error refreshing token (will retry): %s", err)
            raise

        return await self._async_persist_tokens()

    _RESOLVED_ERROR_MESSAGES = frozenset({"エラーは解消されています"})

    @classmethod
    def filter_active_errors(cls, raw_errors: Any) -> list[dict[str, Any]]:
        """Filter out invalid, completely empty, and resolved error records."""
        if not isinstance(raw_errors, list):
            return []

        active_errors: list[dict[str, Any]] = []
        for item in raw_errors:
            if not isinstance(item, dict):
                continue
            code = str(item.get("error_code") or "").strip()
            message = str(item.get("error_message") or "").strip()
            if not code and (
                not message
                or message.rstrip("。").strip() in cls._RESOLVED_ERROR_MESSAGES
            ):
                continue
            active_errors.append(item)
        return active_errors

    @classmethod
    def _normalize_error_info(cls, raw_error_info: Any) -> dict[str, Any]:
        """Filter out resolved/empty error records and recompute counts."""
        if not isinstance(raw_error_info, dict):
            return {
                "has_error": False,
                "error_count": 0,
                "errors": [],
                "error_codes": [],
                "error_messages": [],
            }

        raw_errors = raw_error_info.get("errors")
        if not isinstance(raw_errors, list):
            raw_errors = raw_error_info.get("error_list")

        active_errors = cls.filter_active_errors(raw_errors)
        error_codes = [
            code
            for item in active_errors
            if (code := str(item.get("error_code") or "").strip())
        ]
        error_messages = [
            message
            for item in active_errors
            if (message := str(item.get("error_message") or "").strip())
        ]

        normalized = dict(raw_error_info)
        normalized["errors"] = active_errors
        normalized["error_codes"] = error_codes
        normalized["error_messages"] = error_messages
        normalized["error_count"] = len(active_errors)
        normalized["has_error"] = len(active_errors) > 0
        return normalized
        
    async def _fetch_all(self) -> dict:
        """Fetch all device data from the API via handler."""
        push_term_id = self.config_entry.data.get("push_term_id", "")
        if self._cached_mac_address:
            data = await self.handler.fetch_all_data(
                self.appliance_id,
                push_term_id,
                cached_mac_address=self._cached_mac_address,
            )
        else:
            data = await self.handler.fetch_all_data(self.appliance_id, push_term_id)

        mac_address = data.get("mac_address")
        if isinstance(mac_address, str) and mac_address:
            self._cached_mac_address = mac_address

        if isinstance(data.get("device_error"), dict):
            device_error = dict(data["device_error"])
            if isinstance(device_error.get("error_list"), list):
                device_error["error_list"] = self.filter_active_errors(
                    device_error["error_list"]
                )
            data["device_error"] = device_error

        if "error_info" in data:
            data["error_info"] = self._normalize_error_info(data.get("error_info"))

        data.update({
            "appliance_id": self.appliance_id,
            "product_code": self.product_code,
            "eoj": self.eoj,
        })
        return data

    async def _async_update_data(self) -> dict:
        """Fetch data from Panasonic API with safe token validation and retry."""
        try:
            await self.api.ensure_token_valid()
        except PanasonicAuthError:
            try:
                refreshed = await self._async_refresh_and_persist()
            except Exception as refresh_err:
                self._raise_transient_update_failed(refresh_err, context="token refresh")
            if not refreshed:
                self.config_entry.async_start_reauth(self.hass)
                raise ConfigEntryAuthFailed(
                    "Access token expired and refresh failed — please re-authenticate"
                )
        except Exception as err:
            self._raise_transient_update_failed(err, context="token check")

        try:
            data = await self._fetch_all()
        except PanasonicAuthError as err:
            _LOGGER.warning("Auth error during fetch — attempting token refresh: %s", err)
            try:
                refreshed = await self._async_refresh_and_persist()
            except Exception as refresh_err:
                self._raise_transient_update_failed(refresh_err, context="token refresh")
            if not refreshed:
                self.config_entry.async_start_reauth(self.hass)
                raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
            try:
                data = await self._fetch_all()
            except PanasonicAuthError as retry_err:
                self.config_entry.async_start_reauth(self.hass)
                raise ConfigEntryAuthFailed(f"Authentication failed after refresh: {retry_err}") from retry_err
            except Exception as retry_err:
                self._raise_transient_update_failed(retry_err, context="retry fetch")
        except Exception as err:
            self._raise_transient_update_failed(err, context="fetch")

        self._consecutive_failures = 0
        return data
