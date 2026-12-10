"""HDSky 救济金插件（MoviePilot V3）。

思路：站点救济金只发给「魔力已经归零、且距上次领取满一周」的账号，所以流程是

1. 读 index.php 的魔力，判断距上次领取是否满 `claim_interval_days`
2. 满了就每轮下 `豹子 10w`，把魔力压到 `broke_threshold` 以下（中豹子就停）
3. 压空后到救济金帖回帖申请
4. 等 `verify_delay` 秒读一次 index.php，魔力增量 ≥ `verify_gain` 视为已发放

默认模拟模式（只走流程、不真下注、不回帖），实盘需要在配置里显式打开。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from app.schemas.types import EventType, MessageType, NotificationChannel
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

try:  # 宿主统一响应模型；单测等无宿主环境下退回普通字典
    from app import schemas as _host_schemas
except Exception:  # noqa: BLE001
    _host_schemas = None

API_RESPONSE = getattr(_host_schemas, "Response", None) if _host_schemas else None
API_RESPONSE_MODEL = API_RESPONSE if API_RESPONSE is not None else dict

from .client import HdskyClient, HdskyError, build_body  # noqa: E402
from .flow import FlowWorker, PHASE_TEXT, parse_time  # noqa: E402
from .store import Store  # noqa: E402

TIME_FMT = "%Y-%m-%d %H:%M:%S"

CONFIG_DEFAULTS: dict[str, Any] = {
    # 基础
    "enabled": False,
    "dashboard": True,
    "notify": True,
    # 动作开关
    "live_trading": False,   # 实盘：真下注、真回帖；关掉只走模拟
    "auto_bet": True,        # 满足条件后自动压豹子
    "auto_claim": False,     # 压空后自动回帖领取（建议先人工确认一次）
    "burn_after_claim": False,  # 到账后用救济金继续押豹子压空（步骤 7）
    # 站点凭证
    "use_site": True,
    "site_id": "",
    "cookie": "",
    "proxy": "",
    # 资格
    "last_claim_time": "",
    "claim_interval_days": 7,
    "broke_threshold": 1000,
    # 下注
    "bet_amount": 100000,
    "max_rounds": 20,
    "poll_seconds": 30,
    # 领取
    "claim_topic_id": 49625,
    "claim_body": "天空天空我爱你，有如老鼠爱大米",
    # 核对发放
    "verify_delay": 60,
    "verify_gain": 100000,
    "verify_retries": 3,
    # 定时：到点自动开跑（上次领取 + 间隔天数，同一时刻，秒级对齐）
    "auto_schedule": True,
    "auto_retry_minutes": 30,
    "auto_retry_max": 3,
    # cron 只作兜底巡检，默认每 5 分钟醒一次，未到点不读站点
    "cron": "*/5 * * * *",
}


def _to_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on", "是")


def _to_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _num(value: Any) -> str:
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return "-"
    return f"{int(number):,}" if number == int(number) else f"{number:,.2f}"


def _next_check_text(snapshot: dict[str, Any]) -> str:
    """给页面/命令用的一句话：什么时候会再自动检测。"""
    if snapshot.get("next_check_at"):
        return str(snapshot["next_check_at"])
    if snapshot.get("due_passed"):
        return "已到期（等下次窗口或手动开始）" if not snapshot.get("auto_schedule", True) else "已到期"
    if not snapshot.get("auto_schedule", True):
        return "仅手动"
    return "未设置上次领取时间"


def _next_due_text(stamp: Any, config: dict[str, Any]) -> str:
    """stamp + 间隔天数 → 下次可领时间串；stamp 解析不了就返回「未知」。"""
    parsed = parse_time(stamp)
    if parsed is None:
        return "未知"
    days = max(1, int(config.get("claim_interval_days") or 7))
    return (parsed + timedelta(days=days)).strftime(TIME_FMT)


def _envelope(success: bool, message: str = "", data: Optional[dict] = None) -> Any:
    """宿主三字段 envelope：success / message / data，业务数据一律放 data。"""
    payload: dict[str, Any] = {
        "success": bool(success),
        "message": str(message or ""),
        "data": {} if data is None else data,
    }
    if API_RESPONSE is not None:
        return API_RESPONSE(**payload)
    return payload


class SkyRelief(_PluginBase):
    """HDSky 救济金：烧魔力 → 回帖申请 → 核对到账。"""

    plugin_name = "HDSky 救济金"
    plugin_desc = (
        "满一周且魔力低于阈值时，按轮下「豹子 10w」把余额压空，到救济金帖回帖申请，"
        "一分钟后再读首页核对是否到账；到账后可按开关继续用救济金押注压空。默认模拟模式。"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.2.0"
    plugin_label = "站点,下注,救济金"
    plugin_author = "CruiseYu"
    author_url = "https://github.com/CruiseYuGH"
    plugin_config_prefix = "skyrelief_"
    plugin_order = 22
    auth_level = 1

    _enabled: bool = False
    _config: dict[str, Any] = {}
    _store: Optional[Store] = None
    _worker: Optional[FlowWorker] = None
    _auth: dict[str, Any] = {}

    # ---------------- 生命周期 ----------------

    def init_plugin(self, config: Optional[dict] = None) -> None:
        self.stop_service()

        self._config = dict(CONFIG_DEFAULTS)
        if config:
            for key in CONFIG_DEFAULTS:
                if key in config:
                    self._config[key] = config[key]
        self._normalize_config()
        self._enabled = _to_bool(self._config.get("enabled"), False)

        self._store = Store(self.get_data_path())
        self._auth = self._resolve_auth()

        self._worker = FlowWorker(
            self._store,
            config_provider=self._config_for_flow,
            notifier=self._notify,
            client_factory=self._build_client,
            on_claimed=self._remember_claim_time,
        )
        self._worker.start()

        if self._enabled:
            logger.info(
                f"HDSky 救济金：已启动（{'实盘' if self._live else '模拟'}模式，"
                f"阈值 {int(self._config['broke_threshold'])}，单注 {_num(self._config['bet_amount'])}，"
                f"自动下注{'开' if self._auto_bet else '关'}，"
                f"自动领取{'开' if self._auto_claim else '关'}，"
                f"到账后继续押注{'开' if _to_bool(self._config.get('burn_after_claim'), False) else '关'}，"
                f"凭证来源 {self._auth.get('source')}）"
            )
        else:
            logger.info("HDSky 救济金：插件未启用")

    def _normalize_config(self) -> None:
        cfg = self._config
        for key in ("enabled", "dashboard", "notify", "live_trading", "auto_bet", "auto_claim",
                    "burn_after_claim", "use_site", "auto_schedule"):
            cfg[key] = _to_bool(cfg.get(key), bool(CONFIG_DEFAULTS[key]))
        cfg["claim_interval_days"] = _to_int(cfg.get("claim_interval_days"), 7, 1, 60)
        cfg["broke_threshold"] = _to_int(cfg.get("broke_threshold"), 1000, 0, 10**9)
        cfg["bet_amount"] = _to_int(cfg.get("bet_amount"), 100000, 1000, 10**9)
        cfg["max_rounds"] = _to_int(cfg.get("max_rounds"), 20, 1, 200)
        cfg["poll_seconds"] = _to_int(cfg.get("poll_seconds"), 30, 10, 600)
        cfg["claim_topic_id"] = _to_int(cfg.get("claim_topic_id"), 49625, 1, 10**9)
        cfg["verify_delay"] = _to_int(cfg.get("verify_delay"), 60, 10, 900)
        cfg["verify_gain"] = _to_int(cfg.get("verify_gain"), 100000, 1, 10**9)
        cfg["verify_retries"] = _to_int(cfg.get("verify_retries"), 3, 1, 20)
        cfg["auto_retry_minutes"] = _to_int(cfg.get("auto_retry_minutes"), 30, 0, 720)
        cfg["auto_retry_max"] = _to_int(cfg.get("auto_retry_max"), 3, 0, 20)
        for key in ("last_claim_time", "claim_body", "cookie", "proxy", "cron", "site_id"):
            cfg[key] = str(cfg.get(key) or "").strip()
        cfg["claim_body"] = cfg["claim_body"] or CONFIG_DEFAULTS["claim_body"]
        cfg["cron"] = cfg["cron"] or CONFIG_DEFAULTS["cron"]

    @property
    def _live(self) -> bool:
        return _to_bool(self._config.get("live_trading"), False)

    @property
    def _auto_bet(self) -> bool:
        return _to_bool(self._config.get("auto_bet"), True)

    @property
    def _auto_claim(self) -> bool:
        return _to_bool(self._config.get("auto_claim"), False)

    def get_state(self) -> bool:
        return bool(self._enabled)

    def stop_service(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None:
            try:
                worker.stop_worker()
                worker.join(timeout=5)
            except Exception as error:  # noqa: BLE001 - 停不下来也不能卡住重载
                logger.warning(f"HDSky 救济金：停止流程线程失败 {error}")

    # ---------------- 站点凭证 ----------------

    @staticmethod
    def _list_sites() -> list[Any]:
        try:
            from app.db.oper.site import SiteOper

            return list(SiteOper().list_order_by_pri())
        except Exception as error:  # noqa: BLE001 - 读不到站点不影响插件启动
            logger.debug(f"HDSky 救济金：读取站点列表失败 {error}")
            return []

    @staticmethod
    def _is_hdsky_site(site: Any) -> bool:
        domain = str(getattr(site, "domain", "") or "").lower()
        url = str(getattr(site, "url", "") or "").lower()
        name = str(getattr(site, "name", "") or "")
        return "hdsky" in domain or "hdsky" in url or "天空" in name or "hdsky" in name.lower()

    def _pick_site(self) -> Optional[Any]:
        sites = self._list_sites()
        if not sites:
            return None
        raw_id = str(self._config.get("site_id") or "").strip()
        if raw_id:
            wanted = _to_int(raw_id, 0, 0, 10**9)
            for site in sites:
                if _to_int(getattr(site, "id", 0), 0, 0, 10**9) == wanted:
                    return site
            logger.warning(f"HDSky 救济金：配置的站点 #{wanted} 不存在，改为自动匹配天空")
        for site in sites:
            if self._is_hdsky_site(site):
                return site
        return None

    @staticmethod
    def _host_proxy() -> str:
        try:
            proxy = getattr(settings, "PROXY", None)
        except Exception:  # noqa: BLE001
            return ""
        if isinstance(proxy, dict):
            return str(proxy.get("https") or proxy.get("http") or "")
        return str(proxy or "")

    def _resolve_auth(self) -> dict[str, Any]:
        """Cookie / UA / 代理 / 站点地址：站点管理优先，取不到回退手动配置。"""
        manual_cookie = str(self._config.get("cookie") or "").strip()
        manual_proxy = str(self._config.get("proxy") or "").strip()
        auth: dict[str, Any] = {
            "cookie": manual_cookie,
            "ua": "",
            "proxy": manual_proxy,
            "base_url": "",
            "source": "手动配置",
            "site_name": "",
            "note": "",
        }
        if not _to_bool(self._config.get("use_site"), True):
            return auth

        site = self._pick_site()
        if site is None:
            auth["note"] = "站点管理里没有匹配到天空（HDSky），已回退到手动配置的 Cookie"
            return auth

        name = str(getattr(site, "name", "") or "").strip()
        url = str(getattr(site, "url", "") or "").strip()
        domain = str(getattr(site, "domain", "") or "").strip()
        auth["site_name"] = name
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

        if bool(getattr(site, "proxy", False)):
            auth["proxy"] = self._host_proxy() or manual_proxy
        else:
            auth["proxy"] = manual_proxy
        return auth

    def _auth_info(self) -> dict[str, Any]:
        auth = self._auth or {}
        ua = str(auth.get("ua") or "")
        return {
            "source": auth.get("source") or "手动配置",
            "site_name": auth.get("site_name") or "",
            "has_cookie": bool(str(auth.get("cookie") or "").strip()),
            "ua": (ua[:48] + "…") if len(ua) > 48 else ua,
            "proxy": bool(auth.get("proxy")),
            "base_url": auth.get("base_url") or "",
            "note": auth.get("note") or "",
        }

    def _site_items(self) -> list[dict[str, Any]]:
        entries: list[tuple[bool, str, Any]] = []
        for site in self._list_sites():
            site_id = getattr(site, "id", None)
            if site_id is None:
                continue
            name = str(getattr(site, "name", "") or "").strip() or str(site_id)
            domain = str(getattr(site, "domain", "") or "").strip()
            entries.append((not self._is_hdsky_site(site), f"{name}（{domain}）" if domain else name, site_id))
        entries.sort(key=lambda item: (item[0], item[1]))
        return [{"title": title, "value": site_id} for _, title, site_id in entries]

    def _build_client(self, config: dict[str, Any]) -> HdskyClient:
        return HdskyClient(
            cookie=str(config.get("cookie") or ""),
            proxy=str(config.get("proxy") or ""),
            ua=str(config.get("ua") or ""),
            base_url=str(config.get("base_url") or ""),
        )

    def _config_for_flow(self) -> dict[str, Any]:
        return {
            **self._config,
            "cookie": (self._auth or {}).get("cookie") or "",
            "proxy": (self._auth or {}).get("proxy") or "",
            "ua": (self._auth or {}).get("ua") or "",
            "base_url": (self._auth or {}).get("base_url") or "",
        }

    def _remember_claim_time(self, stamp: str) -> None:
        """到账确认后把「上次领取时间」改成当前时间，并写回配置（表单里能直接看到）。"""
        stamp = str(stamp or "").strip()
        if not stamp:
            return
        self._config["last_claim_time"] = stamp
        try:
            self.update_config(dict(self._config))
        except Exception as error:  # noqa: BLE001 - 配置回写失败不影响流程
            logger.warning(f"HDSky 救济金：回写上次领取时间失败 {type(error).__name__}: {error}")
        logger.info(f"HDSky 救济金：上次领取时间已更新为 {stamp}，"
                    f"下次可领 {_next_due_text(stamp, self._config)}")

    # ---------------- 通知 ----------------

    def _notify(self, title: str, text: str) -> None:
        if not _to_bool(self._config.get("notify"), True):
            return
        try:
            self.post_message(
                channel=NotificationChannel.Web,
                mtype=MessageType.Plugin,
                title=f"🌤 {title}",
                text=text,
            )
        except Exception as error:  # noqa: BLE001 - 通知失败不影响流程
            logger.warning(f"HDSky 救济金：通知发送失败 {type(error).__name__}: {error}")

    # ---------------- 调度与命令 ----------------

    def get_service(self) -> list[dict[str, Any]]:
        if not self._enabled:
            return []
        try:
            from apscheduler.triggers.cron import CronTrigger

            trigger = CronTrigger.from_crontab(self._config["cron"])
        except Exception as error:  # noqa: BLE001 - cron 写错就别注册，避免拖垮调度器
            logger.warning(f"HDSky 救济金：cron 配置无效，跳过定时任务 {type(error).__name__}: {error}")
            return []
        return [{
            "id": "SkyRelief",
            "name": self.plugin_name,
            "trigger": trigger,
            "func": self._cron_run,
            "kwargs": {},
        }]

    def _cron_run(self) -> None:
        """兜底巡检：只做到点判断，未到点不读站点、不改状态。"""
        if not self._worker:
            return
        try:
            started = self._worker.maybe_auto_start("定时巡检")
        except Exception as error:  # noqa: BLE001 - 调度器里别抛异常
            logger.warning(f"HDSky 救济金：巡检失败 {type(error).__name__}: {error}")
            return
        if started:
            logger.info("HDSky 救济金：巡检命中到期点，流程已启动")

    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        return [{
            "cmd": "/救济金",
            "event": EventType.PluginAction,
            "desc": "检测 HDSky 救济金资格并按规则执行",
            "category": "站点",
            "data": {"action": "skyrelief_start"},
        }]

    @eventmanager.register(EventType.PluginAction)
    def _on_plugin_action(self, event: Event) -> None:
        if not event:
            return
        if (event.event_data or {}).get("action") != "skyrelief_start":
            return
        self._start_flow("远程命令")
        if event.event_data is not None:
            event.event_data["result"] = self._status_text()

    def _start_flow(self, reason: str) -> dict[str, Any]:
        if not self._store or not self._worker:
            return {"ok": False, "message": "插件未初始化"}
        if not str((self._auth or {}).get("cookie") or "").strip():
            message = "没有拿到 Cookie，请先在站点管理里给天空配置，或手动填 Cookie"
            logger.warning(f"HDSky 救济金：{message}")
            return {"ok": False, "message": message}
        state = self._worker.start_flow(reason)
        logger.info(f"HDSky 救济金：[{reason}] 流程启动，当前魔力 {_num(state.get('bonus'))}")
        return {"ok": True, "message": f"流程已启动（{reason}）", "state": state}

    # ---------------- API ----------------

    def get_api(self) -> list[dict[str, Any]]:
        def route(path: str, endpoint: Any, method: str, summary: str) -> dict[str, Any]:
            return {
                "path": path,
                "endpoint": endpoint,
                "methods": [method],
                "auth": "bear",
                "summary": summary,
                "response_model": API_RESPONSE_MODEL,
            }

        return [
            route("/status", self.api_status, "GET", "当前阶段、魔力与资格"),
            route("/start", self.api_start, "POST", "按配置启动一条流程"),
            route("/stop", self.api_stop, "POST", "停止当前流程"),
            route("/check", self.api_check, "POST", "只检测资格，不下注"),
            route("/claim", self.api_claim, "POST", "确认领取（等待确认阶段使用）"),
            route("/resume", self.api_resume, "POST", "确认继续下注（等待手动下注阶段使用）"),
            route("/bet", self.api_bet, "POST", "手动下注一注豹子"),
            route("/refresh", self.api_refresh, "POST", "重新读取凭证并刷新魔力"),
            route("/check_cookie", self.api_check_cookie, "GET", "检测 Cookie 登录态"),
        ]

    def api_status(self) -> Any:
        if not self._worker:
            return _envelope(False, "插件未初始化")
        snapshot = self._worker.snapshot()
        return _envelope(True, snapshot.get("phase_text") or "空闲", {
            **snapshot,
            "auth": self._auth_info(),
            "bet_record": _to_bool(self._config.get("live_trading"), False),
            "bets": self._store.bets(20) if self._store else [],
            "events": self._store.events(20) if self._store else [],
        })

    def api_start(self) -> Any:
        result = self._start_flow("详情页")
        return _envelope(bool(result.get("ok")), result.get("message", ""),
                         {"state": result.get("state") or {}})

    def api_stop(self) -> Any:
        if not self._worker:
            return _envelope(False, "插件未初始化")
        state = self._worker.stop("详情页停止")
        return _envelope(True, "已停止", {"state": state})

    def api_claim(self) -> Any:
        if not self._worker:
            return _envelope(False, "插件未初始化")
        state = self._worker.snapshot()
        if state.get("phase") != "await_confirm":
            return _envelope(False, f"当前阶段是「{state.get('phase_text')}」，不需要确认领取",
                             {"state": state})
        self._worker.confirm_claim()
        logger.info("HDSky 救济金：详情页确认领取")
        return _envelope(True, "已确认，开始回帖领取", {"state": self._worker.snapshot()})

    def api_resume(self) -> Any:
        """「等待手动下注」时，人工点一下继续自动压空。"""
        if not self._worker:
            return _envelope(False, "插件未初始化")
        state = self._worker.snapshot()
        if state.get("phase") != "await_bet":
            return _envelope(False, f"当前阶段是「{state.get('phase_text')}」，不需要继续下注",
                             {"state": state})
        self._worker.confirm_bet()
        logger.info("HDSky 救济金：详情页确认继续下注")
        return _envelope(True, "已确认，继续压豹子", {"state": self._worker.snapshot()})

    def api_bet(self, amount: str = "") -> Any:
        """手动下一注（默认按配置金额），只在没跑流程时允许。"""
        if not self._store or not self._worker:
            return _envelope(False, "插件未初始化")
        state = self._worker.snapshot()
        if state.get("running"):
            return _envelope(False, "流程正在跑，先停止再手动下注", {"state": state})
        try:
            body = build_body("豹子", amount or self._config.get("bet_amount"))
        except ValueError as error:
            return _envelope(False, str(error))

        client = self._worker.client_for(self._config_for_flow())
        try:
            round_ = client.fetch_open_round()
            bonus = client.fetch_bonus()
        except HdskyError as error:
            return _envelope(False, f"读取站点失败：{error}")
        if round_ is None:
            return _envelope(False, "当前没有可下注的轮次")

        if not self._live:
            self._store.add_bet({"topicid": round_.topicid, "option": "豹子", "amount": body.split(" ")[1],
                                 "body": body, "mode": "dry_run", "ok": True, "message": "模拟模式未提交"})
            return _envelope(True, f"模拟：{body}（#{round_.topicid}）未提交", {
                "topicid": round_.topicid, "body": body, "bonus": bonus, "live": False})

        result = client.reply(round_.topicid, body)
        self._store.add_bet({"topicid": round_.topicid, "option": "豹子", "amount": body.split(" ")[1],
                             "body": body, "mode": "live", "ok": bool(result.get("ok")),
                             "message": str(result.get("message") or "")[:300]})
        return _envelope(bool(result.get("ok")), f"{body}（#{round_.topicid}）：{result.get('message')}", {
            "topicid": round_.topicid, "body": body, "bonus": bonus, "live": True})

    def api_refresh(self) -> Any:
        if not self._worker:
            return _envelope(False, "插件未初始化")
        self._auth = self._resolve_auth()
        self._worker.close_client()
        try:
            bonus = self._worker.client_for(self._config_for_flow()).fetch_bonus()
        except HdskyError as error:
            return _envelope(False, f"读取魔力失败：{error}", {"auth": self._auth_info()})
        if self._store:
            self._store.update_state(bonus=bonus, bonus_at=datetime.now().strftime(TIME_FMT))
        return _envelope(True, f"当前魔力 {_num(bonus)}", {
            "bonus": bonus, "auth": self._auth_info(), "state": self._worker.snapshot()})

    def api_check_cookie(self) -> Any:
        if not self._worker:
            return _envelope(False, "插件未初始化")
        self._auth = self._resolve_auth()
        self._worker.close_client()
        result = self._worker.client_for(self._config_for_flow()).check_login()
        return _envelope(bool(result.get("ok")), str(result.get("message") or ""), {
            "bonus": result.get("bonus"), "auth": self._auth_info()})

    def api_check(self) -> Any:
        """只做资格检测：读魔力、算下次可领，不下注不动状态机。"""
        if not self._worker:
            return _envelope(False, "插件未初始化")
        config = self._config_for_flow()
        client = self._worker.client_for(config)
        try:
            bonus = client.fetch_bonus()
        except HdskyError as error:
            return _envelope(False, f"读取魔力失败：{error}")

        state = self._store.state() if self._store else {}
        last_claim = max(
            [item for item in (parse_time(config.get("last_claim_time")), parse_time(state.get("last_claim")))
             if item is not None],
            default=None,
        )
        days = int(config.get("claim_interval_days") or 7)
        due_at = last_claim + timedelta(days=days) if last_claim else None
        due = due_at is None or datetime.now() >= due_at
        threshold = int(config.get("broke_threshold") or 1000)

        if not due:
            message = f"未到间隔，下次可领 {due_at.strftime(TIME_FMT)}"
        elif bonus <= threshold:
            message = f"魔力 {_num(bonus)} 已低于阈值，可以领取"
        else:
            message = f"可以领取，但魔力还有 {_num(bonus)}，需要先压空"

        return _envelope(True, message, {
            "bonus": bonus,
            "last_claim": last_claim.strftime(TIME_FMT) if last_claim else "",
            "due_at": due_at.strftime(TIME_FMT) if due_at else "",
            "due": bool(due),
            "broke": bool(bonus <= threshold),
            "threshold": threshold,
            "next_action": ("claim" if due and bonus <= threshold
                            else "burn" if due else "wait"),
        })

    def _status_text(self) -> str:
        if not self._worker:
            return "插件未初始化"
        snapshot = self._worker.snapshot()
        lines = [
            f"阶段：{snapshot.get('phase_text')}",
            f"魔力：{_num(snapshot.get('bonus'))}",
            f"上次领取：{snapshot.get('last_claim') or '未记录'}",
            f"下次可领：{snapshot.get('due_at') or '未知'}",
            f"下次检测：{_next_check_text(snapshot)}",
            f"已下注：{snapshot.get('rounds') or 0} 轮",
        ]
        if snapshot.get("message"):
            lines.append(f"说明：{snapshot['message']}")
        return "\n".join(lines)

    # ---------------- 配置页 ----------------

    def _switch(self, model: str, label: str, cols: int, md: int, hint: str = "",
                color: str = "primary") -> dict[str, Any]:
        props: dict[str, Any] = {"model": model, "label": label, "color": color}
        if hint:
            props.update({"hint": hint, "persistent-hint": True})
        return {"component": "VCol", "props": {"cols": cols, "md": md},
                "content": [{"component": "VSwitch", "props": props}]}

    def _text(self, model: str, label: str, cols: int, md: int, hint: str = "",
              **extra: Any) -> dict[str, Any]:
        props: dict[str, Any] = {"model": model, "label": label, **extra}
        if hint:
            props.update({"hint": hint, "persistent-hint": True})
        return {"component": "VCol", "props": {"cols": cols, "md": md},
                "content": [{"component": "VTextField", "props": props}]}

    def _card(self, title: str, icon: str, rows: list[dict]) -> dict[str, Any]:
        return {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-3"},
            "content": [
                {"component": "VCardTitle", "content": [
                    {"component": "VIcon", "props": {"icon": icon, "color": "primary", "class": "mr-2"}},
                    {"component": "span", "text": title},
                ]},
                {"component": "VDivider"},
                {"component": "VCardText", "content": rows},
            ],
        }

    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        auth = self._auth_info()
        site_items = self._site_items()
        note = auth.get("note") or ""

        form = [{
            "component": "VForm",
            "content": [
                self._card("基础设置", "mdi-cog", [
                    {"component": "VRow", "content": [
                        self._switch("enabled", "启用插件", 4, 3, "关掉后定时任务不跑，仍可手动点按钮"),
                        self._switch("notify", "发送通知", 4, 3, "成功、失败、等待确认都推送", color="success"),
                        self._switch("dashboard", "首页仪表板", 4, 3),
                    ]},
                ]),
                self._card("动作开关", "mdi-gesture-tap-button", [
                    {"component": "VRow", "content": [
                        self._switch("live_trading", "实盘执行", 4, 3,
                                     "关掉只走流程：不真下注、不回帖", color="error"),
                        self._switch("auto_bet", "自动下注压空", 4, 3,
                                     "满足条件后自动按轮压豹子，直到魔力低于阈值"),
                        self._switch("auto_claim", "自动回帖领取", 4, 3,
                                     "压空后自动回帖；关掉则等你点「确认领取」"),
                    ]},
                    {"component": "VAlert", "props": {
                        "type": "warning", "variant": "tonal", "class": "mt-2",
                        "text": "默认是模拟模式：只检测和计算，不会真的下注或发帖。确认规则无误后再打开「实盘执行」。",
                    }},
                ]),
                self._card("资格判定", "mdi-calendar-clock", [
                    {"component": "VRow", "content": [
                        self._text("last_claim_time", "上次申请/领取时间", 6, 4,
                                   "可粘贴整段「上次申请时间 2026-12-08 10:48:24」；领取成功后会自动改写为到账时间，"
                                   "留空则用插件记录的时间",
                                   placeholder="2026-12-08 10:48:24"),
                        self._text("claim_interval_days", "领取间隔（天）", 3, 2, type="number"),
                        self._text("broke_threshold", "空号阈值（魔力 ≤ 此值）", 3, 2, type="number"),
                    ]},
                ]),
                self._card("下注压空", "mdi-dice-6", [
                    {"component": "VRow", "content": [
                        self._text("bet_amount", "每轮下注额", 4, 3, "固定压豹子，默认 10w；余额不足时按余额下",
                                   type="number", placeholder="100000"),
                        self._text("max_rounds", "最多下注轮数", 4, 3, type="number"),
                        self._text("poll_seconds", "轮询间隔（秒）", 4, 3, type="number"),
                    ]},
                ]),
                self._card("领取与核对", "mdi-gift", [
                    {"component": "VRow", "content": [
                        self._text("claim_topic_id", "救济金主题 ID", 4, 3, type="number"),
                        self._text("verify_delay", "领取后等待（秒）", 4, 3, type="number"),
                        self._text("verify_gain", "到账判定增量", 4, 3, "魔力增加 ≥ 该值算发放", type="number"),
                    ]},
                    {"component": "VRow", "content": [
                        self._text("claim_body", "回帖内容", 12, 8),
                    ]},
                    {"component": "VRow", "content": [
                        self._switch("burn_after_claim", "到账后用救济金继续押注", 6, 4,
                                     "救济金到账后若魔力仍高于阈值，继续押「豹子 10w」把它也压空；"
                                     "中豹子照旧停，押空就等下周", color="warning"),
                    ]},
                ]),
                self._card("站点凭证", "mdi-account-key", [
                    {"component": "VRow", "content": [
                        self._switch("use_site", "从站点管理读取", 4, 3,
                                     "自动取天空的 Cookie / UA / 代理"),
                        {"component": "VCol", "props": {"cols": 8, "md": 5},
                         "content": [{"component": "VSelect", "props": {
                             "model": "site_id", "label": "站点（留空自动匹配天空）",
                             "items": site_items, "clearable": True,
                         }}]},
                    ]},
                    {"component": "VRow", "content": [
                        self._text("cookie", "Cookie（手动兜底）", 12, 12, type="password", clearable=True),
                    ]},
                    {"component": "VAlert", "props": {
                        "type": "info", "variant": "tonal", "class": "mt-2",
                        "text": f"当前凭证来源：{auth.get('source')}"
                                + (f"；{note}" if note else "") + "。Cookie 不会在页面上明文显示。",
                    }},
                ]),
                self._card("定时", "mdi-clock-outline", [
                    {"component": "VRow", "content": [
                        self._switch("auto_schedule", "到点自动开跑", 4, 3,
                                     "按「上次领取时间 + 间隔天数」的同一时刻启动，误差 ≤2 秒",
                                     color="success"),
                        self._text("auto_retry_minutes", "失败重试间隔（分钟）", 4, 3,
                                   "0 表示失败后立刻重试", type="number"),
                        self._text("auto_retry_max", "最多自动重试次数", 4, 3,
                                   "同一到期窗口内的上限，0 表示不自动重试", type="number"),
                    ]},
                    {"component": "VRow", "content": [
                        self._text("cron", "巡检周期（兜底）", 6, 4,
                                   "默认每 5 分钟醒一次，只在已到点时才真正读站点"),
                    ]},
                    {"component": "VAlert", "props": {
                        "type": "info", "variant": "tonal",
                        "text": "到点自动开跑：填「上次申请时间 2026-12-08 10:48:24」、间隔 7 天，"
                                "插件就在 2026-12-15 10:48:24 之后启动流程（读魔力 → 决定下注或领取）。"
                                "没到点不读站点、不写日志、不改状态；领取成功后上次领取时间会自动改成到账时间，"
                                "检测点顺延一周。",
                    }},
                ]),
            ],
        }]
        return form, dict(self._config)

    # ---------------- 详情页 ----------------

    def get_page(self) -> Optional[list[dict]]:
        if not self._enabled:
            return [{"component": "VAlert", "props": {
                "type": "warning", "variant": "tonal", "text": "插件未启用，请先在配置中启用。"}}]

        auth = self._auth_info()
        if not auth.get("has_cookie"):
            return [
                {"component": "VAlert", "props": {
                    "type": "warning", "variant": "tonal",
                    "text": "还没拿到 Cookie。推荐到「站点管理」给天空配好 Cookie，插件会自动读取；"
                            "也可以关掉「从站点管理读取」后手动粘贴。",
                }},
            ]

        content: list[dict] = [self._action_bar()]
        if auth.get("note"):
            content.append({"component": "VAlert", "props": {
                "type": "warning", "variant": "tonal", "text": auth["note"], "class": "mb-3"}})

        snapshot = self._worker.snapshot() if self._worker else {}
        if snapshot.get("error"):
            content.append({"component": "VAlert", "props": {
                "type": "error", "variant": "tonal", "title": "流程失败",
                "text": str(snapshot.get("error")), "class": "mb-3"}})

        content.extend([
            self._status_card(snapshot),
            self._metric_row(snapshot),
            self._config_card(),
            self._bet_table(),
            self._event_list(),
        ])
        return content

    def _action_bar(self) -> dict[str, Any]:
        buttons = [
            ("开始流程", "success", "plugin/SkyRelief/start", "post"),
            ("立即检测", "primary", "plugin/SkyRelief/check", "post"),
            ("继续下注", "secondary", "plugin/SkyRelief/resume", "post"),
            ("确认领取", "warning", "plugin/SkyRelief/claim", "post"),
            ("刷新魔力", "info", "plugin/SkyRelief/refresh", "post"),
            ("检测 Cookie", "secondary", "plugin/SkyRelief/check_cookie", "get"),
            ("停止", "error", "plugin/SkyRelief/stop", "post"),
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

    def _status_card(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        phase = str(snapshot.get("phase") or "idle")
        color = {
            "done": "success", "error": "error", "unverified": "warning",
            "await_confirm": "warning", "await_bet": "warning",
        }.get(phase, "info")
        text = str(snapshot.get("message") or PHASE_TEXT.get(phase, "空闲"))
        detail = (f"魔力 {_num(snapshot.get('bonus'))}　"
                  f"上次领取 {snapshot.get('last_claim') or '未记录'}　"
                  f"下次可领 {snapshot.get('due_at') or '未知'}　"
                  f"下次检测 {_next_check_text(snapshot)}")
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "color": color, "class": "mb-3"},
            "content": [
                {"component": "VCardTitle", "text": f"{PHASE_TEXT.get(phase, '空闲')} · {text}"},
                {"component": "VCardText", "props": {"class": "text-caption"}, "text": detail},
            ],
        }

    def _metric(self, title: str, value: str, icon: str, color: str = "primary") -> dict[str, Any]:
        return {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [{
            "component": "VCard", "props": {"variant": "tonal", "color": color},
            "content": [
                {"component": "VCardText", "content": [
                    {"component": "div", "props": {"class": "text-caption"},
                     "content": [
                         {"component": "VIcon", "props": {"icon": icon, "size": "small", "class": "mr-1"}},
                         {"component": "span", "text": title},
                     ]},
                    {"component": "div", "props": {"class": "text-h6"}, "text": value},
                ]},
            ],
        }]}

    def _metric_row(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        due_passed = bool(snapshot.get("due_passed"))
        return {"component": "VRow", "content": [
            self._metric("当前魔力", _num(snapshot.get("bonus")), "mdi-coin"),
            self._metric("领取间隔", f"{int(self._config.get('claim_interval_days') or 7)} 天",
                         "mdi-calendar-week", "success" if due_passed else "secondary"),
            self._metric("已下注", f"{int(snapshot.get('rounds') or 0)} 轮", "mdi-dice-6"),
            self._metric("模式", "实盘" if self._live else "模拟",
                         "mdi-flash" if self._live else "mdi-flask-outline",
                         "error" if self._live else "secondary"),
        ]}

    def _config_card(self) -> dict[str, Any]:
        rows = [
            f"单注 {_num(self._config.get('bet_amount'))} · 最多 {self._config.get('max_rounds')} 轮 · "
            f"阈值 {_num(self._config.get('broke_threshold'))}",
            f"自动下注 {'开' if self._auto_bet else '关'} · 自动领取 {'开' if self._auto_claim else '关'} · "
            f"到账后继续押 {'开' if _to_bool(self._config.get('burn_after_claim'), False) else '关'}",
            f"领取后 {self._config.get('verify_delay')}s 核对（≥{_num(self._config.get('verify_gain'))} 算到账，"
            f"最多 {self._config.get('verify_retries')} 次）",
            f"救济金主题 #{self._config.get('claim_topic_id')} · 回帖「{self._config.get('claim_body')}」",
            f"到点自动开跑 {'开' if _to_bool(self._config.get('auto_schedule'), True) else '关'} · "
            f"失败重试 {self._config.get('auto_retry_minutes')} 分钟 × {self._config.get('auto_retry_max')} 次 · "
            f"巡检 {self._config.get('cron')}",
            f"凭证来源：{self._auth_info().get('source')}",
        ]
        return self._card("当前配置", "mdi-tune", [
            {"component": "div", "props": {"class": "text-body-2"},
             "content": [{"component": "div", "text": row} for row in rows]},
        ])

    def _bet_table(self) -> dict[str, Any]:
        rows = self._store.bets(20) if self._store else []
        headers = [
            {"title": "时间", "key": "time"},
            {"title": "轮次", "key": "topicid"},
            {"title": "内容", "key": "body"},
            {"title": "模式", "key": "mode"},
            {"title": "结果", "key": "ok"},
        ]
        items = [{
            "time": row.get("time", ""),
            "topicid": f"#{row.get('topicid')}",
            "body": row.get("body", ""),
            "mode": "实盘" if row.get("mode") == "live" else "模拟",
            "ok": "成功" if row.get("ok") else str(row.get("message") or "失败")[:40],
        } for row in rows]
        return {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-3"},
            "content": [
                {"component": "VCardTitle", "text": "下注记录"},
                {"component": "VDataTable", "props": {
                    "headers": headers, "items": items, "density": "compact",
                    "itemsPerPage": 10, "noDataText": "还没有下注记录",
                }},
            ],
        }

    def _event_list(self) -> dict[str, Any]:
        rows = self._store.events(30) if self._store else []
        if not rows:
            return self._card("执行记录", "mdi-history", [
                {"component": "div", "props": {"class": "text-caption"}, "text": "还没有记录"}])
        items = [
            {"component": "VListItem", "props": {"density": "compact"}, "content": [
                {"component": "VListItemTitle", "props": {"class": "text-body-2"}, "text": row.get("message", "")},
                {"component": "VListItemSubtitle", "props": {"class": "text-caption"},
                 "text": f"{row.get('time', '')} · {row.get('level', 'info')}"},
            ]}
            for row in rows
        ]
        return self._card("执行记录", "mdi-history", [{"component": "VList", "content": items}])

    # ---------------- 首页仪表板 ----------------

    def get_dashboard_meta(self) -> Optional[list[dict[str, str]]]:
        if not self._enabled or not _to_bool(self._config.get("dashboard"), True):
            return []
        return [{"key": "skyrelief", "name": "HDSky 救济金"}]

    def get_dashboard(self, key: str = "", **kwargs: Any
                      ) -> Optional[tuple[dict[str, Any], dict[str, Any], Optional[list[dict]]]]:
        if not self._enabled or not _to_bool(self._config.get("dashboard"), True):
            return None

        cols = {"cols": 12, "md": 6}
        attrs = {"refresh": 300, "title": "HDSky 救济金"}

        if not self._auth_info().get("has_cookie"):
            return cols, attrs, [{"component": "VAlert", "props": {
                "type": "warning", "variant": "tonal", "text": "未拿到 Cookie，请到站点管理或插件配置里处理"}}]

        snapshot = self._worker.snapshot() if self._worker else {}
        phase = str(snapshot.get("phase") or "idle")
        due_passed = bool(snapshot.get("due_passed"))
        broke = snapshot.get("bonus") is not None and \
            float(snapshot.get("bonus") or 0) <= float(self._config.get("broke_threshold") or 0)

        headline = PHASE_TEXT.get(phase, "空闲")
        color = "error" if self._live else "info"
        return cols, attrs, [
            {
                "component": "VCard",
                "props": {"variant": "tonal", "color": color, "class": "mb-3"},
                "content": [
                    {"component": "VCardTitle", "text": f"{headline} · 魔力 {_num(snapshot.get('bonus'))}"},
                    {"component": "VCardText", "props": {"class": "text-caption"},
                     "text": (f"{snapshot.get('message') or '等待下一次检测'}"
                              f"　|　下次检测 {_next_check_text(snapshot)}"
                              f"　|　下次可领 {snapshot.get('due_at') or '未知'}")},
                ],
            },
            {"component": "VRow", "content": [
                self._metric("下次检测", _next_check_text(snapshot), "mdi-calendar-clock",
                             "success" if due_passed else "secondary"),
                self._metric("空号", "是" if broke else "否", "mdi-water-off",
                             "warning" if broke else "secondary"),
                self._metric("已下注", f"{int(snapshot.get('rounds') or 0)} 轮", "mdi-dice-6"),
                self._metric("模式", "实盘" if self._live else "模拟", "mdi-flash",
                             "error" if self._live else "secondary"),
            ]},
        ]
