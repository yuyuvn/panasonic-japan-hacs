from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import inspect
import logging
from typing import Any, Callable

from .api import (
    PanasonicAPI,
    PanasonicAPIError,
    PanasonicAuthError,
    PanasonicMaintenanceError,
    PanasonicVersionUnsupportedError,
)
from .const import EOJ_FRIDGE

_LOGGER = logging.getLogger(__name__)
_AI_ECONAVI_CONDITION_KINDS = ("house_sitting", "pre_cooling", "winter_setting")


class BaseApplianceHandler(ABC):
    """家電種別ごとの処理を定義する抽象ハンドラークラス"""

    def __init__(self, api_client: PanasonicAPI) -> None:
        self.api = api_client

    @abstractmethod
    async def fetch_all_data(
        self,
        appliance_id: str,
        push_term_id: str = "",
        *,
        cached_mac_address: str | None = None,
    ) -> dict[str, Any]:
        """該当家電に必要な全データを一括取得する抽象メソッド"""
        pass


class RefrigeratorHandler(BaseApplianceHandler):
    """冷蔵庫（EOJ: 03B7）専用のAPIハンドラー"""

    async def _fetch_optional(
        self,
        fn: Callable[..., Any] | None,
        *args: Any,
        label: str,
    ) -> dict[str, Any]:
        """Safely invoke an optional endpoint without failing overall polling."""
        if not callable(fn):
            return {}
        try:
            result = fn(*args)
            if inspect.isawaitable(result):
                result = await result
            return result if isinstance(result, dict) else {}
        except (
            PanasonicAuthError,
            PanasonicMaintenanceError,
            PanasonicVersionUnsupportedError,
        ):
            raise
        except PanasonicAPIError as err:
            _LOGGER.debug("Optional fetch '%s' failed cleanly: %s", label, err)
            return {}
        except Exception as err:
            _LOGGER.debug("Optional fetch '%s' raised unexpected error: %s", label, err)
            return {}

    async def fetch_all_data(
        self,
        appliance_id: str,
        push_term_id: str = "",
        *,
        cached_mac_address: str | None = None,
    ) -> dict[str, Any]:
        # aiohttp により 6 つの基本エンドポイントを非同期に完全並列取得
        (
            device_status,
            device_settings,
            electricity_data,
            notification_settings,
            door_open_info,
            device_functions,
        ) = await asyncio.gather(
            self.api.get_device_status(appliance_id),
            self.api.get_device_settings(appliance_id),
            self.api.get_electricity_reduction(appliance_id),
            self.api.get_notification_settings(appliance_id, push_term_id),
            self.api.get_door_open_info(appliance_id),
            self.api.get_device_functions(appliance_id),
        )

        merged_status = dict(device_status) if isinstance(device_status, dict) else {}
        if isinstance(device_settings, dict):
            merged_status.update(device_settings)

        functions_dict: dict[str, bool] = {}
        specs_dict: dict[str, Any] = {}
        if isinstance(device_functions, dict):
            for func in device_functions.get("reizo_function_list", []):
                if isinstance(func, dict) and "function_id" in func:
                    functions_dict[func["function_id"]] = bool(func.get("function_value", False))
            for spec in device_functions.get("reizo_spec_list", []):
                if isinstance(spec, dict) and "spec_id" in spec:
                    specs_dict[spec["spec_id"]] = spec.get("spec_value")

        # 診断・AI系オプションエンドポイントを個別分離して並列取得
        error_task = self._fetch_optional(
            getattr(self.api, "get_device_error", None),
            appliance_id,
            label="device_error",
        )
        mac_task = (
            asyncio.sleep(0, result={"macAddress": cached_mac_address})
            if cached_mac_address
            else self._fetch_optional(
                getattr(self.api, "get_device_mac_address", None),
                appliance_id,
                label="mac_address",
            )
        )
        ai_cooling_supported = (not functions_dict) or functions_dict.get("aiCooling", False)
        ai_cooling_task = (
            self._fetch_optional(
                getattr(self.api, "get_ai_cooling_settings", None),
                appliance_id,
                label="ai_cooling",
            )
            if ai_cooling_supported
            else asyncio.sleep(0, result={})
        )
        ai_econavi_supported = (not functions_dict) or functions_dict.get("houseSitting", False)
        ai_econavi_task = (
            self._fetch_optional(
                getattr(self.api, "get_ai_econavi_settings", None),
                appliance_id,
                push_term_id,
                label="ai_econavi",
            )
            if ai_econavi_supported
            else asyncio.sleep(0, result={})
        )
        condition_tasks = [
            self._fetch_optional(
                getattr(self.api, "get_ai_econavi_condition", None),
                appliance_id,
                kind,
                push_term_id,
                label=f"ai_econavi_condition:{kind}",
            )
            if ai_econavi_supported
            else asyncio.sleep(0, result={})
            for kind in _AI_ECONAVI_CONDITION_KINDS
        ]

        device_error, mac_data, ai_cooling, ai_econavi, *condition_results = await asyncio.gather(
            error_task,
            mac_task,
            ai_cooling_task,
            ai_econavi_task,
            *condition_tasks,
        )

        mac_address = ""
        if isinstance(mac_data, dict):
            mac_address = str(mac_data.get("macAddress") or cached_mac_address or "")
        elif cached_mac_address:
            mac_address = cached_mac_address

        ai_econavi_conditions = {
            kind: res
            for kind, res in zip(_AI_ECONAVI_CONDITION_KINDS, condition_results)
            if isinstance(res, dict) and res
        }

        return {
            "device_status": merged_status,
            "notification_settings": notification_settings if isinstance(notification_settings, dict) else {},
            "electricity": electricity_data if isinstance(electricity_data, dict) else {},
            "door_open_info": door_open_info if isinstance(door_open_info, dict) else {},
            "functions": functions_dict,
            "specs": specs_dict,
            "raw_functions": device_functions if isinstance(device_functions, dict) else {},
            "device_error": device_error if isinstance(device_error, dict) else {},
            "mac_address": mac_address,
            "ai_cooling": ai_cooling if isinstance(ai_cooling, dict) else {},
            "ai_econavi": ai_econavi if isinstance(ai_econavi, dict) else {},
            "ai_econavi_conditions": ai_econavi_conditions,
        }

class DefaultApplianceHandler(BaseApplianceHandler):
    """未対応の eoj 向けフォールバックハンドラー"""

    async def fetch_all_data(
        self,
        appliance_id: str,
        push_term_id: str = "",
        *,
        cached_mac_address: str | None = None,
    ) -> dict[str, Any]:
        _LOGGER.warning("Unsupported EOJ code: returning empty status")
        return {
            "device_status": {},
            "notification_settings": {},
            "electricity": {},
        }


class APIHandlerFactory:
    """eoj に基づいて適切なハンドラーを生成するファクトリ"""

    _HANDLERS: dict[str, type[BaseApplianceHandler]] = {
        EOJ_FRIDGE: RefrigeratorHandler,
    }

    @classmethod
    def create(cls, eoj: str | None, api_client: PanasonicAPI) -> BaseApplianceHandler:
        """指定された eoj に対応するハンドラーを生成"""
        if not eoj:
            return DefaultApplianceHandler(api_client)

        normalized_eoj = eoj.upper()
        handler_cls = cls._HANDLERS.get(normalized_eoj, DefaultApplianceHandler)
        return handler_cls(api_client)