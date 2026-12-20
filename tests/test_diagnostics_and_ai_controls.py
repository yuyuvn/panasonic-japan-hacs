"""Tests for refrigerator diagnostics (error, MAC) and AI controls (AI Cooling, AI EcoNavi)."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr

from custom_components.panasonic_japan.api import (
    PanasonicAPI,
    PanasonicAuthError,
    PanasonicMaintenanceError,
    PanasonicRequestError,
    PanasonicVersionUnsupportedError,
)
from custom_components.panasonic_japan.binary_sensor import (
    PanasonicDeviceErrorBinarySensor,
    async_setup_entry as setup_binary_sensors,
)
from custom_components.panasonic_japan.coordinator import PanasonicDataUpdateCoordinator
from custom_components.panasonic_japan.handlers import RefrigeratorHandler
from custom_components.panasonic_japan.sensor import (
    PanasonicMacAddressSensor,
    PanasonicOperationModeSensor,
    async_setup_entry as setup_sensors,
)
from custom_components.panasonic_japan.switch import (
    async_setup_entry as setup_switches,
)
from tests.test_api import MockClientResponse, create_mock_session


async def test_api_diagnostics_and_ai_endpoints_success():
    """Verify URL encoding, query params, and JSON payloads for new fridge endpoints."""
    appliance_id = "abc+def/ghi"
    encoded_id = "abc-def_ghi"

    # 1. GET error
    session = create_mock_session(
        MockClientResponse(
            status=200,
            json_data={
                "appliance_id": appliance_id,
                "error_list": [{"error_code": "H01", "error_message": "Sensor error"}],
            },
        )
    )
    api = PanasonicAPI(session=session, access_token="tok")
    err_res = await api.get_device_error(appliance_id)
    assert err_res["error_list"][0]["error_code"] == "H01"
    assert f"/devices/{encoded_id}/error" in session.request.call_args.args[1]

    # 2. GET macaddress
    session = create_mock_session(
        MockClientResponse(status=200, json_data={"macAddress": "AA:BB:CC:DD:EE:FF"})
    )
    api = PanasonicAPI(session=session, access_token="tok")
    mac_res = await api.get_device_mac_address(appliance_id)
    assert mac_res == {"macAddress": "AA:BB:CC:DD:EE:FF"}
    assert f"/devices/{encoded_id}/macaddress" in session.request.call_args.args[1]

    # 3. GET/PUT aicooling/settings
    session = create_mock_session(MockClientResponse(status=200, json_data={"aicooling_status": True}))
    api = PanasonicAPI(session=session, access_token="tok")
    assert await api.get_ai_cooling_settings(appliance_id) == {"aicooling_status": True}

    with patch.object(api, "ensure_token_valid", new=AsyncMock()):
        await api.update_ai_cooling_settings(appliance_id, False)
    assert session.request.call_args.args[0] == "PUT"
    assert f"/devices/{encoded_id}/aicooling/settings" in session.request.call_args.args[1]
    assert session.request.call_args.kwargs["json"] == {"aicooling_status": False}

    # 4. GET/PUT aieconavi/settings, PUT control, GET condition
    session = create_mock_session(
        MockClientResponse(
            status=200,
            json_data={"param_list": [{"param_name": "houseSitting", "param_value": True}]},
        )
    )
    api = PanasonicAPI(session=session, access_token="tok")
    eco_res = await api.get_ai_econavi_settings(appliance_id, "term_1")
    assert eco_res["param_list"][0]["param_name"] == "houseSitting"
    assert session.request.call_args.kwargs["params"] == {"term_id": "term_1"}

    with patch.object(api, "ensure_token_valid", new=AsyncMock()):
        await api.update_ai_econavi_settings(
            appliance_id,
            {"term_id": "term_1", "param_list": [{"param_name": "houseSitting", "param_value": False}]},
        )
    assert session.request.call_args.args[0] == "PUT"
    assert f"/devices/{encoded_id}/aieconavi/settings" in session.request.call_args.args[1]

    with patch.object(api, "ensure_token_valid", new=AsyncMock()):
        await api.control_ai_econavi(appliance_id, "houseSitting", "start")
    assert session.request.call_args.kwargs["json"] == {
        "aieconavi_id": "houseSitting",
        "aieconavi_control": "start",
    }

    session = create_mock_session(
        MockClientResponse(
            status=200,
            json_data={"aieconavi_condition": True, "automation_status": False, "winter_setting_reason": 0},
        )
    )
    api = PanasonicAPI(session=session, access_token="tok")
    cond_res = await api.get_ai_econavi_condition(appliance_id, "house_sitting", "term_1")
    assert cond_res["aieconavi_condition"] is True
    assert session.request.call_args.kwargs["params"] == {
        "aieconavi_id": "house_sitting",
        "term_id": "term_1",
    }


async def test_api_optional_endpoints_fallback_on_404_400_and_empty():
    """Unsupported models returning 404/400/204/empty degrade to {}, while auth/503/E400Z999 propagate."""
    for status in (400, 404, 204):
        session = create_mock_session(MockClientResponse(status=status))
        api = PanasonicAPI(session=session, access_token="tok")
        assert await api.get_device_error("app_1") == {}
        assert await api.get_device_mac_address("app_1") == {}
        assert await api.get_ai_cooling_settings("app_1") == {}
        assert await api.get_ai_econavi_settings("app_1") == {}

    # 401 still raises PanasonicAuthError
    api_401 = PanasonicAPI(session=create_mock_session(MockClientResponse(status=401)), access_token="tok")
    with pytest.raises(PanasonicAuthError):
        await api_401.get_device_error("app_1")

    # 503 still raises PanasonicMaintenanceError
    api_503 = PanasonicAPI(session=create_mock_session(MockClientResponse(status=503)), access_token="tok")
    with pytest.raises(PanasonicMaintenanceError):
        await api_503.get_ai_cooling_settings("app_1")

    # 400 + E400Z999 still raises PanasonicVersionUnsupportedError
    api_ver = PanasonicAPI(
        session=create_mock_session(
            MockClientResponse(status=400, json_data={"error": {"code": "E400Z999", "message": "Update"}})
        ),
        access_token="tok",
    )
    with pytest.raises(PanasonicVersionUnsupportedError):
        await api_ver.get_device_mac_address("app_1")


async def test_handler_integrates_and_isolates_optional_endpoints():
    """RefrigeratorHandler fetches diagnostics/AI data and isolates optional failures."""
    api = MagicMock(spec=PanasonicAPI)
    api.get_device_status = AsyncMock(return_value={"operation_mode": "econavi"})
    api.get_device_settings = AsyncMock(return_value={"fast_ice_status": False})
    api.get_electricity_reduction = AsyncMock(return_value={"current_reduction_amount": 50})
    api.get_notification_settings = AsyncMock(return_value={"param_list": []})
    api.get_door_open_info = AsyncMock(return_value={})
    api.get_device_functions = AsyncMock(
        return_value={
            "reizo_function_list": [
                {"function_id": "aiCooling", "function_value": True},
                {"function_id": "houseSitting", "function_value": True},
            ]
        }
    )
    # One optional endpoint fails, others succeed
    api.get_device_error = AsyncMock(side_effect=PanasonicRequestError("HTTP 500 unexpected", status_code=500))
    api.get_device_mac_address = AsyncMock(return_value={"macAddress": "00:11:22:33:44:55"})
    api.get_ai_cooling_settings = AsyncMock(return_value={"aicooling_status": True})
    api.get_ai_econavi_settings = AsyncMock(
        return_value={"param_list": [{"param_name": "houseSitting", "param_value": True}]}
    )
    api.get_ai_econavi_condition = AsyncMock(
        return_value={"aieconavi_condition": True, "automation_status": True}
    )

    handler = RefrigeratorHandler(api)
    data = await handler.fetch_all_data("app_1", "term_1")

    assert data["device_error"] == {}
    assert data["mac_address"] == "00:11:22:33:44:55"
    assert data["ai_cooling"] == {"aicooling_status": True}
    assert data["ai_econavi"] == {"param_list": [{"param_name": "houseSitting", "param_value": True}]}
    assert "house_sitting" in data["ai_econavi_conditions"]


async def test_handler_skips_unsupported_ai_endpoints_and_reuses_cached_mac():
    """Handler skips AI endpoints disabled in functions and reuses cached MAC address."""
    api = MagicMock(spec=PanasonicAPI)
    api.get_device_status = AsyncMock(return_value={})
    api.get_device_settings = AsyncMock(return_value={})
    api.get_electricity_reduction = AsyncMock(return_value={})
    api.get_notification_settings = AsyncMock(return_value={})
    api.get_door_open_info = AsyncMock(return_value={})
    api.get_device_functions = AsyncMock(
        return_value={
            "reizo_function_list": [
                {"function_id": "aiCooling", "function_value": False},
                {"function_id": "houseSitting", "function_value": False},
            ]
        }
    )
    api.get_device_error = AsyncMock(return_value={"error_list": []})
    api.get_device_mac_address = AsyncMock(return_value={"macAddress": "AA:BB:CC:DD:EE:FF"})
    api.get_ai_cooling_settings = AsyncMock()
    api.get_ai_econavi_settings = AsyncMock()
    api.get_ai_econavi_condition = AsyncMock()

    handler = RefrigeratorHandler(api)
    data = await handler.fetch_all_data("app_1", "term_1", cached_mac_address="AA:BB:CC:DD:EE:FF")

    assert data["mac_address"] == "AA:BB:CC:DD:EE:FF"
    api.get_device_mac_address.assert_not_awaited()
    api.get_ai_cooling_settings.assert_not_awaited()
    api.get_ai_econavi_settings.assert_not_awaited()
    api.get_ai_econavi_condition.assert_not_awaited()


def _make_coord(data: dict) -> PanasonicDataUpdateCoordinator:
    hass = MagicMock()
    entry = MagicMock()
    entry.data = {"push_term_id": "term_1"}
    api = MagicMock(spec=PanasonicAPI)
    api.update_ai_cooling_settings = AsyncMock(return_value={})
    api.update_ai_econavi_settings = AsyncMock(return_value={})
    api.control_ai_econavi = AsyncMock(return_value={})
    coord = PanasonicDataUpdateCoordinator(
        hass=hass,
        config_entry=entry,
        appliance_info={"appliance_id": "fridge_1", "product_code": "NR-F607HPX", "eoj": "03B7"},
        api=api,
    )
    coord.data = data
    coord.async_request_refresh = AsyncMock()
    return coord


async def test_coordinator_caches_mac_and_dispatches_ai_controls():
    """Coordinator caches MAC address across fetches and dispatches AI control payloads."""
    coord = _make_coord(
        {
            "ai_econavi": {
                "param_list": [
                    {"param_name": "houseSitting", "param_value": False},
                    {"param_name": "preCooling", "param_value": True},
                ]
            }
        }
    )
    coord.handler = MagicMock()
    coord.handler.fetch_all_data = AsyncMock(return_value={"mac_address": "11:22:33:44:55:66"})

    first = await coord._fetch_all()
    assert first["mac_address"] == "11:22:33:44:55:66"
    assert coord._cached_mac_address == "11:22:33:44:55:66"

    await coord._fetch_all()
    coord.handler.fetch_all_data.assert_awaited_with(
        "fridge_1", "term_1", cached_mac_address="11:22:33:44:55:66"
    )

    await coord.async_set_ai_cooling(True)
    coord.api.update_ai_cooling_settings.assert_awaited_once_with("fridge_1", True)

    await coord.async_set_ai_econavi_setting("houseSitting", True)
    coord.api.update_ai_econavi_settings.assert_awaited_once_with(
        "fridge_1",
        {
            "term_id": "term_1",
            "param_list": [
                {"param_name": "houseSitting", "param_value": True},
                {"param_name": "preCooling", "param_value": True},
            ],
        },
    )

    await coord.async_control_ai_econavi("preCooling", "start")
    coord.api.control_ai_econavi.assert_awaited_once_with("fridge_1", "preCooling", "start")


async def test_entities_diagnostics_device_info_and_ai_switches():
    """Verify binary_sensor, MAC sensor/DeviceInfo, and AI switches behavior."""
    coord = _make_coord(
        {
            "device_status": {
                "operation_mode": "normal",
                "house_sitting_status": False,
                "pre_cooling_status": True,
                "winter_setting_status": False,
            },
            "notification_settings": {"param_list": []},
            "electricity": {},
            "door_open_info": {},
            "functions": {
                "aiCooling": True,
                "houseSitting": True,
                "coolOven": False,
                "doorOpenInfo": False,
                "firmwareUpdate": False,
            },
            "device_error": {
                "error_list": [{"error_code": "U04", "error_message": "Filter error"}]
            },
            "mac_address": "aa:bb:cc:dd:ee:ff",
            "ai_cooling": {"aicooling_status": True},
            "ai_econavi": {
                "param_list": [
                    {"param_name": "houseSitting", "param_value": True},
                    {"param_name": "houseSittingAuto", "param_value": False},
                    {"param_name": "preCooling", "param_value": True},
                    {"param_name": "preCoolingAuto", "param_value": False},
                ]
            },
            "ai_econavi_conditions": {
                "house_sitting": {"aieconavi_condition": True, "automation_status": False}
            },
        }
    )

    # 1. Binary sensor (error active)
    entry = MagicMock()
    entry.runtime_data.coordinators = {"fridge_1": coord}
    bin_sensors: list[PanasonicDeviceErrorBinarySensor] = []
    await setup_binary_sensors(coord.hass, entry, lambda ents: bin_sensors.extend(ents))
    assert len(bin_sensors) == 1
    err_sensor = bin_sensors[0]
    assert err_sensor.is_on is True
    assert err_sensor.entity_category == EntityCategory.DIAGNOSTIC
    assert err_sensor.extra_state_attributes["error_count"] == 1
    assert err_sensor.extra_state_attributes["error_codes"] == ["U04"]
    assert (dr.CONNECTION_NETWORK_MAC, dr.format_mac("aa:bb:cc:dd:ee:ff")) in err_sensor.device_info["connections"]

    # When error_list clears, is_on becomes False
    coord.data["device_error"] = {"error_list": []}
    assert err_sensor.is_on is False

    # 2. Sensors (MAC diagnostic + operation_mode conditions attribute)
    sensors = []
    await setup_sensors(coord.hass, entry, lambda ents: sensors.extend(ents))
    mac_sensors = [s for s in sensors if isinstance(s, PanasonicMacAddressSensor)]
    op_sensors = [s for s in sensors if isinstance(s, PanasonicOperationModeSensor)]
    assert len(mac_sensors) == 1
    assert mac_sensors[0].native_value == "aa:bb:cc:dd:ee:ff"
    assert mac_sensors[0].entity_category == EntityCategory.DIAGNOSTIC
    assert "ai_econavi_conditions" in op_sensors[0].extra_state_attributes

    # 3. Switches (AI cooling, AI EcoNavi settings, AI EcoNavi controls)
    switches = []
    await setup_switches(coord.hass, entry, lambda ents: switches.extend(ents))
    by_key = {s.entity_description.key: s for s in switches}
    assert "ai_cooling" in by_key
    assert "ai_econavi_house_sitting" in by_key
    assert "ai_econavi_pre_cooling_auto" in by_key
    assert "house_sitting_control" in by_key
    assert "pre_cooling_control" in by_key
    assert "winter_setting_control" in by_key

    assert by_key["ai_cooling"].is_on is True
    assert by_key["ai_econavi_house_sitting"].is_on is True
    assert by_key["ai_econavi_house_sitting_auto"].is_on is False
    assert by_key["pre_cooling_control"].is_on is True

    await by_key["ai_cooling"].async_turn_off()
    coord.api.update_ai_cooling_settings.assert_awaited_with("fridge_1", False)

    await by_key["ai_econavi_house_sitting_auto"].async_turn_on()
    coord.api.update_ai_econavi_settings.assert_awaited_once()

    await by_key["house_sitting_control"].async_turn_on()
    coord.api.control_ai_econavi.assert_awaited_with("fridge_1", "houseSitting", "start")
    await by_key["pre_cooling_control"].async_turn_off()
    coord.api.control_ai_econavi.assert_awaited_with("fridge_1", "preCooling", "stop")


@pytest.mark.parametrize(
    "error_records",
    [
        [{"error_code": "", "error_message": "エラーは解消されています。"}],
        [{"error_code": None, "error_message": "  エラーは解消されています  "}],
        [{"error_code": "   ", "error_message": "エラーは解消されています。　"}],
        [{}],
        [{"error_code": "", "error_message": "   "}],
        [{"error_code": None, "error_message": None}],
    ],
)
def test_device_error_resolved_and_empty_records_are_filtered(error_records):
    """Resolved messages (with/without trailing '。') and empty records yield is_on=False."""
    coord = _make_coord({"device_status": {}, "device_error": {"error_list": error_records}})
    sensor = PanasonicDeviceErrorBinarySensor(coord)

    assert sensor.is_on is False
    assert sensor.extra_state_attributes == {
        "error_count": 0,
        "error_codes": [],
        "error_messages": [],
        "errors": [],
    }


def test_device_error_mixed_resolved_and_active_counts_only_active():
    """Mixed resolved, empty, and active errors report only active errors."""
    coord = _make_coord(
        {
            "device_status": {},
            "device_error": {
                "error_list": [
                    {"error_code": "", "error_message": "エラーは解消されています。"},
                    {"error_code": "", "error_message": ""},
                    {"error_code": " U04 ", "error_message": " Filter error "},
                ]
            },
        }
    )
    sensor = PanasonicDeviceErrorBinarySensor(coord)

    assert sensor.is_on is True
    attrs = sensor.extra_state_attributes
    assert attrs["error_count"] == 1
    assert attrs["error_codes"] == ["U04"]
    assert attrs["error_messages"] == ["Filter error"]
    assert len(attrs["errors"]) == 1


def test_device_error_boundary_cases_for_code_and_message():
    """Boundary cases: code-only, message-only, and non-empty code with resolved text."""
    # 1. Code present, message empty -> active error
    coord_code_only = _make_coord(
        {
            "device_status": {},
            "device_error": {"error_list": [{"error_code": "H01", "error_message": ""}]},
        }
    )
    s1 = PanasonicDeviceErrorBinarySensor(coord_code_only)
    assert s1.is_on is True
    assert s1.extra_state_attributes["error_count"] == 1
    assert s1.extra_state_attributes["error_codes"] == ["H01"]
    assert s1.extra_state_attributes["error_messages"] == []

    # 2. Code empty, non-resolved message -> active error
    coord_msg_only = _make_coord(
        {
            "device_status": {},
            "device_error": {"error_list": [{"error_code": "", "error_message": "点検が必要です"}]},
        }
    )
    s2 = PanasonicDeviceErrorBinarySensor(coord_msg_only)
    assert s2.is_on is True
    assert s2.extra_state_attributes["error_count"] == 1
    assert s2.extra_state_attributes["error_codes"] == []
    assert s2.extra_state_attributes["error_messages"] == ["点検が必要です"]

    # 3. Code non-empty + resolved message -> preserved as active (not code rule maintained)
    coord_code_with_resolved_msg = _make_coord(
        {
            "device_status": {},
            "device_error": {
                "error_list": [{"error_code": "H99", "error_message": "エラーは解消されています。"}]
            },
        }
    )
    s3 = PanasonicDeviceErrorBinarySensor(coord_code_with_resolved_msg)
    assert s3.is_on is True
    assert s3.extra_state_attributes["error_codes"] == ["H99"]


async def test_coordinator_normalizes_both_device_error_and_error_info():
    """Coordinator._fetch_all and _normalize_error_info filter resolved/empty items on both structures."""
    coord = _make_coord({})
    coord.handler = MagicMock()
    coord.handler.fetch_all_data = AsyncMock(
        return_value={
            "device_error": {
                "appliance_id": "fridge_1",
                "error_list": [
                    {"error_code": "", "error_message": "エラーは解消されています。"},
                    {"error_code": "", "error_message": ""},
                    {"error_code": "H01", "error_message": "Sensor error"},
                ],
            },
            "error_info": {
                "errors": [
                    {"error_code": "", "error_message": "エラーは解消されています"},
                    {"error_code": "U04", "error_message": "Filter error"},
                ]
            },
        }
    )

    data = await coord._fetch_all()
    assert data["device_error"]["appliance_id"] == "fridge_1"
    assert data["device_error"]["error_list"] == [
        {"error_code": "H01", "error_message": "Sensor error"}
    ]
    assert data["error_info"]["has_error"] is True
    assert data["error_info"]["error_count"] == 1
    assert data["error_info"]["error_codes"] == ["U04"]
    assert data["error_info"]["error_messages"] == ["Filter error"]

    # Fallback via error_info.errors on binary sensor
    coord.data = {
        "device_status": {},
        "error_info": {
            "errors": [{"error_code": None, "error_message": "エラーは解消されています"}]
        },
    }
    sensor = PanasonicDeviceErrorBinarySensor(coord)
    assert sensor.is_on is False
    assert sensor.extra_state_attributes["error_count"] == 0


@pytest.mark.parametrize(
    "bad_data",
    [
        {"device_status": None, "device_error": None},
        {"device_status": "invalid", "device_error": {}},
        {"device_status": {}, "device_error": {"error_list": None}},
        {"device_status": {}, "device_error": {"error_list": [None, "bad", 123, {}]}},
        {"device_status": None, "error_info": None},
        {"device_status": None, "error_info": {"errors": [None, "bad", {}]}},
    ],
)
def test_device_error_handles_malformed_and_none_data_safely(bad_data):
    """Malformed inputs and device_status=None do not raise and evaluate to is_on=False."""
    coord = _make_coord(bad_data)
    sensor = PanasonicDeviceErrorBinarySensor(coord)

    assert sensor.is_on is False
    assert sensor.extra_state_attributes == {
        "error_count": 0,
        "error_codes": [],
        "error_messages": [],
        "errors": [],
    }
    normalized = PanasonicDataUpdateCoordinator._normalize_error_info(bad_data.get("error_info"))
    assert normalized["has_error"] is False
    assert normalized["error_count"] == 0
