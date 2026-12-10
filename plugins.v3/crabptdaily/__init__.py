"""蟹黄堡每日任务插件（MoviePilot V3）。

对接 `https://mr.crabpt.vip` 的积分系统（Vue SPA + `/prod-api` 接口），每天自动完成：

1. 随机签到（仪表盘 - 今日签到 - 随机签到）
2. 每日拼手气红包（站点有就有，没有就跳过）
3. 积分抽奖（积分抽奖 - 立即抽奖，默认按今日剩余次数抽满）

三项都有前置状态检查：今天签过、红包领过、次数用完都会跳过，
不会重复领取，也不会把积分抽干（可配置保留积分数）。

鉴权用账号密码换 JWT，token 落盘后复用，过期自动重登。
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from .client import DEFAULT_BASE_URL, CrabClient, CrabError, jwt_expires_at, token_alive
from .store import Store
from .tasks import LABELS, DailyRunner

try:  # 宿主统一响应模型
    from app import schemas as _host_schemas
except Exception:  # noqa: BLE001 - 单测等无宿主环境下退回普通字典
    _host_schemas = None

# get_page() 的按钮由宿主 PageRender 发起请求，严格校验三字段 envelope
API_RESPONSE = getattr(_host_schemas, "Response", None) if _host_schemas else None
API_RESPONSE_MODEL = API_RESPONSE if API_RESPONSE is not None else dict

CONFIG_DEFAULTS: dict[str, Any] = {
    # 基础
    "enabled": False,
    "notify": True,
    "dashboard": True,
    # 账号
    "account": "",
    "password": "",
    "base_url": DEFAULT_BASE_URL,
    "timeout": 20,
    "proxy": "",
    # 任务参数
    "checkin_mode": "random",
    "draw_times": 10,
    "keep_points": 0,
    # 调度
    "run_cron": "5 0 * * *",
}

CHECKIN_MODES = [
    {"title": "随机签到", "value": "random"},
    {"title": "固定签到", "value": "fixed"},
]


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on", "是")


def _to_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _envelope(success: bool, message: str = "", data: Optional[dict] = None) -> Any:
    """构造宿主三字段 envelope：业务数据一律放 data，message 必须是字符串。"""
    payload: dict[str, Any] = {
        "success": bool(success),
        "message": str(message or ""),
        "data": {} if data is None else data,
    }
    if API_RESPONSE is not None:
        return API_RESPONSE(**payload)
    return payload


class CrabPTDaily(_PluginBase):
    """蟹黄堡每日任务：签到、拼手气红包、积分抽奖。"""

    plugin_name = "蟹黄堡每日任务"
    plugin_desc = (
        "每天自动完成蟹黄堡（mr.crabpt.vip）的随机签到、每日拼手气红包与积分抽奖，"
        "带前置状态检查与积分保护，首页仪表板可看当日战果。"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.0.0"
    plugin_label = "站点,签到,积分"
    plugin_author = "CruiseYu"
    author_url = "https://github.com/CruiseYuGH"
    plugin_config_prefix = "crabptdaily_"
    plugin_order = 23
    auth_level = 1

    _enabled: bool = False
    _config: dict[str, Any] = {}
    _store: Optional[Store] = None
    _client: Optional[CrabClient] = None
    _runner: Optional[DailyRunner] = None
    _lock = threading.Lock()
    _last_error: str = ""

    # ---------------- 生命周期 ----------------

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """读取配置，按需重建数据层与 API 客户端（不在这里发网络请求）。"""
        self.stop_service()

        self._config = dict(CONFIG_DEFAULTS)
        if config:
            for key in CONFIG_DEFAULTS:
                if key in config:
                    self._config[key] = config[key]
        self._enabled = _to_bool(self._config.get("enabled"), False)
        self._last_error = ""

        self._store = Store(self.get_data_path())

        base_url = str(self._config.get("base_url") or DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
        self._client = CrabClient(
            base_url=base_url,
            timeout=float(_to_int(self._config.get("timeout"), 20, 5, 120)),
            proxy=str(self._config.get("proxy") or "").strip() or None,
        )
        saved = self._store.load_token()
        token = str(saved.get("token") or "")
        if token:
            self._client.token = token
            if not token_alive(token):
                logger.info("蟹黄堡每日任务：本地 token 已过期，下个任务会重新登录")

        self._runner = DailyRunner(self._client, self._store, credentials=self._credentials)

        if not self._enabled:
            logger.info("蟹黄堡每日任务：插件未启用")
            return
        if not self._credentials()[0]:
            logger.warning("蟹黄堡每日任务：还没配置账号，插件不会执行任务")
            return
        logger.info(
            f"蟹黄堡每日任务：已就绪（站点 {base_url}，签到 {self._config.get('checkin_mode')}，"
            f"抽奖 {self._config.get('draw_times')} 次，保留 {self._config.get('keep_points')} 积分）"
        )

    def get_state(self) -> bool:
        return bool(self._enabled)

    def stop_service(self) -> None:
        """释放 HTTP 连接，可重复调用。"""
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
        self._client = None
        self._runner = None

    # ---------------- 定时服务 ----------------

    def get_service(self) -> list[dict[str, Any]]:
        """按 cron 跑每日任务，默认每天 00:05。"""
        if not self._enabled or not self._credentials()[0]:
            return []

        cron = str(self._config.get("run_cron") or "").strip()
        if cron.count(" ") != 4:
            logger.warning(f"蟹黄堡每日任务：cron 表达式不合法（{cron}），跳过定时任务")
            return []
        try:
            from apscheduler.triggers.cron import CronTrigger

            trigger = CronTrigger.from_crontab(cron)
        except Exception as error:  # noqa: BLE001 - 触发器建不起来就退化成手动
            logger.warning(f"蟹黄堡每日任务：注册定时任务失败 {error}")
            return []

        return [
            {
                "id": "CrabPTDaily",
                "name": "蟹黄堡每日任务",
                "trigger": trigger,
                "func": self.run_daily,
                "kwargs": {},
            }
        ]

    # ---------------- 执行 ----------------

    def _credentials(self) -> tuple[str, str]:
        return (
            str(self._config.get("account") or "").strip(),
            str(self._config.get("password") or ""),
        )

    def _task_config(self) -> dict[str, Any]:
        return {
            "checkin_mode": str(self._config.get("checkin_mode") or "random"),
            "draw_times": _to_int(self._config.get("draw_times"), 10, 0, 10),
            "keep_points": _to_int(self._config.get("keep_points"), 0, 0, 10**7),
        }

    def run_daily(self) -> dict:
        """跑一遍三项任务；定时服务与页面按钮共用。"""
        if not self._enabled:
            return {"ok": False, "message": "插件未启用", "actions": {}, "points": 0}
        if self._runner is None or self._store is None:
            return {"ok": False, "message": "插件未初始化", "actions": {}, "points": 0}
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "message": "任务正在运行，请稍后", "actions": {}, "points": 0}

        try:
            result = self._runner.run(self._task_config())
        except Exception as error:  # noqa: BLE001 - 兜底，避免定时任务把线程带崩
            self._last_error = f"{type(error).__name__}: {error}"
            self._store.log("run", False, self._last_error)
            logger.error(f"蟹黄堡每日任务：执行失败 {self._last_error}")
            return {"ok": False, "message": self._last_error, "actions": {}, "points": 0}
        finally:
            self._lock.release()

        self._last_error = "" if result.get("ok") else str(result.get("message") or "")
        logger.info(f"蟹黄堡每日任务：{result.get('message')}")
        if _to_bool(self._config.get("notify"), True):
            self._notify(result)
        return result

    def _notify(self, result: dict) -> None:
        try:
            head = "蟹黄堡每日任务完成" if result.get("ok") else "蟹黄堡每日任务有异常"
            text = str(result.get("message") or "")
            if result.get("points"):
                text = f"{text}\n当前积分：{result['points']}"
            self.post_message(title=head, text=text)
        except Exception as error:  # noqa: BLE001 - 推送失败只记日志
            logger.warning(f"蟹黄堡每日任务：消息推送失败 {error}")

    # ---------------- 登录 ----------------

    def refresh_login(self) -> dict:
        """强制重新登录一次，用来验证账号密码。"""
        if self._runner is None:
            return {"ok": False, "message": "插件未初始化"}
        account, password = self._credentials()
        if not account or not password:
            return {"ok": False, "message": "请先在配置里填写账号和密码"}
        try:
            data = self._client.login(account, password) if self._client else {}
            if self._client is not None and self._store is not None:
                self._store.save_token(self._client.token, account, jwt_expires_at(self._client.token))
                self._store.log("login", True, "重新登录成功")
            user = (data or {}).get("user") or {}
            return {
                "ok": True,
                "message": f"登录成功：{user.get('username') or account}，积分 {user.get('points', 0)}",
                "points": int(user.get("points") or 0),
            }
        except CrabError as error:
            if self._store is not None:
                self._store.log("login", False, str(error))
            return {"ok": False, "message": str(error)}

    def _pull_status(self) -> dict:
        """拉一次站点实时状态，写进 store，供页面展示。"""
        if self._runner is None:
            return {}
        runner = self._runner
        data: dict[str, Any] = {}
        errors: list[str] = []
        # 复用 runner 的重登逻辑，token 过期时这里也能自愈
        try:
            me = runner._call(self._client.me) if self._client else {}
            data["points"] = int(me.get("points") or 0)
            data["username"] = me.get("username") or ""
        except CrabError as error:
            errors.append(f"积分：{error}")
        try:
            data["checkin_status"] = runner._call(self._client.checkin_status) if self._client else {}
        except CrabError as error:
            errors.append(f"签到：{error}")
        try:
            data["packet_status"] = runner._call(self._client.daily_packet) if self._client else {}
        except CrabError as error:
            errors.append(f"红包：{error}")
        try:
            current = runner._call(self._client.lottery_current) if self._client else {}
            data["lottery_status"] = current
        except CrabError as error:
            errors.append(f"抽奖：{error}")

        if self._store is not None:
            self._store.update_state(status=data, status_at=self._now())
        if errors:
            self._last_error = "；".join(errors)
        return {"status": data, "errors": errors}

    @staticmethod
    def _now() -> str:
        from datetime import datetime

        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # ---------------- 远程命令 ----------------

    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        return [
            {
                "cmd": "/蟹堡",
                "event": EventType.PluginAction,
                "desc": "查看今日签到、红包与抽奖状态",
                "category": "站点",
                "data": {"action": "crabptdaily_state"},
            },
            {
                "cmd": "/蟹堡执行",
                "event": EventType.PluginAction,
                "desc": "立即跑一遍签到、红包与抽奖",
                "category": "站点",
                "data": {"action": "crabptdaily_run"},
            },
        ]

    @eventmanager.register(EventType.PluginAction)
    def _on_plugin_action(self, event: Event) -> None:
        if not event or not isinstance(event.event_data, dict):
            return
        action = str(event.event_data.get("action") or "")
        if not action.startswith("crabptdaily_"):
            return
        if not self._enabled:
            self._reply(event, "蟹黄堡每日任务", "插件未启用")
            return
        if action == "crabptdaily_state":
            self._reply(event, "蟹黄堡每日任务", self._state_text())
            return
        if action == "crabptdaily_run":
            result = self.run_daily()
            self._reply(
                event,
                "蟹黄堡每日任务",
                str(result.get("message") or "") + (f"\n当前积分：{result['points']}" if result.get("points") else ""),
            )

    def _reply(self, event: Event, title: str, text: str) -> None:
        try:
            self.post_message(
                channel=event.event_data.get("channel"),
                title=title,
                text=text,
                userid=event.event_data.get("user"),
            )
        except Exception as error:  # noqa: BLE001
            logger.warning(f"蟹黄堡每日任务：回复命令失败 {error}")

    def _state_text(self) -> str:
        snapshot = self._snapshot()
        lines = [f"账号：{snapshot.get('account') or '-'}", f"积分：{snapshot.get('points') or 0}"]
        checkin = snapshot.get("checkin") or {}
        lines.append("今日签到：" + ("已签" if checkin.get("checked") else "未签"))
        if checkin.get("continuousDays"):
            lines.append(f"连续签到：{checkin['continuousDays']} 天")
        packet = snapshot.get("packet") or {}
        lines.append(f"今日红包：{packet.get('amount') or 0} 积分")
        lottery = snapshot.get("lottery") or {}
        lines.append(f"今日抽奖：{lottery.get('draws') or 0} 次，回 {lottery.get('reward') or 0} 积分")
        return "\n".join(lines)

    # ---------------- API ----------------

    def get_api(self) -> list[dict[str, Any]]:
        return [
            {
                "path": "/state",
                "endpoint": self.api_state,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "今日状态与最近记录",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/refresh",
                "endpoint": self.api_refresh,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "拉取站点实时状态",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/run",
                "endpoint": self.api_run,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "执行全部每日任务",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/checkin",
                "endpoint": self.api_checkin,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "只做签到",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/packet",
                "endpoint": self.api_packet,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "只领每日红包",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/lottery",
                "endpoint": self.api_lottery,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "只做积分抽奖",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/login",
                "endpoint": self.api_login,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "用配置里的账号密码重新登录",
                "response_model": API_RESPONSE_MODEL,
            },
        ]

    def api_state(self) -> Any:
        return _envelope(True, "", self._snapshot())

    def api_refresh(self) -> Any:
        if not self._enabled:
            return _envelope(False, "插件未启用")
        pulled = self._pull_status()
        if pulled.get("errors"):
            return _envelope(False, "；".join(pulled["errors"]), self._snapshot())
        return _envelope(True, "已刷新站点状态", self._snapshot())

    def api_run(self) -> Any:
        result = self.run_daily()
        return _envelope(
            bool(result.get("ok")),
            str(result.get("message") or ""),
            {"points": result.get("points", 0), "state": self._snapshot()},
        )

    def _single(self, name: str, func: Any) -> Any:
        """单个动作的公共外壳：登录、限流、写日志、返回 envelope。"""
        if not self._enabled:
            return _envelope(False, "插件未启用")
        if self._runner is None:
            return _envelope(False, "插件未初始化")
        if not self._lock.acquire(blocking=False):
            return _envelope(False, "任务正在运行，请稍后")
        try:
            # 每个动作内部都会先确认登录态，过期会在这里自动重登
            result = func()
        except CrabError as error:
            if self._store is not None:
                self._store.log(name, False, str(error))
            return _envelope(False, str(error))
        except Exception as error:  # noqa: BLE001
            if self._store is not None:
                self._store.log(name, False, f"{type(error).__name__}: {error}")
            return _envelope(False, f"{type(error).__name__}: {error}")
        finally:
            self._lock.release()

        if self._store is not None:
            self._store.log(name, bool(result.get("ok")), str(result.get("message") or ""))
        return _envelope(
            bool(result.get("ok")),
            str(result.get("message") or ""),
            {"detail": result.get("detail") or {}, "state": self._snapshot()},
        )

    def api_checkin(self) -> Any:
        return self._single(
            "checkin", lambda: self._runner.checkin(str(self._config.get("checkin_mode") or "random"))
        )

    def api_packet(self) -> Any:
        return self._single("packet", lambda: self._runner.packet())

    def api_lottery(self) -> Any:
        return self._single(
            "lottery",
            lambda: self._runner.lottery(
                _to_int(self._config.get("draw_times"), 10, 0, 10),
                _to_int(self._config.get("keep_points"), 0, 0, 10**7),
            ),
        )

    def api_login(self) -> Any:
        result = self.refresh_login()
        return _envelope(bool(result.get("ok")), str(result.get("message") or ""), {"state": self._snapshot()})

    # ---------------- 状态汇总（只读本地，不发网络请求） ----------------

    def _snapshot(self) -> dict[str, Any]:
        store = self._store
        state = store.state() if store else {}
        status = state.get("status") or {}

        checkin_status = status.get("checkin_status") or {}
        packet_status = status.get("packet_status") or {}
        lottery_status = status.get("lottery_status") or {}

        checkin_detail = state.get("checkin") or {}
        packet_detail = state.get("packet") or {}
        lottery_detail = state.get("lottery") or {}

        checked = bool(checkin_status.get("checked") or checkin_detail.get("pointsEarned"))
        packet_done = bool(
            int(packet_status.get("amount") or 0) > 0 or int(packet_detail.get("amount") or 0) > 0
        )

        remaining = lottery_status.get("todayRemaining")
        used = lottery_status.get("todayUsed")

        return {
            "account": str(self._config.get("account") or ""),
            "base_url": str(self._config.get("base_url") or DEFAULT_BASE_URL),
            "points": int(state.get("points") or status.get("points") or 0),
            "checkin": {
                "checked": checked,
                "continuousDays": int(
                    checkin_status.get("continuousDays") or checkin_detail.get("continuousDays") or 0
                ),
                "pointsEarned": int(checkin_detail.get("pointsEarned") or 0),
                "message": "今日已签到" if checked else "今日未签到",
            },
            "packet": {
                "done": packet_done,
                "amount": int(packet_detail.get("amount") or packet_status.get("amount") or 0),
                "remaining": packet_status.get("remaining"),
                "enabled": packet_status.get("enabled", True),
                "message": "今日已领取" if packet_done else "今日未领取",
            },
            "lottery": {
                # 本地有明细就用明细，没有就取站点给的今日已用次数
                "draws": int(lottery_detail.get("draws") or lottery_status.get("todayUsed") or 0),
                "spent": int(lottery_detail.get("spent") or 0),
                "reward": int(lottery_detail.get("reward") or 0),
                "remaining": remaining,
                "used": used,
                "cost": int((lottery_status.get("activity") or {}).get("costPoints") or 0),
                "tally": lottery_detail.get("tally") or {},
            },
            "status_at": state.get("status_at") or "",
            "last_error": self._last_error,
            "enabled": self._enabled,
            "draws": store.draws(10) if store else [],
            "runs": store.runs(12) if store else [],
        }

    # ---------------- 配置页面 ----------------

    def _switch(self, model: str, label: str, cols: int, md: int) -> dict:
        return {
            "component": "VCol",
            "props": {"cols": cols, "md": md},
            "content": [
                {"component": "VSwitch", "props": {"model": model, "label": label, "color": "primary"}}
            ],
        }

    def _text(self, model: str, label: str, hint: str = "", cols: int = 12, md: int = 4) -> dict:
        props: dict[str, Any] = {"model": model, "label": label}
        if hint:
            props.update({"hint": hint, "persistentHint": True})
        return {
            "component": "VCol",
            "props": {"cols": cols, "md": md},
            "content": [{"component": "VTextField", "props": props}],
        }

    def _password(self, model: str, label: str, hint: str = "") -> dict:
        props: dict[str, Any] = {
            "model": model,
            "label": label,
            "type": "password",
            "autocomplete": "new-password",
        }
        if hint:
            props.update({"hint": hint, "persistentHint": True})
        return {
            "component": "VCol",
            "props": {"cols": 12, "md": 4},
            "content": [{"component": "VTextField", "props": props}],
        }

    def _select(self, model: str, label: str, items: list[dict], hint: str = "", md: int = 4) -> dict:
        props: dict[str, Any] = {"model": model, "label": label, "items": items}
        if hint:
            props.update({"hint": hint, "persistentHint": True})
        return {
            "component": "VCol",
            "props": {"cols": 12, "md": md},
            "content": [{"component": "VSelect", "props": props}],
        }

    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            self._switch("enabled", "启用插件", 12, 3),
                            self._switch("dashboard", "显示首页仪表板", 12, 3),
                            self._switch("notify", "执行后推送通知", 12, 3),
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "class": "mb-3",
                            "text": (
                                "用账号密码登录 mr.crabpt.vip，token 会自动缓存，过期后下次任务自动重登。"
                                "三项任务执行前都会先查状态，签过、领过、次数用完会自动跳过。"
                            ),
                        },
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._text("account", "账号", "站点的登录名", 12, 4),
                            self._password("password", "密码", "只存在本地配置里", ),
                            self._text("base_url", "站点地址", f"默认 {DEFAULT_BASE_URL}", 12, 4),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._select(
                                "checkin_mode",
                                "签到方式",
                                CHECKIN_MODES,
                                "随机签到收益 10-30，固定签到收益固定",
                            ),
                            self._text("draw_times", "每天抽奖次数", "0-10，按站点今日剩余次数取较小值", 12, 4),
                            self._text("keep_points", "保留积分", "抽奖时给账号留的底，0 表示不保留", 12, 4),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._text("run_cron", "执行时间", "cron 五段式，默认 5 0 * * *（每天 00:05）", 12, 4),
                            self._text("timeout", "请求超时(秒)", "5-120", 12, 4),
                            self._text("proxy", "代理地址", "留空直连，如 http://192.168.7.151:7890", 12, 4),
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "warning",
                            "variant": "tonal",
                            "text": (
                                "抽奖会消耗积分（本站每次 10 分）。想先确认流程，可以把「每天抽奖次数」设为 0，"
                                "只跑签到和红包，观察几天再打开。"
                            ),
                        },
                    },
                ],
            }
        ], dict(CONFIG_DEFAULTS)

    # ---------------- 详情页 ----------------

    def _card(self, title: str, content: list[dict]) -> dict:
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "class": "mb-3"},
            "content": [
                {"component": "VCardTitle", "text": title},
                {"component": "VCardText", "content": content},
            ],
        }

    def _table(self, headers: list[str], rows: list[list[str]]) -> dict:
        return {
            "component": "VTable",
            "props": {"density": "compact", "hover": True},
            "content": [
                {
                    "component": "thead",
                    "content": [
                        {"component": "tr", "content": [{"component": "th", "text": h} for h in headers]}
                    ],
                },
                {
                    "component": "tbody",
                    "content": [
                        {"component": "tr", "content": [{"component": "td", "text": str(c)} for c in row]}
                        for row in rows
                    ],
                },
            ],
        }

    def _action_bar(self) -> dict:
        buttons = [
            ("执行全部", "primary", "plugin/CrabPTDaily/run", "post"),
            ("只签到", "success", "plugin/CrabPTDaily/checkin", "post"),
            ("领红包", "warning", "plugin/CrabPTDaily/packet", "post"),
            ("去抽奖", "secondary", "plugin/CrabPTDaily/lottery", "post"),
            ("刷新状态", "info", "plugin/CrabPTDaily/refresh", "get"),
            ("重新登录", "error", "plugin/CrabPTDaily/login", "post"),
        ]
        return {
            "component": "div",
            "props": {"class": "d-flex flex-wrap ga-2 mb-3"},
            "content": [
                {
                    "component": "VBtn",
                    "props": {"color": color, "variant": "tonal", "size": "small"},
                    "text": label,
                    "events": {"click": {"api": api, "method": method}},
                }
                for label, color, api, method in buttons
            ],
        }

    def _overview_card(self) -> dict:
        snapshot = self._snapshot()
        checkin = snapshot.get("checkin") or {}
        packet = snapshot.get("packet") or {}
        lottery = snapshot.get("lottery") or {}

        lines = [f"账号：{snapshot.get('account') or '未配置'}　积分：{snapshot.get('points') or 0}"]
        lines.append(
            "签到："
            + ("已签" if checkin.get("checked") else "未签")
            + (f"（连续 {checkin.get('continuousDays')} 天）" if checkin.get("continuousDays") else "")
            + (f"，今日 +{checkin.get('pointsEarned')}" if checkin.get("pointsEarned") else "")
        )
        packet_text = "今日红包："
        if packet.get("amount"):
            packet_text += f"已领 +{packet.get('amount')}"
        elif packet.get("enabled") is False:
            packet_text += "站点未开启"
        else:
            packet_text += "未领"
        if packet.get("remaining") is not None:
            packet_text += f"（今日剩余 {packet.get('remaining')} 份）"
        lines.append(packet_text)

        lottery_text = f"抽奖：今日已抽 {lottery.get('draws') or 0} 次"
        if lottery.get("spent"):
            lottery_text += f"，花 {lottery.get('spent')} 积分"
        if lottery.get("reward"):
            lottery_text += f"，回 {lottery.get('reward')} 积分"
        if lottery.get("remaining") is not None:
            lottery_text += f"（站点剩余 {lottery.get('remaining')} 次）"
        lines.append(lottery_text)
        if snapshot.get("status_at"):
            lines.append(f"状态更新：{snapshot['status_at']}")

        return self._card(
            "今日概览",
            [
                {
                    "component": "div",
                    "props": {"class": "text-body-2", "style": "white-space: pre-line"},
                    "text": "\n".join(lines),
                }
            ],
        )

    def _draws_card(self) -> dict:
        snapshot = self._snapshot()
        rows = [
            [row.get("at", ""), row.get("prize", ""), row.get("reward", 0), row.get("cost", 0)]
            for row in snapshot.get("draws") or []
        ]
        content: list[dict] = []
        if rows:
            content.append(self._table(["时间", "奖品", "回分", "耗分"], rows))
        else:
            content.append(
                {"component": "div", "props": {"class": "text-body-2 text-medium-emphasis"}, "text": "还没有抽奖记录"}
            )
        return self._card("最近抽奖", content)

    def _runs_card(self) -> dict:
        snapshot = self._snapshot()
        rows = [
            [
                row.get("at", ""),
                LABELS.get(str(row.get("action")), str(row.get("action") or "")),
                "成功" if row.get("ok") else "失败",
                row.get("message", ""),
            ]
            for row in snapshot.get("runs") or []
        ]
        content: list[dict] = []
        if rows:
            content.append(self._table(["时间", "动作", "结果", "说明"], rows))
        else:
            content.append(
                {"component": "div", "props": {"class": "text-body-2 text-medium-emphasis"}, "text": "还没有执行记录"}
            )
        return self._card("最近执行", content)

    def get_page(self) -> Optional[list[dict]]:
        if not self._enabled:
            return [
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "variant": "tonal", "text": "插件未启用，请先在配置里打开。"},
                }
            ]

        account, password = self._credentials()
        if not account or not password:
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "text": "还没配置账号密码。到插件配置里填上 mr.crabpt.vip 的登录账号，保存后点「重新登录」。",
                    },
                }
            ]

        content: list[dict] = [self._action_bar(), self._overview_card()]
        if self._last_error:
            content.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "error",
                        "variant": "tonal",
                        "class": "mb-3",
                        "title": "最近一次操作失败",
                        "text": self._last_error,
                    },
                }
            )
        content.append(self._draws_card())
        content.append(self._runs_card())
        return content

    # ---------------- 仪表板 ----------------

    def get_dashboard_meta(self) -> Optional[list[dict[str, str]]]:
        if not self._enabled or not _to_bool(self._config.get("dashboard"), True):
            return []
        return [{"key": "crabptdaily", "name": "蟹黄堡每日任务"}]

    def get_dashboard(
        self, key: str = "", **kwargs: Any
    ) -> Optional[tuple[dict[str, Any], dict[str, Any], Optional[list[dict]]]]:
        if not self._enabled or not _to_bool(self._config.get("dashboard"), True):
            return None

        cols = {"cols": 12, "md": 6}
        attrs = {"refresh": 600, "title": "蟹黄堡每日任务"}

        if not self._credentials()[0]:
            return cols, attrs, [
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "variant": "tonal", "text": "未配置账号，请到插件配置里填写"},
                }
            ]

        snapshot = self._snapshot()
        checkin = snapshot.get("checkin") or {}
        packet = snapshot.get("packet") or {}
        lottery = snapshot.get("lottery") or {}

        metrics = [
            self._metric("积分", str(snapshot.get("points") or 0), "mdi-coin", 6, 3),
            self._metric(
                "签到",
                "已签" if checkin.get("checked") else "未签",
                "mdi-calendar-check",
                6,
                3,
            ),
            self._metric(
                "红包",
                f"+{packet.get('amount')}" if packet.get("amount") else "未领",
                "mdi-gift",
                6,
                3,
            ),
            self._metric(
                "抽奖",
                f"{lottery.get('draws') or 0} 次",
                "mdi-dice-multiple",
                6,
                3,
            ),
        ]

        summary_lines = []
        if (lottery.get("tally") or {}):
            summary_lines.append(
                "今日战果：" + "、".join(f"{k}×{v}" for k, v in lottery["tally"].items())
            )
        if snapshot.get("status_at"):
            summary_lines.append(f"更新于 {snapshot['status_at']}")
        if not summary_lines:
            summary_lines.append("还没有今日数据，点插件详情页的「执行全部」")

        return cols, attrs, [
            {
                "component": "VRow",
                "content": metrics,
            },
            {
                "component": "VCard",
                "props": {"variant": "tonal"},
                "content": [
                    {
                        "component": "VCardText",
                        "props": {"class": "text-body-2", "style": "white-space: pre-line"},
                        "text": "\n".join(summary_lines),
                    }
                ],
            },
        ]

    def _metric(self, title: str, value: str, icon: str, cols: int, md: int) -> dict:
        return {
            "component": "VCol",
            "props": {"cols": cols, "md": md},
            "content": [
                {
                    "component": "VCard",
                    "props": {"variant": "tonal", "class": "mb-3"},
                    "content": [
                        {
                            "component": "VCardText",
                            "props": {"class": "d-flex align-center ga-2"},
                            "content": [
                                {"component": "VIcon", "props": {"icon": icon, "size": "small"}},
                                {
                                    "component": "div",
                                    "content": [
                                        {
                                            "component": "div",
                                            "props": {"class": "text-caption text-medium-emphasis"},
                                            "text": title,
                                        },
                                        {"component": "div", "props": {"class": "text-h6"}, "text": value},
                                    ],
                                },
                            ],
                        }
                    ],
                }
            ],
        }
