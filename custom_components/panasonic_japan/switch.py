"""Switch platform for Panasonic Japan."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import PanasonicDataUpdateCoordinator
from .data import PanasonicConfigEntry
from .entity import PanasonicEntity
from .utils import is_fridge_eoj

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class PanasonicSwitchDescription(SwitchEntityDescription):
    """Describe a Panasonic fridge switch."""
    status_key: str = ""
    data_source: str = "device_status"
    required_function: str | None = None
    control_id: str | None = None


SWITCHES: tuple[PanasonicSwitchDescription, ...] = (
    PanasonicSwitchDescription(
        key="fast_ice",
        translation_key="fast_ice_status",
        icon="mdi:snowflake-variant",
        status_key="fast_ice_status",
    ),
    PanasonicSwitchDescription(
        key="stop_ice",
        translation_key="stop_ice_status",
        icon="mdi:snowflake-off",
        status_key="stop_ice_status",
    ),
    PanasonicSwitchDescription(
        key="fresh_frozen",
        translation_key="fresh_frozen_status",
        icon="mdi:fridge-industrial",
        status_key="fresh_frozen_status",
        required_function="freshFrozen",
    ),
    PanasonicSwitchDescription(
        key="econavi_lamp",
        translation_key="econavi_lamp_status",
        icon="mdi:lightbulb",
        status_key="econavi_lamp_status",
        required_function="econaviLedOnOff",
    ),
    PanasonicSwitchDescription(
        key="notify_water_shortage",
        translation_key="notify_water_shortage",
        icon="mdi:water-alert",
        status_key="waterShortage",
        entity_category=EntityCategory.CONFIG,
        data_source="notification_settings",
    ),
    PanasonicSwitchDescription(
        key="notify_cool_oven",
        translation_key="notify_cool_oven",
        icon="mdi:snowflake-alert",
        status_key="coolOven",
        entity_category=EntityCategory.CONFIG,
        data_source="notification_settings",
        required_function="coolOven",
    ),
    PanasonicSwitchDescription(
        key="notify_ice_completed",
        translation_key="notify_ice_completed",
        icon="mdi:fridge-alert",
        status_key="iceCompleted",
        entity_category=EntityCategory.CONFIG,
        data_source="notification_settings",
    ),
    PanasonicSwitchDescription(
        key="notify_error_occurred",
        translation_key="notify_error_occurred",
        icon="mdi:alert-circle",
        status_key="errorOccured",
        entity_category=EntityCategory.CONFIG,
        data_source="notification_settings",
    ),
    PanasonicSwitchDescription(
        key="notify_door_open",
        translation_key="notify_door_open",
        icon="mdi:door-open",
        status_key="doorOpenInfo",
        entity_category=EntityCategory.CONFIG,
        data_source="notification_settings",
        required_function="doorOpenInfo",
    ),
    PanasonicSwitchDescription(
        key="ai_cooling",
        translation_key="ai_cooling",
        icon="mdi:snowflake-thermometer",
        status_key="aicooling_status",
        entity_category=EntityCategory.CONFIG,
        data_source="ai_cooling",
        required_function="aiCooling",
    ),
    PanasonicSwitchDescription(
        key="ai_econavi_house_sitting",
        translation_key="ai_econavi_house_sitting",
        icon="mdi:home-clock",
        status_key="houseSitting",
        entity_category=EntityCategory.CONFIG,
        data_source="ai_econavi",
        required_function="houseSitting",
    ),
    PanasonicSwitchDescription(
        key="ai_econavi_house_sitting_auto",
        translation_key="ai_econavi_house_sitting_auto",
        icon="mdi:home-automation",
        status_key="houseSittingAuto",
        entity_category=EntityCategory.CONFIG,
        data_source="ai_econavi",
        required_function="houseSitting",
    ),
    PanasonicSwitchDescription(
        key="ai_econavi_pre_cooling",
        translation_key="ai_econavi_pre_cooling",
        icon="mdi:snowflake-check",
        status_key="preCooling",
        entity_category=EntityCategory.CONFIG,
        data_source="ai_econavi",
        required_function="houseSitting",
    ),
    PanasonicSwitchDescription(
        key="ai_econavi_pre_cooling_auto",
        translation_key="ai_econavi_pre_cooling_auto",
        icon="mdi:auto-fix",
        status_key="preCoolingAuto",
        entity_category=EntityCategory.CONFIG,
        data_source="ai_econavi",
        required_function="houseSitting",
    ),
    PanasonicSwitchDescription(
        key="house_sitting_control",
        translation_key="house_sitting_control",
        icon="mdi:home-export-outline",
        status_key="house_sitting_status",
        data_source="ai_econavi_control",
        required_function="houseSitting",
        control_id="houseSitting",
    ),
    PanasonicSwitchDescription(
        key="pre_cooling_control",
        translation_key="pre_cooling_control",
        icon="mdi:snowflake-alert",
        status_key="pre_cooling_status",
        data_source="ai_econavi_control",
        required_function="houseSitting",
        control_id="preCooling",
    ),
    PanasonicSwitchDescription(
        key="winter_setting_control",
        translation_key="winter_setting_control",
        icon="mdi:weather-snowy",
        status_key="winter_setting_status",
        data_source="ai_econavi_control",
        required_function="houseSitting",
        control_id="winterSetting",
    ),
)


def _has_param_item(source_dict: dict[str, Any], param_name: str) -> bool:
    """Return True if param_list contains an entry matching param_name."""
    param_list = source_dict.get("param_list", [])
    return any(
        isinstance(item, dict) and item.get("param_name") == param_name
        for item in param_list
    )


def _get_param_item_value(source_dict: dict[str, Any], param_name: str) -> bool:
    """Get boolean param_value from param_list."""
    for item in source_dict.get("param_list", []):
        if isinstance(item, dict) and item.get("param_name") == param_name:
            return bool(item.get("param_value", False))
    return False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PanasonicConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Panasonic Japan switches from a config entry."""
    coordinators = entry.runtime_data.coordinators

    entities = []
    for coordinator in coordinators.values():
        if is_fridge_eoj(coordinator.eoj):
            data = coordinator.data or {}
            device_status = data.get("device_status", {})
            notification_settings = data.get("notification_settings", {})
            ai_cooling = data.get("ai_cooling", {})
            ai_econavi = data.get("ai_econavi", {})

            for description in SWITCHES:
                if description.required_function and not coordinator.is_function_supported(
                    description.required_function
                ):
                    continue

                if description.data_source == "notification_settings":
                    if _has_param_item(notification_settings, description.status_key):
                        entities.append(PanasonicSwitch(coordinator, description))
                elif description.data_source == "ai_econavi":
                    if _has_param_item(ai_econavi, description.status_key):
                        entities.append(PanasonicSwitch(coordinator, description))
                elif description.data_source == "ai_cooling":
                    if description.status_key in ai_cooling:
                        entities.append(PanasonicSwitch(coordinator, description))
                else:
                    if description.status_key in device_status:
                        entities.append(PanasonicSwitch(coordinator, description))

    async_add_entities(entities)


class PanasonicSwitch(PanasonicEntity, SwitchEntity):
    """A controllable boolean switch on the Panasonic fridge."""

    entity_description: PanasonicSwitchDescription

    def __init__(
        self,
        coordinator: PanasonicDataUpdateCoordinator,
        description: PanasonicSwitchDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.appliance_id}_{description.key}"
        if description.entity_category:
            self._attr_entity_category = description.entity_category

    @property
    def is_on(self) -> bool | None:
        """Return current state."""
        data = self.coordinator.data or {}
        source = self.entity_description.data_source
        if source in ("notification_settings", "ai_econavi"):
            return _get_param_item_value(data.get(source, {}), self.entity_description.status_key)
        if source == "ai_cooling":
            return bool(data.get("ai_cooling", {}).get(self.entity_description.status_key, False))

        # device_status / ai_econavi_control
        return data.get("device_status", {}).get(self.entity_description.status_key)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on."""
        await self._control({self.entity_description.status_key: True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off."""
        await self._control({self.entity_description.status_key: False})

    async def _control(self, payload: dict[str, Any]) -> None:
        """Send command to device or update notification settings."""
        data = self.coordinator.data or {}
        source = self.entity_description.data_source
        target_key = self.entity_description.status_key
        target_value = bool(payload.get(target_key))

        if source == "notification_settings":
            current_settings = dict(data.get("notification_settings", {}))
            if "param_list" in current_settings:
                for item in current_settings["param_list"]:
                    if item.get("param_name") == target_key:
                        item["param_value"] = target_value
                        if target_key == "doorOpenInfo":
                            if target_value is True:
                                if "param_time" not in item or not item["param_time"]:
                                    item["param_time"] = 1
                            else:
                                if "param_time" in item:
                                    del item["param_time"]
                        break

            await self.coordinator.api.update_notification_settings(
                self.coordinator.appliance_id,
                current_settings,
            )
            await self.coordinator.async_request_refresh()
        elif source == "ai_cooling":
            await self.coordinator.async_set_ai_cooling(target_value)
        elif source == "ai_econavi":
            await self.coordinator.async_set_ai_econavi_setting(target_key, target_value)
        elif source == "ai_econavi_control" and self.entity_description.control_id:
            await self.coordinator.async_control_ai_econavi(
                self.entity_description.control_id,
                "start" if target_value else "stop",
            )
        else:
            await self.coordinator.async_control_device(payload)