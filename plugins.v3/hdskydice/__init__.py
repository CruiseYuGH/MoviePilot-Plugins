"""HDSky 掷骰子插件（MoviePilot V3）。

把自建面板 https://homev6.cruiseyu.top:28770 的能力搬进 MoviePilot：

- 跟随 `forumid=71` 的掷骰子轮次，到点自动抓开奖结果
- 开奖流水、位置点数分布、形态分布与当前盘面统计
- 首页仪表板卡片 + 插件详情页
- 手动下注与自动下注队列（固定 / 递增 / 倍注，命中即停）
- 收益结算（按赔率互斥结算，区分实盘与模拟）
- 开奖结果消息推送

默认只跑模拟模式，实盘需要在配置里显式打开。
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from app.schemas.types import EventType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

try:  # 宿主统一响应模型
    from app import schemas as _host_schemas
except Exception:  # noqa: BLE001 - 单测等无宿主环境下退回普通字典
    _host_schemas = None

# get_page() 里的按钮由宿主 PageRender 发起请求，它严格校验
# success / message / data 三字段 envelope；多一个字段、少一个字段都算无效响应。
API_RESPONSE = getattr(_host_schemas, "Response", None) if _host_schemas else None
API_RESPONSE_MODEL = API_RESPONSE if API_RESPONSE is not None else dict

from . import analytics
from .client import OPTIONS, TIME_FMT, HdskyClient, Topic, parse_draw_time
from .engine import BetQueue, Monitor, place_bet
from .store import Store

# ---------------- 配置 ----------------

CONFIG_DEFAULTS: dict[str, Any] = {
    # 基础
    "enabled": False,
    "dashboard": True,
    "notify": True,
    "live_trading": False,
    # 站点凭证
    "use_site": True,
    "site_id": "",
    # 连接
    "cookie": "",
    "proxy": "",
    # 抓取
    "poll_seconds": 30,
    "draw_delay_seconds": 30,
    "probe_next_topic": True,
    # 展示
    "stat_window": 50,
    # 队列参数（详情页按钮按这里的配置启动）
    "bet_options": "大:1000",
    "bet_rounds": 3,
    "bet_mode": "fixed",
    "bet_increment": 0,
    "bet_multiplier": 2,
    "bet_interval_seconds": 30,
    "bet_stop_on_win": True,
    # 赔率（含本金）
    "odds_big_small": 2,
    "odds_straight": 5,
    "odds_leopard": 10,
    # 数据
    "seed_file": "hdsky_draws_raw.jsonl",
}

# 历史数据文件的常见命名，自动扫描时按顺序尝试
SEED_NAMES: tuple[str, ...] = (
    "hdsky_draws_raw.jsonl",
    "hdsky_draws.jsonl",
    "draws_raw.jsonl",
    "draws.jsonl",
)

MODE_ITEMS = [
    {"title": "固定", "value": analytics.MODE_FIXED},
    {"title": "递增", "value": analytics.MODE_STEP},
    {"title": "倍注", "value": analytics.MODE_MULTIPLY},
]

LEVEL_TEXT = {"info": "信息", "warn": "警告", "error": "错误"}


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


def _to_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return default
    return round(max(low, min(high, number)), 4)


def _num(value: Any) -> str:
    """整数加千分位，浮点保留两位。"""
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return "-"
    if number == int(number):
        return f"{int(number):,}"
    return f"{number:,.2f}"


def _pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return "-"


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


class HdskyDice(_PluginBase):
    """HDSky 掷骰子：抓开奖、做统计、按策略自动下注。"""

    plugin_name = "HDSky 掷骰子"
    plugin_desc = (
        "跟随 HDSky 掷骰子轮次自动抓开奖结果，统计位置点数与形态分布，"
        "支持固定/递增/倍注的自动下注队列与收益结算。默认模拟模式。"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.1.1"
    plugin_label = "站点,下注,统计"
    plugin_author = "CruiseYu"
    author_url = "https://github.com/CruiseYuGH"
    plugin_config_prefix = "hdskydice_"
    plugin_order = 21
    auth_level = 1

    _enabled: bool = False
    _config: dict[str, Any] = {}
    _store: Optional[Store] = None
    _monitor: Optional[Monitor] = None
    _queue: Optional[BetQueue] = None
    _engine_config: dict[str, Any] = {}
    # 本次运行使用的 Cookie / UA / 代理 / 站点地址
    _auth: dict[str, Any] = {}
    # 最近一次历史数据导入的结果，详情页据此显示文件来源
    _seed_report: dict[str, Any] = {}

    # ---------------- 生命周期 ----------------

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """读取配置，按需重建数据层与两个后台线程。"""
        self.stop_service()

        self._config = dict(CONFIG_DEFAULTS)
        if config:
            for key in CONFIG_DEFAULTS:
                if key in config:
                    self._config[key] = config[key]
        self._enabled = _to_bool(self._config.get("enabled"), False)

        self._store = Store(self.get_data_path())
        self._seed_report = {}
        self._import_seed()

        # 凭证优先从站点管理读取，取不到才用手动配置的 Cookie
        self._auth = self._resolve_auth()

        # 引擎侧只关心运行期参数，表单里的展示项不传
        self._engine_config = {
            "cookie": self._auth.get("cookie") or "",
            "proxy": self._auth.get("proxy") or "",
            "ua": self._auth.get("ua") or "",
            "base_url": self._auth.get("base_url") or "",
            "poll_seconds": _to_int(self._config.get("poll_seconds"), 30, 10, 600),
            "draw_delay_seconds": _to_int(self._config.get("draw_delay_seconds"), 30, 0, 600),
            "bet_interval_seconds": _to_int(self._config.get("bet_interval_seconds"), 30, 5, 600),
            "probe_next_topic": _to_bool(self._config.get("probe_next_topic"), True),
            "notify": _to_bool(self._config.get("notify"), True),
            "live_trading": _to_bool(self._config.get("live_trading"), False),
        }

        if not self._enabled:
            logger.info("HDSky 掷骰子：插件未启用")
            return

        self._monitor = Monitor(self._store, self._engine_config, self._notify)
        self._queue = BetQueue(self._store, self._monitor)
        self._monitor.start()
        self._queue.start()
        logger.info(
            f"HDSky 掷骰子：已启动（轮询 {self._engine_config['poll_seconds']}s，"
            f"{'实盘' if self._engine_config['live_trading'] else '模拟'}模式，"
            f"凭证来源 {self._auth.get('source')}，"
            f"代理{'开' if self._engine_config['proxy'] else '关'}，"
            f"库内 {self._store.count_draws()} 期）"
        )

    def get_state(self) -> bool:
        """返回插件是否启用。"""
        return bool(self._enabled)

    def stop_service(self) -> None:
        """释放两个后台线程与 HTTP 连接，可重复调用。"""
        for worker in (self._queue, self._monitor):
            if worker is not None:
                try:
                    worker.stop()
                    worker.join(timeout=5)
                except Exception as error:  # noqa: BLE001 - 停不下来也要继续往下走
                    logger.warning(f"HDSky 掷骰子：停止线程失败 {error}")
        self._queue = None
        self._monitor = None

    # ---------------- 站点凭证 ----------------

    @staticmethod
    def _list_sites() -> list[Any]:
        """读取站点管理里的站点列表；宿主接口不可用时返回空列表。"""
        try:
            from app.db.oper.site import SiteOper

            return list(SiteOper().list_order_by_pri())
        except Exception as error:  # noqa: BLE001 - 读不到站点不该让插件起不来
            logger.debug(f"HDSky 掷骰子：读取站点列表失败 {error}")
            return []

    @staticmethod
    def _is_hdsky_site(site: Any) -> bool:
        """按域名、地址或名称判断是不是天空站。"""
        domain = str(getattr(site, "domain", "") or "").lower()
        url = str(getattr(site, "url", "") or "").lower()
        name = str(getattr(site, "name", "") or "")
        return "hdsky" in domain or "hdsky" in url or "天空" in name or "hdsky" in name.lower()

    def _pick_site(self) -> Optional[Any]:
        """按配置选站点：指定了 ID 就用它，否则自动匹配天空。"""
        sites = self._list_sites()
        if not sites:
            return None

        raw_id = str(self._config.get("site_id") or "").strip()
        if raw_id:
            wanted = _to_int(raw_id, 0, 0, 10**9)
            for site in sites:
                if _to_int(getattr(site, "id", 0), 0, 0, 10**9) == wanted:
                    return site
            logger.warning(f"HDSky 掷骰子：配置的站点 #{wanted} 不存在，改为自动匹配天空")

        for site in sites:
            if self._is_hdsky_site(site):
                return site
        return None

    @staticmethod
    def _host_proxy() -> str:
        """宿主的系统代理地址，站点勾了「使用代理」时用它。"""
        try:
            from app.sdk.config import settings

            proxy = getattr(settings, "PROXY", None)
        except Exception:  # noqa: BLE001 - 宿主配置结构变化时按无代理处理
            return ""
        if isinstance(proxy, dict):
            return str(proxy.get("https") or proxy.get("http") or "")
        return str(proxy or "")

    def _resolve_auth(self) -> dict[str, Any]:
        """解析本次运行使用的 Cookie / UA / 代理 / 站点地址。

        优先用站点管理里的天空站（Cookie、UA、代理、域名都从那里来），
        站点没配 Cookie 或读取失败时回退到插件里手动填的 Cookie。
        """
        manual_cookie = str(self._config.get("cookie") or "").strip()
        manual_proxy = str(self._config.get("proxy") or "").strip()
        auth: dict[str, Any] = {
            "cookie": manual_cookie,
            "ua": "",
            "proxy": manual_proxy,
            "base_url": "",
            "source": "手动配置",
            "site_name": "",
            "site_id": None,
            "note": "",
        }
        if not _to_bool(self._config.get("use_site"), True):
            return auth

        site = self._pick_site()
        if site is None:
            auth["note"] = "站点管理里没有匹配到天空（HDSky），已回退到手动配置的 Cookie"
            return auth

        name = str(getattr(site, "name", "") or "").strip()
        domain = str(getattr(site, "domain", "") or "").strip()
        url = str(getattr(site, "url", "") or "").strip()
        auth["site_name"] = name
        auth["site_id"] = getattr(site, "id", None)
        auth["source"] = f"站点管理「{name}」" if name else "站点管理"
        auth["ua"] = str(getattr(site, "ua", "") or "").strip()
        auth["base_url"] = (url or (f"https://{domain}" if domain else "")).rstrip("/")

        cookie = str(getattr(site, "cookie", "") or "").strip()
        if cookie:
            auth["cookie"] = cookie
        elif manual_cookie:
            auth["note"] = f"站点「{name}」未配置 Cookie，已回退到手动配置的 Cookie"
        else:
            auth["note"] = f"站点「{name}」未配置 Cookie，请先到站点管理更新"

        # 站点勾了代理就用宿主系统代理；没勾则尊重插件里手动填的代理
        if bool(getattr(site, "proxy", False)):
            auth["proxy"] = self._host_proxy() or manual_proxy
        else:
            auth["proxy"] = manual_proxy
        return auth

    def _refresh_auth(self) -> None:
        """重新读取站点凭证：站点管理里更新了 Cookie，点刷新即可生效，不用重载插件。"""
        self._auth = self._resolve_auth()
        if self._engine_config:
            self._engine_config["cookie"] = self._auth.get("cookie") or ""
            self._engine_config["ua"] = self._auth.get("ua") or ""
            self._engine_config["proxy"] = self._auth.get("proxy") or ""
            self._engine_config["base_url"] = self._auth.get("base_url") or ""

    def _auth_info(self) -> dict[str, Any]:
        """给页面和 API 用的凭证摘要，不返回 Cookie 本身。"""
        auth = self._auth or {}
        ua = str(auth.get("ua") or "")
        return {
            "source": auth.get("source") or "手动配置",
            "site_name": auth.get("site_name") or "",
            "has_cookie": bool(str(auth.get("cookie") or "").strip()),
            "ua": (ua[:48] + "…") if len(ua) > 48 else ua,
            "ua_custom": bool(ua),
            "proxy": bool(auth.get("proxy")),
            "base_url": auth.get("base_url") or "",
            "note": auth.get("note") or "",
        }

    def _site_items(self) -> list[dict[str, Any]]:
        """配置页的站点下拉项，天空排在前面。"""
        entries: list[tuple[bool, str, Any]] = []
        for site in self._list_sites():
            site_id = getattr(site, "id", None)
            if site_id is None:
                continue
            name = str(getattr(site, "name", "") or "").strip() or str(site_id)
            domain = str(getattr(site, "domain", "") or "").strip()
            title = f"{name}（{domain}）" if domain else name
            entries.append((not self._is_hdsky_site(site), title, site_id))
        entries.sort(key=lambda item: (item[0], item[1]))
        return [{"title": title, "value": site_id} for _, title, site_id in entries]

    # ---------------- 数据 ----------------

    def _seed_candidates(self) -> list[Path]:
        """按优先级列出历史数据的候选路径。

        配置里填绝对路径时优先用它；否则在插件数据目录、`seed/` 子目录、同级小写插件目录
        以及面板原始目录下按常见文件名依次尝试，避免用户把文件放错一层就导不进来。
        """
        data = Path(self.get_data_path())
        configured = str(self._config.get("seed_file") or "").strip()
        names = [configured] if configured else []
        names += [name for name in SEED_NAMES if name not in names]

        candidates: list[Path] = []
        if configured:
            raw = Path(configured).expanduser()
            candidates.append(raw if raw.is_absolute() else data / raw)

        directories = [
            data,
            data / "seed",
            data / "hdsky-dashboard" / "seed",
            data.parent / "hdskydice",
            data.parent / "hdskydice" / "seed",
            data.parent / "hdsky-dashboard" / "seed",
        ]
        for directory in directories:
            for name in names:
                candidates.append(directory / name)

        ordered: list[Path] = []
        seen: set[str] = set()
        for path in candidates:
            key = str(path)
            if key not in seen:
                seen.add(key)
                ordered.append(path)
        return ordered

    def _search_roots(self) -> list[Path]:
        """递归搜索的根目录：只看插件自己的数据目录和名字带 hdsky 的同级目录。

        不扫同级全部目录，避免误认其它插件的同名文件。
        """
        data = Path(self.get_data_path())
        roots = [data]
        try:
            for child in data.parent.iterdir():
                if child.is_dir() and child != data and "hdsky" in child.name.lower():
                    roots.append(child)
        except OSError:
            pass
        return roots

    def _search_seed(self) -> Optional[Path]:
        """先在候选路径里找，再在相关目录里做有限深度搜索。"""
        for path in self._seed_candidates():
            if path.is_file():
                return path

        for root in self._search_roots():
            if not root.is_dir():
                continue
            for name in SEED_NAMES:
                try:
                    for hit in root.rglob(name):
                        if hit.is_file():
                            return hit
                except OSError:
                    continue
        return None

    def _import_seed(self, path: Optional[str] = None, force: bool = False) -> dict[str, Any]:
        """导入历史开奖 jsonl：默认只在空库时自动导入，手动导入可指定路径或强制重扫。"""
        store = self._store
        if store is None:
            return {"ok": False, "message": "插件未初始化完成", "imported": 0, "total": 0}
        if store.count_draws() > 0 and not force and not path:
            return {
                "ok": False,
                "message": f"库内已有 {store.count_draws()} 期，无需重复导入",
                "imported": 0,
                "total": store.count_draws(),
            }

        if path:
            target: Optional[Path] = Path(str(path)).expanduser()
            if target is not None and not target.is_absolute():
                target = Path(self.get_data_path()) / target
        else:
            target = self._search_seed()

        if target is None or not target.is_file():
            expected = Path(self.get_data_path()) / "hdsky_draws_raw.jsonl"
            self._seed_report = {
                "found": False,
                "expected": str(expected),
                "total": store.count_draws(),
            }
            if path:
                logger.warning(f"HDSky 掷骰子：指定的历史数据文件不存在 {target}")
                return {"ok": False, "message": f"文件不存在：{path}", "imported": 0, "total": store.count_draws()}
            logger.warning(
                f"HDSky 掷骰子：未找到历史数据文件，从空库开始。"
                f"把 hdsky_draws_raw.jsonl 放到 {expected} 后，在详情页点「导入历史数据」即可，"
                f"也可以在配置里把「历史数据文件」填成绝对路径"
            )
            return {
                "ok": False,
                "message": f"未找到历史数据文件，请放到 {expected}",
                "imported": 0,
                "total": store.count_draws(),
            }

        try:
            result = store.import_seed(target)
        except Exception as error:  # noqa: BLE001 - 导入失败不该挡住插件启动
            logger.error(f"HDSky 掷骰子：导入历史数据失败 {error}")
            return {"ok": False, "message": f"导入失败：{error}", "imported": 0, "total": store.count_draws()}

        self._seed_report = {
            "found": True,
            "path": str(target),
            "imported": result.get("imported", 0),
            "skipped": result.get("skipped", 0),
            "total": result.get("total", 0),
        }
        if result.get("ok"):
            store.log("info", f"历史数据 {target.name}：{result.get('message')}")
            logger.info(f"HDSky 掷骰子：已从 {target} 导入，{result.get('message')}")
        else:
            logger.warning(f"HDSky 掷骰子：{result.get('message')}")
        return result

    def _notify(self, title: str, text: str) -> None:
        """开奖推送，失败只记日志。"""
        try:
            self.post_message(title=title, text=text)
        except Exception as error:  # noqa: BLE001
            logger.warning(f"HDSky 掷骰子：消息推送失败 {error}")

    def _snapshot(self) -> dict:
        """当前轮次状态；未启用时给一份空状态，页面据此提示。"""
        if self._monitor is None:
            return {
                "phase": "disabled",
                "phase_text": "插件未启用",
                "topicid": None,
                "title": None,
                "draw_time": None,
                "result": None,
                "pending_open_time": False,
                "next_action_at": None,
                "last_poll_at": None,
                "polls": 0,
                "last_error": None,
                "live_trading": _to_bool(self._config.get("live_trading"), False),
                "running": False,
                "server_time": datetime.now().strftime(TIME_FMT),
                "server_ts": datetime.now().timestamp(),
                "next_action_ts": None,
            }
        return self._monitor.snapshot()

    def _queue_snapshot(self) -> dict:
        if self._queue is None:
            return {
                "status": "idle",
                "status_text": "未开始",
                "rounds_total": 0,
                "rounds_done": 0,
                "interval_seconds": 0,
                "live": False,
                "options": [],
                "items": [],
                "next_due_at": None,
                "mode": analytics.MODE_FIXED,
                "mode_text": "固定",
                "strategy_text": "固定",
                "increment": 0,
                "multiplier": 2,
                "stop_reason": None,
                "stop_reason_text": None,
                "win_kind": None,
                "win_topicid": None,
                "preview": [],
                "budget": 0,
                "stop_on_win": True,
                "start_topicid": None,
                "last_topicid": None,
                "running": False,
            }
        return self._queue.snapshot()

    def _stat_window(self) -> int:
        return _to_int(self._config.get("stat_window"), 50, 1, 10000)

    def _draws(self, limit: int) -> list[dict]:
        return self._store.recent_draws(limit) if self._store else []

    def _profit(self) -> dict:
        if self._store is None:
            return analytics.compute_profit([], self._config)
        return analytics.compute_profit(
            self._store.settled_bets(),
            self._config,
            pending=self._store.pending_bet_count(),
        )

    # ---------------- 远程命令 ----------------

    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        """注册远程命令：查状态、手动下注、停止队列。"""
        return [
            {
                "cmd": "/骰子",
                "event": EventType.PluginAction,
                "desc": "查看当前轮次与最近开奖",
                "category": "站点",
                "data": {"action": "hdskydice_state"},
            },
            {
                "cmd": "/下注",
                "event": EventType.PluginAction,
                "desc": "手动下注，例如 /下注 大 1000",
                "category": "站点",
                "data": {"action": "hdskydice_bet"},
            },
            {
                "cmd": "/停注",
                "event": EventType.PluginAction,
                "desc": "停止自动下注队列",
                "category": "站点",
                "data": {"action": "hdskydice_stop"},
            },
        ]

    @eventmanager.register(EventType.PluginAction)
    def _on_plugin_action(self, event: Event) -> None:
        """响应远程命令。"""
        if not event or not isinstance(event.event_data, dict):
            return
        action = str(event.event_data.get("action") or "")
        if not action.startswith("hdskydice_"):
            return
        if not self._enabled:
            self._reply(event, "HDSky 掷骰子", "插件未启用")
            return

        arg = str(event.event_data.get("arg_str") or "").strip()
        if action == "hdskydice_state":
            self._reply(event, "HDSky 掷骰子", self._state_text())
        elif action == "hdskydice_bet":
            self._reply(event, "HDSky 下注", self._command_bet(arg))
        elif action == "hdskydice_stop":
            if self._queue is None:
                self._reply(event, "HDSky 队列", "队列未运行")
                return
            self._queue.stop_task()
            self._reply(event, "HDSky 队列", "已停止，未发送的条目已取消")

    def _reply(self, event: Event, title: str, text: str) -> None:
        try:
            self.post_message(
                channel=event.event_data.get("channel"),
                title=title,
                text=text,
                userid=event.event_data.get("user"),
            )
        except Exception as error:  # noqa: BLE001
            logger.warning(f"HDSky 掷骰子：回复命令失败 {error}")

    def _command_bet(self, arg: str) -> str:
        """`/下注 大 1000` 形式的即时下注。"""
        parts = arg.replace(",", " ").split()
        if len(parts) < 2:
            return "用法：/下注 大 1000（选项：大 / 小 / 顺子 / 豹子）"
        option, amount = parts[0], parts[1]
        result = self._place_manual_bet(option, amount, confirm=True)
        return str(result.get("message") or "")

    def _state_text(self) -> str:
        snapshot = self._snapshot()
        lines = [f"状态：{snapshot.get('phase_text')}"]
        if snapshot.get("topicid"):
            lines.append(f"轮次：#{snapshot.get('topicid')}")
            lines.append(f"开奖时间：{snapshot.get('draw_time') or '待定'}")
        result = snapshot.get("result")
        if result:
            lines.append(f"最近开奖：{result.get('kind')} {','.join(str(v) for v in result.get('dice') or [])}")
        latest = self._draws(6)
        if latest:
            lines.append("近 6 期：" + "｜".join(
                f"{row['kind']} {','.join(str(v) for v in row['dice'])}" for row in latest
            ))
        return "\n".join(lines)

    # ---------------- API ----------------

    def get_api(self) -> list[dict[str, Any]]:
        """详情页按钮与外部调用都走这里。"""
        return [
            {
                "path": "/state",
                "endpoint": self.api_state,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "当前轮次、统计与队列状态",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/history",
                "endpoint": self.api_history,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "最近开奖流水",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/refresh",
                "endpoint": self.api_refresh,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "立即抓取一次",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/check_cookie",
                "endpoint": self.api_check_cookie,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "检测 Cookie 登录态",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/bet",
                "endpoint": self.api_bet,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "手动下注",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/queue_start",
                "endpoint": self.api_queue_start,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "按配置启动下注队列",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/queue_stop",
                "endpoint": self.api_queue_stop,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "停止队列",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/queue_resume",
                "endpoint": self.api_queue_resume,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "继续队列",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/import_seed",
                "endpoint": self.api_import_seed,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "导入历史开奖 jsonl（可指定路径，留空自动扫描）",
                "response_model": API_RESPONSE_MODEL,
            },
            {
                "path": "/queue_finish",
                "endpoint": self.api_queue_finish,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "结束队列",
                "response_model": API_RESPONSE_MODEL,
            },
        ]

    def api_state(self) -> Any:
        """轮次、队列、统计、收益、历史数据与凭证来源，全部放在 data 里。"""
        window = self._stat_window()
        draws = self._draws(max(window, 500))
        data = {
            "round": self._snapshot(),
            "queue": self._queue_snapshot(),
            "stats": analytics.compute_stats(draws, window, self._store.count_draws() if self._store else 0),
            "profit": self._profit(),
            "options": list(OPTIONS),
            "seed": self._seed_info(),
            "auth": self._auth_info(),
        }
        return _envelope(True, "", data)

    def _seed_info(self) -> dict:
        """历史数据状态：已导入就用实际路径，否则给出应当放进来的路径。"""
        report = dict(self._seed_report or {})
        expected = str(Path(self.get_data_path()) / "hdsky_draws_raw.jsonl")
        report.setdefault("expected", expected)
        report.setdefault("found", bool(report.get("path")))
        report["total"] = self._store.count_draws() if self._store else 0
        return report

    def api_import_seed(self, path: str = "", force: bool = True) -> Any:
        """导入历史开奖 jsonl：不传 path 时自动扫描候选位置，已导入过的按期号合并去重。"""
        result = self._import_seed(path=path or None, force=force)
        return _envelope(
            bool(result.get("ok")),
            str(result.get("message") or ""),
            {
                "imported": result.get("imported", 0),
                "total": result.get("total", 0),
                "seed": self._seed_info(),
            },
        )

    def api_history(self, limit: int = 50) -> Any:
        rows = self._draws(max(1, min(500, limit)))
        return _envelope(True, "", {"history": rows})

    def api_refresh(self) -> Any:
        if self._monitor is None:
            return _envelope(False, "插件未启用")
        # 站点管理里的 Cookie 更新后，点刷新即重新读取
        self._refresh_auth()
        self._monitor.trigger()
        return _envelope(
            True,
            "已触发刷新，稍后重新打开页面查看",
            {"auth": self._auth_info(), "round": self._snapshot()},
        )

    def api_check_cookie(self) -> Any:
        if self._monitor is None:
            return _envelope(False, "插件未启用")
        self._refresh_auth()
        client: HdskyClient = self._monitor.client_for()
        result = client.check_login()
        message = str(result.get("message") or "")
        auth = self._auth_info()
        if not result.get("ok") and auth.get("site_name"):
            message = f"{message}；请到站点管理更新「{auth.get('site_name')}」的 Cookie"
        if self._store is not None:
            self._store.log("info" if result.get("ok") else "error", f"Cookie 检测：{message}")
        return _envelope(bool(result.get("ok")), message, {"auth": auth, "ok": bool(result.get("ok"))})

    def api_bet(self, option: str = "", amount: str = "") -> Any:
        result = self._place_manual_bet(option, amount)
        return _envelope(
            bool(result.get("success")),
            str(result.get("message") or ""),
            {"status": result.get("status"), "auth": self._auth_info()},
        )

    def _place_manual_bet(self, option: str, amount: str, confirm: bool = False) -> dict:
        """手动下注统一入口；实盘需要 confirm。"""
        if self._monitor is None or self._store is None:
            return {"success": False, "message": "插件未启用"}
        option = (option or "").strip()
        amount = (amount or "").strip()
        if option not in OPTIONS:
            return {"success": False, "message": f"选项必须是 {', '.join(OPTIONS)}"}

        snapshot = self._snapshot()
        topicid = snapshot.get("topicid")
        if not topicid:
            return {"success": False, "message": "当前没有可下注的轮次"}
        if snapshot.get("result"):
            return {"success": False, "message": "本轮已开奖，请等下一轮"}

        live = _to_bool(self._config.get("live_trading"), False)
        if live and not confirm:
            return {"success": False, "message": "实盘模式需要确认（命令里直接下发即视为确认）"}

        topic = Topic(topicid=int(topicid), title=snapshot.get("title") or "")
        topic.draw_time = parse_draw_time(snapshot.get("draw_time"))
        client = self._monitor.client_for()
        result = place_bet(self._store, client, topic, option, amount, live)
        return {
            "success": bool(result.get("ok")),
            "message": str(result.get("message") or ""),
            "status": result.get("status"),
        }

    def api_queue_start(self) -> Any:
        if self._queue is None:
            return _envelope(False, "插件未启用")
        try:
            options = self._parse_options(str(self._config.get("bet_options") or ""))
            snapshot = self._queue.start_task(
                options=options,
                rounds=_to_int(self._config.get("bet_rounds"), 3, 1, 200),
                interval=_to_int(self._config.get("bet_interval_seconds"), 30, 5, 600),
                live=_to_bool(self._config.get("live_trading"), False),
                mode=str(self._config.get("bet_mode") or analytics.MODE_FIXED),
                increment=_to_int(self._config.get("bet_increment"), 0, 0, analytics.INCREMENT_MAX),
                multiplier=_to_float(self._config.get("bet_multiplier"), 2.0, 1.01, analytics.MULTIPLIER_MAX),
                stop_on_win=_to_bool(self._config.get("bet_stop_on_win"), True),
            )
        except Exception as error:  # noqa: BLE001 - 参数问题统一回显
            return _envelope(False, str(error))

        return _envelope(
            True,
            (
                f"已启动：{snapshot['strategy_text']} · {snapshot['rounds_total']} 轮 · "
                f"{len(snapshot['options'])} 条/轮 · {'实盘' if snapshot['live'] else '模拟'}"
            ),
            {"queue": snapshot},
        )

    def api_queue_stop(self) -> Any:
        if self._queue is None:
            return _envelope(False, "插件未启用")
        self._queue.stop_task()
        return _envelope(True, "已停止，未发送的条目已取消", {"queue": self._queue_snapshot()})

    def api_queue_resume(self) -> Any:
        if self._queue is None:
            return _envelope(False, "插件未启用")
        try:
            self._queue.resume_task()
        except Exception as error:  # noqa: BLE001
            return _envelope(False, str(error))
        return _envelope(True, "已继续", {"queue": self._queue_snapshot()})

    def api_queue_finish(self) -> Any:
        if self._queue is None:
            return _envelope(False, "插件未启用")
        self._queue.reset_task()
        return _envelope(True, "已结束当前任务", {"queue": self._queue_snapshot()})

    @staticmethod
    def _parse_options(text: str) -> list[dict]:
        """把 `大:1000,小:500` 这类写法解析成选项列表。"""
        cleaned: list[dict] = []
        for chunk in text.replace("，", ",").replace("\n", ",").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            for separator in (":", "：", "=", " "):
                if separator in chunk:
                    option, _, amount = chunk.partition(separator)
                    break
            else:
                raise ValueError(f"无法解析下注项：{chunk}（写法示例 大:1000）")
            option = option.strip()
            amount = amount.strip()
            if option not in OPTIONS:
                raise ValueError(f"不支持的选项：{option}")
            cleaned.append({"option": option, "amount": amount})
        if not cleaned:
            raise ValueError("请先在下注配置里填写下注项，例如 大:1000")
        return cleaned

    # ---------------- 配置页面 ----------------

    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        """返回配置表单与默认值。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            self._switch("enabled", "启用插件", 12, 3),
                            self._switch("dashboard", "显示首页仪表板", 12, 3),
                            self._switch("notify", "开奖结果推送", 12, 3),
                            self._switch("live_trading", "实盘下注", 12, 3),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._switch("use_site", "从站点管理读取凭证", 12, 4),
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "site_id",
                                            "label": "站点",
                                            "items": self._site_items(),
                                            "clearable": True,
                                            "hint": "留空自动匹配天空（HDSky），Cookie / UA / 代理都从站点管理读",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                            self._text("proxy", "手动代理", "如 http://192.168.7.151:7890；站点勾了代理则用宿主代理", 12, 4),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "cookie",
                                            "label": "手动 Cookie（回退用）",
                                            "rows": 3,
                                            "placeholder": "粘贴浏览器里 hdsky.me 的完整 Cookie",
                                            "hint": "仅当关闭「从站点管理读取凭证」，或站点管理里天空没配 Cookie 时才用这里。",
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._text("poll_seconds", "轮询间隔(秒)", "10-600，默认 30", 12, 4),
                            self._text("draw_delay_seconds", "开奖后延迟(秒)", "到点后等多久再抓结果，默认 30", 12, 4),
                            self._text("stat_window", "统计期数", "1-10000，默认 50", 12, 4),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._text("seed_file", "历史数据文件", "插件数据目录下的文件名，也可填绝对路径", 12, 6),
                            self._switch("probe_next_topic", "探测下一轮", 12, 6),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._text("bet_options", "下注项", "大:1000,小:500，可多选", 12, 4),
                            self._text("bet_rounds", "连续轮数", "1-200", 12, 2),
                            self._text("bet_interval_seconds", "多条间隔(秒)", "5-600", 12, 2),
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 2},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "bet_mode",
                                            "label": "投注方式",
                                            "items": MODE_ITEMS,
                                        },
                                    }
                                ],
                            },
                            self._switch("bet_stop_on_win", "命中即停", 12, 2),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._text("bet_increment", "递增值", "递增模式每轮加多少", 12, 4),
                            self._text("bet_multiplier", "倍率", "倍注模式每轮乘多少", 12, 4),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            self._text("odds_big_small", "大小赔率", "返还倍数，含本金", 12, 4),
                            self._text("odds_straight", "顺子赔率", "含本金", 12, 4),
                            self._text("odds_leopard", "豹子赔率", "含本金", 12, 4),
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "warning",
                                            "variant": "tonal",
                                            "text": (
                                                "默认从「站点管理」读取天空的 Cookie、UA 和代理，站点里更新 Cookie 后插件下次加载即可生效。"
                                                "实盘下注会真的在论坛回帖消耗积分，请先用模拟模式跑几轮确认格式正确。"
                                                "轮询间隔不要低于 10 秒，容易触发论坛限制。"
                                                "下注项、轮数、方式在这里配置好，"
                                                "然后到插件详情页点「启动队列」。"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ], dict(CONFIG_DEFAULTS)

    def _switch(self, model: str, label: str, cols: int, md: int) -> dict:
        return {
            "component": "VCol",
            "props": {"cols": cols, "md": md},
            "content": [
                {"component": "VSwitch", "props": {"model": model, "label": label}}
            ],
        }

    def _text(self, model: str, label: str, hint: str, cols: int, md: int) -> dict:
        return {
            "component": "VCol",
            "props": {"cols": cols, "md": md},
            "content": [
                {
                    "component": "VTextField",
                    "props": {
                        "model": model,
                        "label": label,
                        "hint": hint,
                        "persistentHint": True,
                    },
                }
            ],
        }

    # ---------------- 详情页 ----------------

    def get_page(self) -> Optional[list[dict]]:
        """插件详情页：轮次、统计、队列、收益、流水。"""
        if not self._enabled:
            return [
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "variant": "tonal", "text": "插件未启用，请先在配置中启用。"},
                }
            ]

        if not str((self._auth or {}).get("cookie") or "").strip():
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "text": "还没拿到 Cookie。推荐到「站点管理」里给天空配好 Cookie，插件会自动读取它的 Cookie、UA 和代理；"
                        "也可以关掉「从站点管理读取」后在这里手动粘贴。历史数据可以先在下面导入，不影响。",
                    },
                },
                self._data_card(),
            ]

        content: list[dict] = [self._action_bar(), self._round_card()]

        auth_note = str((self._auth or {}).get("note") or "")
        if auth_note:
            content.append(
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "variant": "tonal", "text": auth_note, "class": "mb-3"},
                }
            )

        snapshot = self._snapshot()
        if snapshot.get("last_error"):
            content.append(
                {
                    "component": "VAlert",
                    "props": {
                        "type": "error",
                        "variant": "tonal",
                        "title": "最近一次抓取失败",
                        "text": str(snapshot.get("last_error")),
                        "class": "mb-3",
                    },
                }
            )

        content.append(self._summary_row())
        content.append(self._data_card())
        content.append(self._kind_chart())
        content.append(self._position_table())
        content.append(self._market_card())
        content.append(self._queue_card())
        content.append(self._profit_card())
        content.append(self._history_table())
        content.append(self._bet_table())
        content.append(self._event_list())
        return content

    def _action_bar(self) -> dict:
        """详情页顶部的操作按钮，点击直接调插件 API。"""
        buttons = [
            ("立即刷新", "primary", "plugin/HdskyDice/refresh", "get"),
            ("检测 Cookie", "info", "plugin/HdskyDice/check_cookie", "get"),
            ("导入历史数据", "secondary", "plugin/HdskyDice/import_seed", "post"),
            ("启动队列", "success", "plugin/HdskyDice/queue_start", "post"),
            ("停止", "warning", "plugin/HdskyDice/queue_stop", "get"),
            ("继续", "secondary", "plugin/HdskyDice/queue_resume", "get"),
            ("结束", "error", "plugin/HdskyDice/queue_finish", "get"),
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

    def _round_card(self) -> dict:
        snapshot = self._snapshot()
        result = snapshot.get("result")
        if result:
            headline = f"{result.get('kind')} {' · '.join(str(v) for v in result.get('dice') or [])}"
            color = "success"
        elif snapshot.get("topicid"):
            headline = snapshot.get("draw_time") or "开奖时间待定"
            color = "info"
        else:
            headline = "等待新一轮"
            color = "secondary"

        auth = self._auth_info()
        details = [
            f"状态：{snapshot.get('phase_text')}",
            f"轮次：{('#' + str(snapshot.get('topicid'))) if snapshot.get('topicid') else '-'}",
            f"剩余：{self._countdown_text(snapshot)}",
            f"上次抓取：{snapshot.get('last_poll_at') or '-'}",
            f"凭证：{auth.get('source') or '手动配置'}",
            f"代理：{'开' if auth.get('proxy') else '关'}",
            f"模式：{'实盘' if snapshot.get('live_trading') else '模拟'}",
        ]
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "color": color, "class": "mb-3"},
            "content": [
                {"component": "VCardTitle", "text": f"本 轮 · {headline}"},
                {
                    "component": "VCardText",
                    "props": {"class": "text-body-2"},
                    "text": "　".join(details),
                },
            ],
        }

    @staticmethod
    def _countdown_text(snapshot: dict) -> str:
        draw_time = parse_draw_time(snapshot.get("draw_time"))
        if draw_time is None:
            return "未公布开奖时间"
        if snapshot.get("result"):
            return "已开奖"
        remain = int(draw_time.timestamp() - datetime.now().timestamp())
        if remain <= 0:
            return "已到开奖时间，抓取中"
        minutes, seconds = divmod(remain, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours} 小时 {minutes} 分"
        return f"{minutes} 分 {seconds} 秒"

    def _summary_row(self) -> dict:
        window = self._stat_window()
        draws = self._draws(max(window, 500))
        stats = analytics.compute_stats(draws, window, self._store.count_draws() if self._store else 0)
        kinds = stats.get("kinds") or {}
        cards = [
            self._metric("库内期数", _num(stats.get("total")), "mdi-database", 6, 3),
            self._metric("统计期数", _num(stats.get("window")), "mdi-counter", 6, 3),
            self._metric("大 / 小", f"{_num(kinds.get('大', 0))} / {_num(kinds.get('小', 0))}", "mdi-dice-5", 6, 3),
            self._metric("顺子 / 豹子", f"{_num(kinds.get('顺子', 0))} / {_num(kinds.get('豹子', 0))}", "mdi-dice-d6", 6, 3),
        ]
        return {"component": "VRow", "content": cards}

    def _data_card(self) -> dict:
        """历史数据来源：已导入就显示实际文件，未导入就直接给出该放的位置。"""
        info = self._seed_info()
        total = info.get("total") or 0
        if info.get("path"):
            lines = [
                f"历史数据：已导入 {_num(info.get('imported') or 0)} 期，合并后库内 {_num(total)} 期",
                f"文件：{info.get('path')}",
            ]
            if info.get("skipped"):
                lines.append(f"跳过 {_num(info.get('skipped'))} 行无法解析的记录")
        else:
            lines = [
                f"历史数据：未导入，当前库内 {_num(total)} 期（每轮自动攒）",
                f"把 hdsky_draws_raw.jsonl 放到：{info.get('expected')}",
                "放好后点上方「导入历史数据」，不用重启插件；也可以在配置里把「历史数据文件」填成绝对路径。",
            ]
        return self._card(
            "历史数据",
            [
                {
                    "component": "div",
                    "props": {"class": "text-body-2", "style": "white-space: pre-line"},
                    "text": "\n".join(lines),
                }
            ],
        )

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

    def _kind_chart(self) -> dict:
        window = self._stat_window()
        stats = analytics.compute_stats(self._draws(max(window, 500)), window)
        kinds = stats.get("kinds") or {}
        theory = stats.get("kind_theory") or {}
        count = stats.get("window") or 0
        categories = list(analytics.KINDS)
        series = [
            {"name": "实测", "data": [int(kinds.get(kind, 0)) for kind in categories]},
            {
                "name": "理论",
                "data": [round(theory.get(kind, 0) * count, 1) for kind in categories],
            },
        ]
        options = {
            "chart": {"type": "bar", "toolbar": {"show": False}},
            "plotOptions": {"bar": {"columnWidth": "45%", "borderRadius": 4}},
            "dataLabels": {"enabled": True},
            "xaxis": {"categories": categories},
            "legend": {"show": True},
            "noData": {"text": "暂无数据"},
        }
        return self._card(
            f"形态分布（近 {stats.get('window') or 0} 期）",
            [{"component": "VApexChart", "props": {"height": 280, "options": options, "series": series}}],
        )

    def _position_table(self) -> dict:
        window = self._stat_window()
        stats = analytics.compute_stats(self._draws(max(window, 500)), window)
        positions = stats.get("positions") or []
        headers = ["位置"] + [f"{face} 点" for face in analytics.FACE_VALUES] + ["合计"]
        rows = []
        for index, row in enumerate(positions):
            cells = [{"component": "td", "text": f"{index + 1} 号位"}]
            for face in analytics.FACE_VALUES:
                cells.append({"component": "td", "text": _num(row.get(str(face), 0))})
            cells.append({"component": "td", "text": _num(sum(row.values()))})
            rows.append({"component": "tr", "content": cells})
        return self._card(
            "位置点数分布",
            [
                {
                    "component": "VTable",
                    "props": {"density": "compact", "hover": True},
                    "content": [
                        {
                            "component": "thead",
                            "content": [
                                {"component": "tr", "content": [{"component": "th", "text": h} for h in headers]}
                            ],
                        },
                        {"component": "tbody", "content": rows},
                    ],
                }
            ],
        )

    def _market_card(self) -> dict:
        window = self._stat_window()
        stats = analytics.compute_stats(self._draws(max(window, 500)), window)
        market = stats.get("market") or {}
        streak = market.get("size_streak") or 0
        streak_kind = market.get("size_streak_kind")
        streak_text = f"{streak_kind} 连续 {streak} 期" if streak_kind else "无连续大小"
        lines = [
            f"当前盘面：{streak_text}",
            f"顺子遗漏 {market.get('straight_miss', 0)} 期　豹子遗漏 {market.get('leopard_miss', 0)} 期",
            f"形态实测占比：" + "　".join(
                f"{kind} {_pct((stats.get('kind_rates') or {}).get(kind))}" for kind in analytics.KINDS
            ),
        ]
        return self._card("盘面", [{"component": "div", "props": {"class": "text-body-2", "style": "white-space: pre-line"}, "text": "\n".join(lines)}])

    def _queue_card(self) -> dict:
        queue = self._queue_snapshot()
        lines = [
            f"状态：{queue.get('status_text')}"
            + (f"（{queue.get('stop_reason_text')}）" if queue.get("stop_reason_text") else ""),
            f"轮次：{queue.get('rounds_done')}/{queue.get('rounds_total')}　"
            f"方式：{queue.get('strategy_text')}　间隔：{queue.get('interval_seconds')}s",
            f"模式：{'实盘' if queue.get('live') else '模拟'}　"
            f"满轮最大投入：{_num(queue.get('budget') or 0)}　"
            f"命中即停：{'是' if queue.get('stop_on_win') else '否'}",
        ]
        options = queue.get("options") or []
        if options:
            lines.append("下注项：" + "、".join(f"{item['option']} {item['amount']}" for item in options))
        if queue.get("win_topicid"):
            lines.append(f"最近命中：#{queue.get('win_topicid')} {queue.get('win_kind')}")

        content: list[dict] = [
            {"component": "div", "props": {"class": "text-body-2", "style": "white-space: pre-line"}, "text": "\n".join(lines)}
        ]

        items = queue.get("items") or []
        if items:
            headers = ["轮次", "选项", "金额", "状态", "说明"]
            rows = []
            for item in items[-8:]:
                cells = [
                    {"component": "td", "text": f"#{item.get('topicid')}"},
                    {"component": "td", "text": str(item.get("option"))},
                    {"component": "td", "text": _num(item.get("amount"))},
                    {"component": "td", "text": str(item.get("status"))},
                    {"component": "td", "text": str(item.get("message") or "")},
                ]
                rows.append({"component": "tr", "content": cells})
            content.append(
                {
                    "component": "VTable",
                    "props": {"density": "compact", "class": "mt-2"},
                    "content": [
                        {
                            "component": "thead",
                            "content": [
                                {"component": "tr", "content": [{"component": "th", "text": h} for h in headers]}
                            ],
                        },
                        {"component": "tbody", "content": rows},
                    ],
                }
            )

        return self._card("自动下注队列", content)

    def _profit_card(self) -> dict:
        profit = self._profit()
        totals = profit.get("totals") or {}
        live = profit.get("live") or {}
        dry = profit.get("dry") or {}
        lines = [
            f"合计：{_num(totals.get('bets'))} 注　投入 {_num(totals.get('stake'))}　"
            f"返还 {_num(totals.get('returned'))}　净收益 {_num(totals.get('net'))}",
            f"ROI {_pct(totals.get('roi'))}　命中率 {_pct(totals.get('hit_rate'))}　"
            f"待开奖 {_num(totals.get('pending'))} 注",
            f"实盘：投入 {_num(live.get('stake'))}　净 {_num(live.get('net'))}　ROI {_pct(live.get('roi'))}",
            f"模拟：投入 {_num(dry.get('stake'))}　净 {_num(dry.get('net'))}　ROI {_pct(dry.get('roi'))}",
        ]
        return self._card(
            "收益结算（按配置赔率，含本金）",
            [{"component": "div", "props": {"class": "text-body-2", "style": "white-space: pre-line"}, "text": "\n".join(lines)}],
        )

    def _history_table(self) -> dict:
        draws = self._draws(20)
        headers = ["开奖时间", "轮次", "形态", "点数", "和值"]
        rows = []
        for draw in draws:
            dice = draw.get("dice") or []
            cells = [
                {"component": "td", "text": str(draw.get("draw_time") or "")},
                {"component": "td", "text": f"#{draw.get('topicid')}"},
                {"component": "td", "text": str(draw.get("kind") or "")},
                {"component": "td", "text": " · ".join(str(v) for v in dice)},
                {"component": "td", "text": _num(sum(int(v) for v in dice))},
            ]
            rows.append({"component": "tr", "content": cells})

        if not rows:
            return self._card("最近开奖", [{"component": "div", "props": {"class": "text-caption"}, "text": "暂无记录"}])

        return self._card(
            f"最近开奖（库内共 {_num(self._store.count_draws() if self._store else 0)} 期）",
            [
                {
                    "component": "VTable",
                    "props": {"density": "compact", "hover": True},
                    "content": [
                        {
                            "component": "thead",
                            "content": [
                                {"component": "tr", "content": [{"component": "th", "text": h} for h in headers]}
                            ],
                        },
                        {"component": "tbody", "content": rows},
                    ],
                }
            ],
        )

    def _bet_table(self) -> dict:
        bets = self._store.recent_bets(12) if self._store else []
        if not bets:
            return self._card("下注流水", [{"component": "div", "props": {"class": "text-caption"}, "text": "暂无记录"}])

        headers = ["时间", "轮次", "选项", "金额", "模式", "状态", "说明"]
        rows = []
        for bet in bets:
            cells = [
                {"component": "td", "text": str(bet.get("created_at") or "")},
                {"component": "td", "text": f"#{bet.get('topicid')}"},
                {"component": "td", "text": str(bet.get("option") or "")},
                {"component": "td", "text": _num(bet.get("amount"))},
                {"component": "td", "text": "实盘" if bet.get("mode") == "live" else "模拟"},
                {"component": "td", "text": str(bet.get("status") or "")},
                {"component": "td", "text": str(bet.get("message") or "")},
            ]
            rows.append({"component": "tr", "content": cells})

        return self._card(
            "下注流水",
            [
                {
                    "component": "VTable",
                    "props": {"density": "compact", "hover": True},
                    "content": [
                        {
                            "component": "thead",
                            "content": [
                                {"component": "tr", "content": [{"component": "th", "text": h} for h in headers]}
                            ],
                        },
                        {"component": "tbody", "content": rows},
                    ],
                }
            ],
        )

    def _event_list(self) -> dict:
        events = self._store.recent_events(15) if self._store else []
        if not events:
            return self._card("运行日志", [{"component": "div", "props": {"class": "text-caption"}, "text": "暂无日志"}])
        lines = [
            f"{row.get('ts')}　[{LEVEL_TEXT.get(str(row.get('level')), row.get('level'))}]　{row.get('message')}"
            for row in events
        ]
        return self._card(
            "运行日志",
            [{"component": "div", "props": {"class": "text-caption", "style": "line-height:1.8"}, "text": "\n".join(lines)}],
        )

    def _card(self, title: str, content: list[dict]) -> dict:
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "class": "mb-3"},
            "content": [
                {"component": "VCardTitle", "text": title},
                {"component": "VCardText", "content": content},
            ],
        }

    # ---------------- 仪表板 ----------------

    def get_dashboard_meta(self) -> Optional[list[dict[str, str]]]:
        if not self._enabled or not _to_bool(self._config.get("dashboard"), True):
            return []
        return [{"key": "hdskydice", "name": "HDSky 掷骰子"}]

    def get_dashboard(
        self, key: str = "", **kwargs: Any
    ) -> Optional[tuple[dict[str, Any], dict[str, Any], Optional[list[dict]]]]:
        """首页仪表板：本轮状态 + 收益 + 形态分布 + 位置分布。"""
        if not self._enabled or not _to_bool(self._config.get("dashboard"), True):
            return None

        cols = {"cols": 12, "md": 6}
        attrs = {"refresh": 300, "title": "HDSky 掷骰子"}

        if not str(self._config.get("cookie") or "").strip():
            return cols, attrs, [
                {
                    "component": "VAlert",
                    "props": {"type": "warning", "variant": "tonal", "text": "未配置 Cookie，请到插件配置里填写"},
                }
            ]

        snapshot = self._snapshot()
        result = snapshot.get("result")
        if result:
            headline = f"{result.get('kind')} {' · '.join(str(v) for v in result.get('dice') or [])}"
        elif snapshot.get("topicid"):
            headline = f"#{snapshot.get('topicid')} · {snapshot.get('draw_time') or '待定'}"
        else:
            headline = "等待新一轮"

        window = self._stat_window()
        draws = self._draws(max(window, 200))
        stats = analytics.compute_stats(draws, window)
        kinds = stats.get("kinds") or {}
        count = stats.get("window") or 1
        profit = self._profit()
        totals = profit.get("totals") or {}

        series = [
            {"name": "实测", "data": [int(kinds.get(kind, 0)) for kind in analytics.KINDS]},
            {
                "name": "理论",
                "data": [round((stats.get("kind_theory") or {}).get(kind, 0) * count, 1) for kind in analytics.KINDS],
            },
        ]
        options = {
            "chart": {"type": "bar", "toolbar": {"show": False}},
            "plotOptions": {"bar": {"columnWidth": "45%", "borderRadius": 4}},
            "dataLabels": {"enabled": False},
            "xaxis": {"categories": list(analytics.KINDS)},
            "legend": {"show": False},
            "noData": {"text": "暂无数据"},
        }

        content: list[dict] = [
            {
                "component": "VCard",
                "props": {"variant": "tonal", "color": "success" if result else "info", "class": "mb-3"},
                "content": [
                    {"component": "VCardTitle", "text": headline},
                    {
                        "component": "VCardText",
                        "props": {"class": "text-caption"},
                        "text": f"{snapshot.get('phase_text')}　剩余 {self._countdown_text(snapshot)}",
                    },
                ],
            },
            {
                "component": "VRow",
                "content": [
                    self._metric("库内期数", _num(stats.get("total")), "mdi-database", 6, 3),
                    self._metric("净收益", _num(totals.get("net")), "mdi-chart-line", 6, 3),
                    self._metric("ROI", _pct(totals.get("roi")), "mdi-percent", 6, 3),
                    self._metric("待开奖", _num(totals.get("pending")), "mdi-timer-sand", 6, 3),
                ],
            },
            {"component": "VApexChart", "props": {"height": 240, "options": options, "series": series}},
        ]

        latest = draws[:6]
        if latest:
            content.append(
                {
                    "component": "div",
                    "props": {"class": "text-caption text-medium-emphasis mt-2"},
                    "text": "近 6 期：" + "　".join(
                        f"{row.get('kind')} {','.join(str(v) for v in row.get('dice') or [])}" for row in latest
                    ),
                }
            )

        return cols, attrs, content
