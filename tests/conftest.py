"""Shared pytest fixtures and stub loaders for Panasonic Japan tests."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.panasonic_japan.api import PanasonicAPI

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def load_fixture_json(filename: str) -> dict[str, Any]:
    """Load a JSON fixture file from tests/fixtures/."""
    path = FIXTURES_DIR / filename
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def fixture_loader() -> Callable[[str], dict[str, Any]]:
    """Return a callable to load JSON fixtures by filename."""
    return load_fixture_json


@pytest.fixture
def user_info_multi_appliance() -> dict[str, Any]:
    """Sample KAPF user/info response containing fridge and non-fridge appliances."""
    return load_fixture_json("user_info_multi_appliance.json")


@pytest.fixture
def device_registered_sample() -> dict[str, Any]:
    """Sample KAPF device/registered response."""
    return load_fixture_json("device_registered.json")


@pytest.fixture
def rc_operation_status_sample() -> dict[str, Any]:
    """Sample KAPF rc/devices/properties/operationStatus response."""
    return load_fixture_json("rc_operation_status.json")


@pytest.fixture
def mock_multi_appliance_entry(user_info_multi_appliance: dict[str, Any]) -> MagicMock:
    """Create a mock ConfigEntry containing multiple appliance types."""
    entry = MagicMock()
    entry.entry_id = "multi_entry_001"
    entry.data = {
        "access_token": "dummy_access",
        "refresh_token": "dummy_refresh",
        "push_term_id": "term_multi_001",
        "fcm_credentials": {"fcm": {"registration": {"token": "fcm_tok_1"}}},
        "appliances": user_info_multi_appliance["myAppliances"],
    }
    return entry


@pytest.fixture
def mock_panasonic_api() -> MagicMock:
    """Create a mock PanasonicAPI with common async methods pre-configured."""
    api = MagicMock(spec=PanasonicAPI)
    api.access_token = "dummy_access"
    api.refresh_token = "dummy_refresh"
    api.register_push_term = AsyncMock(return_value={"termId": "term_multi_001"})
    api.link_push_to_device = AsyncMock(return_value={})
    api.get_user_info = AsyncMock(
        return_value=load_fixture_json("user_info_multi_appliance.json")
    )
    api.get_registered_devices = AsyncMock(
        return_value=load_fixture_json("device_registered.json")
    )
    return api
