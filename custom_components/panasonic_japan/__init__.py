"""Panasonic Japan integration setup."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import PanasonicAPI
from .const import DOMAIN, EOJ_NAME_MAP, PLATFORMS
from .coordinator import PanasonicDataUpdateCoordinator
from .data import PanasonicConfigEntry, PanasonicData
from .push import PanasonicPushHandler
from .services import async_register_services, async_unregister_services
from .utils import normalize_eoj

_LOGGER = logging.getLogger(__name__)
_CARD_URL = "/panasonic_japan_assets/panasonic-cooloven-card.js"
_TRANSLATIONS_URL = "/panasonic_japan_assets/translations"
_CARD_PATH_REGISTERED = f"{DOMAIN}_card_path_registered"
_LOVELACE_RESOURCE_LOCK = f"{DOMAIN}_lovelace_resource_lock"


async def _async_register_static_paths_once(hass: HomeAssistant) -> None:
    """Register static paths for the Lovelace card and translations once."""
    if hass.data.get(_CARD_PATH_REGISTERED):
        return

    base_dir = Path(__file__).parent
    card_path = str(base_dir / "frontend" / "panasonic-cooloven-card.js")
    translations_path = str(base_dir / "translations")

    async_register_paths = getattr(hass.http, "async_register_static_paths", None)
    if async_register_paths is not None:
        from homeassistant.components.http import StaticPathConfig

        await async_register_paths([
            StaticPathConfig(_CARD_URL, card_path, cache_headers=False),
            StaticPathConfig(_TRANSLATIONS_URL, translations_path, cache_headers=False),
        ])
    else:
        hass.http.register_static_path(_CARD_URL, card_path, False)
        hass.http.register_static_path(_TRANSLATIONS_URL, translations_path, False)

    hass.data[_CARD_PATH_REGISTERED] = True


async def _async_register_lovelace_resource(hass: HomeAssistant) -> None:
    """Add the card to Storage-mode Lovelace resources when available."""
    lock = hass.data.get(_LOVELACE_RESOURCE_LOCK)
    if lock is None:
        lock = hass.data[_LOVELACE_RESOURCE_LOCK] = asyncio.Lock()

    async with lock:
        try:
            lovelace_data = hass.data.get("lovelace")
            if lovelace_data is None:
                _LOGGER.debug("Lovelace is not set up; deferring card resource registration")
                return

            if getattr(lovelace_data, "resource_mode", None) != "storage":
                _LOGGER.debug(
                    "Lovelace is not in Storage mode; leaving card resource configuration unchanged"
                )
                return

            resources = getattr(lovelace_data, "resources", None)
            get_info = getattr(resources, "async_get_info", None)
            get_items = getattr(resources, "async_items", None)
            create_item = getattr(resources, "async_create_item", None)
            if not all(callable(method) for method in (get_info, get_items, create_item)):
                _LOGGER.debug("Lovelace resource collection does not support Storage registration")
                return

            await get_info()
            if any(
                isinstance(item, dict) and item.get("url") == _CARD_URL
                for item in (get_items() or [])
            ):
                _LOGGER.debug("Lovelace resource already registered: %s", _CARD_URL)
                return

            await create_item({"res_type": "module", "url": _CARD_URL})
            _LOGGER.debug("Registered Lovelace resource: %s", _CARD_URL)
        except Exception:
            _LOGGER.warning(
                "Unable to register Lovelace resource %s; continuing integration setup",
                _CARD_URL,
                exc_info=True,
            )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the dashboard card and translations for the lifetime of Home Assistant."""
    await _async_register_static_paths_once(hass)
    add_extra_js_url(hass, _CARD_URL)
    await _async_register_lovelace_resource(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PanasonicConfigEntry) -> bool:
    """Set up Panasonic Japan from a config entry."""
    try:
        appliances = entry.data.get("appliances", [])
        _LOGGER.debug("Appliances in entry data: %s", appliances)

        if not appliances:
            _LOGGER.warning("No appliances found in config entry, but continuing setup.")

        session = async_get_clientsession(hass)

        def _save_tokens(access_token: str, refresh_token: str | None) -> None:
            new_data = dict(entry.data)
            new_data[CONF_ACCESS_TOKEN] = access_token
            if refresh_token:
                new_data["refresh_token"] = refresh_token
            hass.config_entries.async_update_entry(entry, data=new_data)
            _LOGGER.info("Access token updated and persisted via callback")

        api = PanasonicAPI(
            session=session,
            access_token=entry.data.get(CONF_ACCESS_TOKEN),
            refresh_token=entry.data.get("refresh_token"),
            token_updated_callback=_save_tokens,
        )

        push_handler: PanasonicPushHandler | None = None
        if appliances:
            push_handler = PanasonicPushHandler(hass, api, entry)
            await push_handler.async_start()

        coordinators: dict[str, PanasonicDataUpdateCoordinator] = {}
        device_reg = dr.async_get(hass)

        for appliance_info in appliances:
            info_dict = appliance_info.get("info", {})
            appliance_id = info_dict.get("applianceId") or appliance_info.get("appliance_id")
            product_code = info_dict.get("productCode") or appliance_info.get("product_code")

            if appliance_id:
                appliance_info["appliance_id"] = appliance_id
            if product_code:
                appliance_info["product_code"] = product_code

            _LOGGER.debug("Processing appliance_id: %s, info: %s", appliance_id, appliance_info)

            if not appliance_id:
                _LOGGER.warning("Appliance ID is empty, skipping.")
                continue

            coordinator = PanasonicDataUpdateCoordinator(hass, entry, appliance_info, api)
            await coordinator.async_config_entry_first_refresh()

            coordinators[appliance_id] = coordinator

            eoj_upper = normalize_eoj(coordinator.eoj or appliance_info.get("eoj"))
            device_type_name = EOJ_NAME_MAP.get(eoj_upper, "Appliance")
            resolved_product_code = coordinator.product_code or product_code
            device_name = f"Panasonic {device_type_name} ({resolved_product_code})"

            mac_address = (coordinator.data or {}).get("mac_address")
            connections = (
                {(dr.CONNECTION_NETWORK_MAC, dr.format_mac(mac_address))}
                if isinstance(mac_address, str) and mac_address
                else None
            )
            _LOGGER.debug("Creating device in DeviceRegistry: %s (id: %s)", device_name, appliance_id)
            device_reg.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, appliance_id)},
                connections=connections,
                manufacturer="Panasonic",
                name=device_name,
                model=resolved_product_code,
            )

        entry.runtime_data = PanasonicData(
            api=api,
            coordinators=coordinators,
            push_handler=push_handler,
        )

        async_register_services(hass)

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

        await _async_register_lovelace_resource(hass)

        return True

    except ConfigEntryAuthFailed as err:
        _LOGGER.warning("Authentication expired, starting re-auth flow: %s", err)
        entry.async_start_reauth(hass)
        return False


async def async_unload_entry(hass: HomeAssistant, entry: PanasonicConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        if entry.runtime_data.push_handler:
            await entry.runtime_data.push_handler.async_stop()
        if not hass.config_entries.async_loaded_entries(DOMAIN):
            async_unregister_services(hass)

    return unload_ok
