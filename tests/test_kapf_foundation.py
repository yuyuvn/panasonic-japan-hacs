"""Tests for KAPF common foundation, EOJ mappings, push guards, and multi-appliance fixtures."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.panasonic_japan.api import PanasonicAPI
from custom_components.panasonic_japan.const import (
    API_BASE_URL,
    EOJ_AUTO_COOKER,
    EOJ_AUTO_WEIGHTING_RICE_COOKER,
    EOJ_CAMERA,
    EOJ_DESKTOP_IH,
    EOJ_FRIDGE,
    EOJ_GRAVITY_PLATE,
    EOJ_HEMS_DISHWASHER,
    EOJ_HEMS_IH,
    EOJ_HOME_BAKERY,
    EOJ_IH_COOKING_HEATER,
    EOJ_MICROWAVE,
    EOJ_NAME_MAP,
    EOJ_RICE_COOKER,
    KAPF_API_BASE_URL,
    KAPF_REQUEST_TIMEOUT,
    KAPF_USER_AGENT,
    USER_AGENT,
)
from custom_components.panasonic_japan.handlers import (
    APIHandlerFactory,
    DefaultApplianceHandler,
    RefrigeratorHandler,
)
from custom_components.panasonic_japan.push import PanasonicPushHandler
from tests.test_api import MockClientResponse, create_mock_session


def test_eoj_constants_and_name_map_backward_compatible():
    """Verify EOJ constants and backward-compatible API/UA constants."""
    assert API_BASE_URL == "https://app.ref.apws.panasonic.com/reizo/v3"
    assert KAPF_API_BASE_URL == "https://api.kitchen-appliances-pf.com/api/kapf/v1"
    assert USER_AGENT == "KitchenPocketA/5.4.1"
    assert KAPF_USER_AGENT == "KitchenPocketA/5.7.1"
    assert KAPF_REQUEST_TIMEOUT == 35

    assert EOJ_FRIDGE == "03B7"
    assert EOJ_RICE_COOKER == "03BB"
    assert EOJ_AUTO_COOKER == "03AC"
    assert EOJ_MICROWAVE == "03B8"
    assert EOJ_GRAVITY_PLATE == "0010"

    expected_keys = {
        EOJ_FRIDGE,
        EOJ_MICROWAVE,
        EOJ_IH_COOKING_HEATER,
        EOJ_RICE_COOKER,
        EOJ_AUTO_WEIGHTING_RICE_COOKER,
        EOJ_AUTO_COOKER,
        EOJ_HOME_BAKERY,
        EOJ_GRAVITY_PLATE,
        EOJ_CAMERA,
        EOJ_DESKTOP_IH,
        EOJ_HEMS_IH,
        EOJ_HEMS_DISHWASHER,
    }
    assert expected_keys.issubset(set(EOJ_NAME_MAP.keys()))
    assert EOJ_NAME_MAP[EOJ_FRIDGE] == "Fridge"


def test_kapf_headers_vs_reizo_headers():
    """REIZO headers include X-Reizo-Date by default, while KAPF headers omit it."""
    api = PanasonicAPI(access_token="tok_123")

    reizo_headers = api._get_headers()
    assert "X-Reizo-Date" in reizo_headers
    assert reizo_headers["User-Agent"] == USER_AGENT
    assert reizo_headers["Authorization"] == "Bearer tok_123"

    kapf_headers = api._get_kapf_headers()
    assert "X-Reizo-Date" not in kapf_headers
    assert kapf_headers["Content-Type"] == "application/json"
    assert kapf_headers["Accept"] == "application/json"
    assert kapf_headers["User-Agent"] == KAPF_USER_AGENT
    assert kapf_headers["Authorization"] == "Bearer tok_123"
    assert "X-API-Key" in kapf_headers


async def test_get_user_info_and_get_registered_devices_via_kapf(
    user_info_multi_appliance, device_registered_sample
):
    """Verify KAPF common endpoints use KAPF headers/base URL and parse multi-appliance fixtures."""
    # 1. get_user_info
    session = create_mock_session(
        MockClientResponse(status=200, json_data=user_info_multi_appliance)
    )
    api = PanasonicAPI(session=session, access_token="tok_123")
    user_info = await api.get_user_info()
    assert len(user_info["myAppliances"]) == 4

    call_args = session.request.call_args
    assert call_args.args[1] == f"{KAPF_API_BASE_URL}/user/info"
    assert "X-Reizo-Date" not in call_args.kwargs["headers"]

    # 2. get_registered_devices with isIotDevice=True
    session2 = create_mock_session(
        MockClientResponse(status=200, json_data=device_registered_sample)
    )
    api2 = PanasonicAPI(session=session2, access_token="tok_123")
    reg = await api2.get_registered_devices(is_iot_device=True)
    assert len(reg["products"]) == 2

    call_args2 = session2.request.call_args
    assert call_args2.args[1] == f"{KAPF_API_BASE_URL}/device/registered"
    assert call_args2.kwargs["params"] == {"isIotDevice": "true"}
    assert "X-Reizo-Date" not in call_args2.kwargs["headers"]
    assert call_args2.kwargs["headers"]["User-Agent"] == KAPF_USER_AGENT


async def test_push_links_only_fridge_in_multi_appliance_entry(
    mock_multi_appliance_entry, mock_panasonic_api
):
    """Push handler calls link_push_to_device only for 03B7 refrigerators, skipping others."""
    hass = MagicMock()
    handler = PanasonicPushHandler(hass, mock_panasonic_api, mock_multi_appliance_entry)

    mock_fcm_client = MagicMock()
    mock_fcm_client.checkin_or_register = AsyncMock(return_value="fcm_tok_1")
    mock_fcm_client.start = AsyncMock()
    mock_fcm_client.credentials = mock_multi_appliance_entry.data["fcm_credentials"]

    with (
        patch("firebase_messaging.FcmPushClient", return_value=mock_fcm_client),
        patch("firebase_messaging.FcmRegisterConfig"),
    ):
        await handler._async_start_client()

    mock_panasonic_api.link_push_to_device.assert_awaited_once_with(
        "fridge_001+abc/def", "term_multi_001"
    )


def test_multi_appliance_handler_factory_and_fixtures(
    user_info_multi_appliance, rc_operation_status_sample, mock_panasonic_api
):
    """Factory creates RefrigeratorHandler for 03B7 and DefaultApplianceHandler for others."""
    handlers = {
        app["info"]["applianceId"]: APIHandlerFactory.create(app["eoj"], mock_panasonic_api)
        for app in user_info_multi_appliance["myAppliances"]
    }
    assert isinstance(handlers["fridge_001+abc/def"], RefrigeratorHandler)
    assert isinstance(handlers["rc_001"], DefaultApplianceHandler)
    assert isinstance(handlers["ac_001"], DefaultApplianceHandler)
    assert isinstance(handlers["dw_001"], DefaultApplianceHandler)
    assert rc_operation_status_sample["status"]["name"] == "standby"
