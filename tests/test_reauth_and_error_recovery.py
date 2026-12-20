"""Tests for coordinator error recovery/backoff and ConfigFlow reauth flow."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.panasonic_japan.api import (
    PanasonicAPI,
    PanasonicAuthError,
    PanasonicMaintenanceError,
    PanasonicServerError,
    PanasonicTimeoutError,
    PanasonicVersionUnsupportedError,
)
from custom_components.panasonic_japan.config_flow import ConfigFlow
from custom_components.panasonic_japan.coordinator import PanasonicDataUpdateCoordinator


def _make_coordinator(refresh_token: str = "valid_refresh") -> PanasonicDataUpdateCoordinator:
    hass = MagicMock()
    hass.config_entries = MagicMock()
    config_entry = MagicMock()
    config_entry.data = {
        "access_token": "acc",
        "refresh_token": refresh_token,
        "push_term_id": "term_1",
    }
    config_entry.async_start_reauth = MagicMock()

    api = MagicMock(spec=PanasonicAPI)
    api.access_token = "acc"
    api.refresh_token = refresh_token
    api.ensure_token_valid = AsyncMock()
    api.refresh_access_token = AsyncMock()
    api.control_device = AsyncMock(return_value={})
    api.handle_connection_error = MagicMock()

    coord = PanasonicDataUpdateCoordinator(
        hass=hass,
        config_entry=config_entry,
        appliance_info={
            "appliance_id": "fridge_1",
            "product_code": "NR-F607HPX-N",
            "eoj": "03B7",
        },
        api=api,
    )
    coord.handler = MagicMock()
    coord.handler.fetch_all_data = AsyncMock(return_value={"device_status": {}})
    return coord


async def test_coordinator_maintenance_does_not_trigger_reauth_and_sets_backoff():
    """503 maintenance errors raise UpdateFailed with backoff and never start reauth."""
    coord = _make_coordinator()
    coord.handler.fetch_all_data.side_effect = PanasonicMaintenanceError(
        "Service under maintenance", status_code=503, error_code="R2E05-0-M0001"
    )

    with pytest.raises(UpdateFailed) as excinfo:
        await coord._async_update_data()

    assert excinfo.value.retry_after >= 600.0
    coord.config_entry.async_start_reauth.assert_not_called()


async def test_coordinator_version_unsupported_sets_long_backoff_no_reauth():
    """400 E400Z999 errors raise UpdateFailed with 3600s backoff and never start reauth."""
    coord = _make_coordinator()
    coord.handler.fetch_all_data.side_effect = PanasonicVersionUnsupportedError(
        "Client unsupported", status_code=400, error_code="E400Z999"
    )

    with pytest.raises(UpdateFailed) as excinfo:
        await coord._async_update_data()

    assert excinfo.value.retry_after == 3600.0
    coord.config_entry.async_start_reauth.assert_not_called()


async def test_coordinator_auth0_5xx_during_refresh_does_not_trigger_reauth():
    """Transient Auth0 5xx during token refresh raises UpdateFailed with backoff, no reauth."""
    coord = _make_coordinator()
    coord.api.ensure_token_valid.side_effect = PanasonicAuthError("Token expired")
    coord.api.refresh_access_token.side_effect = PanasonicServerError(
        "Auth0 temporary server error", status_code=502
    )

    with pytest.raises(UpdateFailed) as excinfo:
        await coord._async_update_data()

    assert excinfo.value.retry_after == 60.0
    coord.config_entry.async_start_reauth.assert_not_called()


async def test_coordinator_timeout_backoff_progression_and_reset():
    """Consecutive timeout errors increase retry_after and reset after a successful update."""
    coord = _make_coordinator()
    coord.handler.fetch_all_data.side_effect = PanasonicTimeoutError(
        "Device timeout", status_code=502, error_code="R2E11-5-01507"
    )

    with pytest.raises(UpdateFailed) as exc1:
        await coord._async_update_data()
    with pytest.raises(UpdateFailed) as exc2:
        await coord._async_update_data()

    assert exc1.value.retry_after == 60.0
    assert exc2.value.retry_after == 120.0
    assert coord._consecutive_failures == 2

    # Next update succeeds -> failure counter resets
    coord.handler.fetch_all_data.side_effect = None
    coord.handler.fetch_all_data.return_value = {"device_status": {"ok": True}}
    result = await coord._async_update_data()
    assert result["device_status"] == {"ok": True}
    assert coord._consecutive_failures == 0


async def test_coordinator_permanent_auth_failure_starts_reauth():
    """Permanent Auth0 invalid_grant triggers reauth and raises ConfigEntryAuthFailed."""
    coord = _make_coordinator()
    coord.api.ensure_token_valid.side_effect = PanasonicAuthError("Token expired")
    coord.api.refresh_access_token.side_effect = PanasonicAuthError(
        "Token refresh rejected", status_code=403, error_code="invalid_grant"
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()

    coord.config_entry.async_start_reauth.assert_called_once_with(coord.hass)


async def test_control_device_maintenance_raises_ha_error_without_reauth():
    """Maintenance during device control raises HomeAssistantError without reauth."""
    coord = _make_coordinator()
    coord.api.control_device.side_effect = PanasonicMaintenanceError(
        "Maintenance", status_code=503, error_code="R2E05-0-M0001"
    )

    with pytest.raises(HomeAssistantError, match="maintenance"):
        await coord.async_control_device({"fast_ice_status": True})

    coord.config_entry.async_start_reauth.assert_not_called()


async def test_config_flow_reauth_shows_form_and_handles_validation_errors():
    """ConfigFlow.async_step_reauth renders reauth_confirm and validates callback URL."""
    flow = ConfigFlow()
    flow.hass = MagicMock()
    flow.context = {}

    existing_entry = MagicMock()
    existing_entry.data = {
        CONF_ACCESS_TOKEN: "old_access",
        "refresh_token": "old_refresh",
        "member_id": "member_1",
        "identifier": "Home",
        "appliances": [{"appliance_id": "app_1"}],
        "push_term_id": "term_keep",
        "fcm_credentials": {"keys": {"secret": "s"}},
    }
    flow._get_reauth_entry = MagicMock(return_value=existing_entry)
    flow.async_show_form = MagicMock(side_effect=lambda **kwargs: {"type": "form", **kwargs})

    # Step 1: initial reauth entry opens reauth_confirm form
    res1 = await flow.async_step_reauth(existing_entry.data)
    assert res1["type"] == "form"
    assert res1["step_id"] == "reauth_confirm"
    assert "login_url" in res1["description_placeholders"]

    # Step 2: empty callback URL
    res_empty = await flow.async_step_reauth_confirm({"callback_url": "   "})
    assert res_empty["errors"] == {"base": "callback_url_required"}

    # Step 3: invalid callback URL without code
    res_invalid = await flow.async_step_reauth_confirm({"callback_url": "https://example.com/no_code"})
    assert res_invalid["errors"] == {"base": "invalid_callback_url"}


async def test_config_flow_reauth_updates_tokens_and_preserves_push_data():
    """ConfigFlow.async_step_reauth_confirm updates tokens while keeping push credentials."""
    flow = ConfigFlow()
    flow.hass = MagicMock()
    flow.context = {}

    existing_entry = MagicMock()
    existing_entry.data = {
        CONF_ACCESS_TOKEN: "old_access",
        "refresh_token": "old_refresh",
        "member_id": "member_1",
        "identifier": "Home",
        "appliances": [{"appliance_id": "app_1"}],
        "push_term_id": "term_keep",
        "fcm_credentials": {"keys": {"secret": "s"}},
    }
    flow._get_reauth_entry = MagicMock(return_value=existing_entry)
    flow.async_show_form = MagicMock(side_effect=lambda **kwargs: {"type": "form", **kwargs})
    flow.async_update_reload_and_abort = MagicMock(
        side_effect=lambda entry, **kwargs: {"type": "abort", "entry": entry, **kwargs}
    )

    await flow.async_step_reauth(existing_entry.data)

    mock_api_instance = MagicMock()
    mock_api_instance.get_user_info = AsyncMock(
        return_value={"myAppliances": [{"appliance_id": "app_1", "product_code": "NR-F607HPX"}]}
    )

    with (
        patch.object(
            flow,
            "_exchange_code_for_tokens",
            new=AsyncMock(return_value={"access_token": "new_acc", "refresh_token": "new_ref"}),
        ),
        patch("custom_components.panasonic_japan.config_flow.async_get_clientsession", return_value=MagicMock()),
        patch("custom_components.panasonic_japan.config_flow.PanasonicAPI", return_value=mock_api_instance),
    ):
        res = await flow.async_step_reauth_confirm(
            {
                "callback_url": (
                    "com.panasonic.jp.kitchenpocket.auth0://auth.digital.panasonic.com"
                    "/android/com.panasonic.jp.kitchenpocket/callback?code=auth_code_123"
                )
            }
        )

    assert res["type"] == "abort"
    updated_data = res["data"]
    assert updated_data[CONF_ACCESS_TOKEN] == "new_acc"
    assert updated_data["refresh_token"] == "new_ref"
    assert updated_data["push_term_id"] == "term_keep"
    assert updated_data["fcm_credentials"] == {"keys": {"secret": "s"}}
    assert updated_data["appliances"] == [{"appliance_id": "app_1", "product_code": "NR-F607HPX"}]
