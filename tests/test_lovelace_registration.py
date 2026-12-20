"""Tests for Lovelace card static path, frontend, and resource registration."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.panasonic_japan import (
    _CARD_PATH_REGISTERED,
    _CARD_URL,
    _TRANSLATIONS_URL,
    _async_register_lovelace_resource,
    async_setup,
    async_setup_entry,
)


def _make_mock_hass() -> MagicMock:
    """Create a minimal mock HomeAssistant object."""
    hass = MagicMock()
    hass.data = {}
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    hass.http.register_static_path = MagicMock()
    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.services = MagicMock()
    hass.services.has_service = MagicMock(return_value=True)
    return hass


def test_manifest_includes_frontend_dependency() -> None:
    """Verify manifest.json declares frontend in dependencies."""
    manifest_path = Path("custom_components/panasonic_japan/manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "frontend" in manifest.get("dependencies", [])


def test_card_js_has_duplicate_registration_guards() -> None:
    """Verify panasonic-cooloven-card.js guards customElements.define and customCards."""
    card_js = Path(
        "custom_components/panasonic_japan/frontend/panasonic-cooloven-card.js"
    ).read_text(encoding="utf-8")
    assert "customElements.get('panasonic-cooloven-card')" in card_js
    assert "window.customCards.some(" in card_js


async def test_async_setup_registers_static_paths_once_and_extra_js() -> None:
    """Verify async_setup registers static paths once and adds extra JS URL."""
    hass = _make_mock_hass()

    with patch("custom_components.panasonic_japan.add_extra_js_url") as mock_extra_js:
        assert await async_setup(hass, {}) is True
        assert await async_setup(hass, {}) is True

    assert hass.data[_CARD_PATH_REGISTERED] is True
    assert hass.http.async_register_static_paths.await_count == 1
    registered_configs = hass.http.async_register_static_paths.await_args.args[0]
    url_paths = [cfg.url_path for cfg in registered_configs]
    assert url_paths == [_CARD_URL, _TRANSLATIONS_URL]
    for cfg in registered_configs:
        assert Path(cfg.path).exists()
        assert cfg.cache_headers is False

    assert mock_extra_js.call_count == 2
    mock_extra_js.assert_called_with(hass, _CARD_URL)


async def test_async_setup_fallback_register_static_path() -> None:
    """Verify fallback to legacy register_static_path when async_register_static_paths is absent."""
    hass = _make_mock_hass()
    del hass.http.async_register_static_paths

    with patch("custom_components.panasonic_japan.add_extra_js_url"):
        assert await async_setup(hass, {}) is True

    assert hass.http.register_static_path.call_count == 2
    called_urls = [c.args[0] for c in hass.http.register_static_path.call_args_list]
    assert called_urls == [_CARD_URL, _TRANSLATIONS_URL]


async def test_lovelace_resource_storage_mode_registers_and_skips_duplicate() -> None:
    """Verify Storage-mode Lovelace resource registration and duplicate prevention."""
    hass = _make_mock_hass()
    items: list[dict[str, str]] = []

    async def _create_item(data: dict[str, str]) -> dict[str, str]:
        items.append(data)
        return data

    resources = SimpleNamespace(
        async_get_info=AsyncMock(),
        async_items=MagicMock(side_effect=lambda: list(items)),
        async_create_item=AsyncMock(side_effect=_create_item),
    )
    hass.data["lovelace"] = SimpleNamespace(
        resource_mode="storage",
        resources=resources,
    )

    # First call registers the module resource
    await _async_register_lovelace_resource(hass)
    resources.async_create_item.assert_awaited_once_with(
        {"res_type": "module", "url": _CARD_URL}
    )

    # Second call detects existing URL and skips creation
    await _async_register_lovelace_resource(hass)
    assert resources.async_create_item.await_count == 1


async def test_lovelace_resource_skips_yaml_mode_and_uninitialized() -> None:
    """Verify Lovelace registration is skipped cleanly in YAML mode or when uninitialized."""
    hass = _make_mock_hass()

    # Case 1: lovelace not initialized
    await _async_register_lovelace_resource(hass)

    # Case 2: YAML mode
    resources = SimpleNamespace(
        async_get_info=AsyncMock(),
        async_items=MagicMock(return_value=[]),
        async_create_item=AsyncMock(),
    )
    hass.data["lovelace"] = SimpleNamespace(
        resource_mode="yaml",
        resources=resources,
    )
    await _async_register_lovelace_resource(hass)
    resources.async_get_info.assert_not_called()
    resources.async_create_item.assert_not_called()


async def test_lovelace_resource_logs_warning_and_does_not_raise_on_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify exceptions during Lovelace registration log a warning and do not abort setup."""
    hass = _make_mock_hass()
    resources = SimpleNamespace(
        async_get_info=AsyncMock(side_effect=RuntimeError("boom")),
        async_items=MagicMock(return_value=[]),
        async_create_item=AsyncMock(),
    )
    hass.data["lovelace"] = SimpleNamespace(
        resource_mode="storage",
        resources=resources,
    )

    with caplog.at_level(logging.WARNING):
        await _async_register_lovelace_resource(hass)

    assert any("Unable to register Lovelace resource" in rec.message for rec in caplog.records)


async def test_async_setup_entry_triggers_lovelace_registration() -> None:
    """Verify async_setup_entry triggers Lovelace resource registration on completion."""
    hass = _make_mock_hass()
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.data = {"appliances": [], "access_token": "tok", "refresh_token": "ref"}

    with (
        patch("custom_components.panasonic_japan.async_get_clientsession", return_value=MagicMock()),
        patch("custom_components.panasonic_japan.dr.async_get", return_value=MagicMock()),
        patch(
            "custom_components.panasonic_japan._async_register_lovelace_resource",
            new_callable=AsyncMock,
        ) as mock_reg,
    ):
        result = await async_setup_entry(hass, entry)

    assert result is True
    mock_reg.assert_awaited_once_with(hass)
