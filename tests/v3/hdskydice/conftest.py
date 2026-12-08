"""脱离 MoviePilot 宿主运行插件单测所需的最小桩。

只桩掉 `app.schemas` 与 `app.sdk` 里插件真正用到的那几个名字，
其余逻辑（解析、统计、策略、持久化、队列调度）跑的是真实代码。
"""

from __future__ import annotations

import logging
import sys
import tempfile
import types
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[3] / "plugins.v3"

DATA_DIR = Path(tempfile.mkdtemp(prefix="hdskydice-test-"))


class _EventManager:
    """记录注册情况，不真正分发事件。"""

    def __init__(self) -> None:
        self.handlers: list = []
        self.registrations: list = []

    def register(self, event_type=None):
        def decorator(func):
            self.registrations.append((event_type, func))
            self.handlers.append(func)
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


def _install_stubs() -> None:
    if "app.sdk.plugin" in sys.modules:
        return

    app = types.ModuleType("app")
    app.__path__ = []  # type: ignore[attr-defined]

    schemas = types.ModuleType("app.schemas")
    schemas.__path__ = []  # type: ignore[attr-defined]

    schemas_types = types.ModuleType("app.schemas.types")

    class EventType:
        PluginAction = "PluginAction"

    schemas_types.EventType = EventType

    sdk = types.ModuleType("app.sdk")
    sdk.__path__ = []  # type: ignore[attr-defined]

    sdk_events = types.ModuleType("app.sdk.events")

    class Event:
        def __init__(self, event_type=None, event_data=None) -> None:
            self.event_type = event_type
            self.event_data = event_data or {}

    sdk_events.Event = Event
    sdk_events.eventmanager = _EventManager()

    sdk_logging = types.ModuleType("app.sdk.logging")
    sdk_logging.logger = logging.getLogger("hdskydice-test")

    sdk_plugin = types.ModuleType("app.sdk.plugin")
    sdk_plugin._PluginBase = _PluginBase

    sys.modules.update(
        {
            "app": app,
            "app.schemas": schemas,
            "app.schemas.types": schemas_types,
            "app.sdk": sdk,
            "app.sdk.events": sdk_events,
            "app.sdk.logging": sdk_logging,
            "app.sdk.plugin": sdk_plugin,
        }
    )
    app.schemas = schemas
    app.sdk = sdk


_install_stubs()

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))
