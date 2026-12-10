"""脱离 MoviePilot 宿主运行 crabptdaily 单测所需的最小桩。"""

from __future__ import annotations

import logging
import sys
import tempfile
import types
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[3] / "plugins.v3"

DATA_DIR = Path(tempfile.mkdtemp(prefix="crabptdaily-test-"))


class _EventManager:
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


def _install_stubs() -> None:
    if "app.sdk.plugin" in sys.modules and hasattr(sys.modules["app.sdk.plugin"], "_PluginBase"):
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
    sdk_logging.logger = logging.getLogger("crabptdaily-test")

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

def _install_apscheduler_stub() -> None:
    """宿主自带 apscheduler，这里只桩出插件用到的 CronTrigger。"""
    if "apscheduler.triggers.cron" in sys.modules:
        return

    class CronTrigger:  # noqa: D101 - 只用于断言触发方式
        def __init__(self, expression: str) -> None:
            self.expression = expression

        @classmethod
        def from_crontab(cls, expression: str):
            if len(str(expression).split()) != 5:
                raise ValueError("cron 表达式需要 5 段")
            return cls(expression)

        def __repr__(self) -> str:
            return f"CronTrigger({self.expression!r})"

    aps = types.ModuleType("apscheduler")
    aps.__path__ = []  # type: ignore[attr-defined]
    triggers = types.ModuleType("apscheduler.triggers")
    triggers.__path__ = []  # type: ignore[attr-defined]
    cron = types.ModuleType("apscheduler.triggers.cron")
    cron.CronTrigger = CronTrigger
    aps.triggers = triggers
    triggers.cron = cron
    sys.modules.update(
        {
            "apscheduler": aps,
            "apscheduler.triggers": triggers,
            "apscheduler.triggers.cron": cron,
        }
    )


_install_apscheduler_stub()


def _install_apscheduler_stub() -> None:
    """宿主自带 apscheduler，这里只桩出插件用到的 CronTrigger。"""
    if "apscheduler.triggers.cron" in sys.modules:
        return

    class CronTrigger:  # noqa: D101 - 只用于断言触发方式
        def __init__(self, expression: str) -> None:
            self.expression = expression

        @classmethod
        def from_crontab(cls, expression: str):
            if len(str(expression).split()) != 5:
                raise ValueError("cron 表达式需要 5 段")
            return cls(expression)

        def __repr__(self) -> str:
            return f"CronTrigger({self.expression!r})"

    aps = types.ModuleType("apscheduler")
    aps.__path__ = []  # type: ignore[attr-defined]
    triggers = types.ModuleType("apscheduler.triggers")
    triggers.__path__ = []  # type: ignore[attr-defined]
    cron = types.ModuleType("apscheduler.triggers.cron")
    cron.CronTrigger = CronTrigger
    aps.triggers = triggers
    triggers.cron = cron
    sys.modules.update(
        {
            "apscheduler": aps,
            "apscheduler.triggers": triggers,
            "apscheduler.triggers.cron": cron,
        }
    )


_install_apscheduler_stub()


if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))
