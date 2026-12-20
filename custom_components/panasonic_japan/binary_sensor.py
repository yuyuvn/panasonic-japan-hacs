"""Binary sensor platform for Panasonic Japan diagnostics."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import PanasonicDataUpdateCoordinator
from .data import PanasonicConfigEntry
from .entity import PanasonicEntity
from .utils import is_fridge_eoj


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PanasonicConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Panasonic Japan binary sensors from a config entry."""
    coordinators = entry.runtime_data.coordinators

    entities = [
        PanasonicDeviceErrorBinarySensor(coordinator)
        for coordinator in coordinators.values()
        if is_fridge_eoj(coordinator.eoj)
    ]
    async_add_entities(entities)


class PanasonicDeviceErrorBinarySensor(PanasonicEntity, BinarySensorEntity):
    """Diagnostic binary sensor indicating refrigerator error status."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "device_error"

    def __init__(self, coordinator: PanasonicDataUpdateCoordinator) -> None:
        """Initialize the error binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.appliance_id}_device_error"

    def _error_list(self) -> list[dict[str, Any]]:
        data = self.coordinator.data or {}
        device_error = data.get("device_error", {})
        if not isinstance(device_error, dict):
            return []
        errors = device_error.get("error_list")
        if not isinstance(errors, list):
            return []
        return [item for item in errors if isinstance(item, dict)]

    @property
    def is_on(self) -> bool:
        """Return True if any refrigerator error is active."""
        if self._error_list():
            return True
        device_status = (self.coordinator.data or {}).get("device_status", {})
        return bool(device_status.get("device_err_status", False))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return error details as attributes."""
        errors = self._error_list()
        return {
            "error_count": len(errors),
            "error_codes": [e.get("error_code", "") for e in errors if e.get("error_code")],
            "error_messages": [e.get("error_message", "") for e in errors if e.get("error_message")],
            "errors": errors,
        }
