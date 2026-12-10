"""脱离 MoviePilot 宿主运行 SkyRelief 单测所需的最小桩。

只桩掉 `app.schemas.types`（事件 / 消息 / 通知渠道枚举）与 `app.sdk.*` 里真正用到的名字，
流程状态机、解析、持久化跑的都是插件里的真实代码。
"""

from __future__ import annotations

import logging
import sys
import tempfile
import types
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[3] / "plugins.v3"
DATA_DIR = Path(tempfile.mkdtemp(prefix="skyrelief-test-"))


class _EventManager:
    def __init__(self) -> None:
        self.registrations: list = []

    def register(self, event_type=None):
        def decorator(func):
            self.registrations.append((event_type, func))
            return func

        return decorator


class _PluginBase:
    """插件基类桩：只提供数据目录、推送与配置落盘。"""

    def get_data_path(self) -> Path:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        return DATA_DIR

    def post_message(self, **kwargs) -> bool:
        self.messages = getattr(self, "messages", [])
        self.messages.append(kwargs)
        return True

    def update_config(self, config: dict) -> bool:
        self.saved_config = dict(config)
        return True

    def save_data(self, key, value) -> bool:
        return True

    def get_data(self, key, default=None):
        return default


def _upsert_enums() -> None:
    """别的插件的 conftest 可能先装了一套更薄的桩，这里只补齐缺的名字。"""
    types_mod = sys.modules.get("app.schemas.types")
    if types_mod is not None:
        if not hasattr(types_mod, "MessageType"):
            class MessageType:  # noqa: D401 - 桩
                Plugin = "Plugin"

            types_mod.MessageType = MessageType
        if not hasattr(types_mod, "NotificationChannel"):
            class NotificationChannel:  # noqa: D401 - 桩
                Web = "Web"

            types_mod.NotificationChannel = NotificationChannel
    if "app.sdk.config" not in sys.modules:
        sdk_config = types.ModuleType("app.sdk.config")
        sdk_config.settings = types.SimpleNamespace(PROXY={}, ROOT_PATH="")
        sys.modules["app.sdk.config"] = sdk_config


def _install_stubs() -> None:
    if "app.sdk.plugin" in sys.modules:
        _upsert_enums()
        return

    app = types.ModuleType("app")
    app.__path__ = []  # type: ignore[attr-defined]

    schemas = types.ModuleType("app.schemas")
    schemas.__path__ = []  # type: ignore[attr-defined]

    schemas_types = types.ModuleType("app.schemas.types")

    class EventType:
        PluginAction = "PluginAction"

    class MessageType:
        Plugin = "Plugin"

    class NotificationChannel:
        Web = "Web"

    schemas_types.EventType = EventType
    schemas_types.MessageType = MessageType
    schemas_types.NotificationChannel = NotificationChannel

    sdk = types.ModuleType("app.sdk")
    sdk.__path__ = []  # type: ignore[attr-defined]

    sdk_config = types.ModuleType("app.sdk.config")
    sdk_config.settings = types.SimpleNamespace(PROXY={}, ROOT_PATH="")

    sdk_events = types.ModuleType("app.sdk.events")

    class Event:
        def __init__(self, event_type=None, event_data=None) -> None:
            self.event_type = event_type
            self.event_data = event_data or {}

    sdk_events.Event = Event
    sdk_events.eventmanager = _EventManager()

    sdk_logging = types.ModuleType("app.sdk.logging")
    sdk_logging.logger = logging.getLogger("skyrelief-test")

    sdk_plugin = types.ModuleType("app.sdk.plugin")
    sdk_plugin._PluginBase = _PluginBase

    sys.modules.update({
        "app": app,
        "app.schemas": schemas,
        "app.schemas.types": schemas_types,
        "app.sdk": sdk,
        "app.sdk.config": sdk_config,
        "app.sdk.events": sdk_events,
        "app.sdk.logging": sdk_logging,
        "app.sdk.plugin": sdk_plugin,
    })
    app.schemas = schemas  # type: ignore[attr-defined]
    app.sdk = sdk  # type: ignore[attr-defined]


_install_stubs()

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))
