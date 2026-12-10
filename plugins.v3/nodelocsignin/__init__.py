"""NodeLoc daily check-in for MoviePilot V3."""
from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger

from app.db.oper.site import SiteOper
from app.schemas.types import EventType, MessageType
from app.sdk.config import settings
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

ZONE = ZoneInfo("Asia/Shanghai")
BASE_URL = "https://www.nodeloc.com"
SITE_DOMAIN = "nodeloc.com"
CHECKIN_API = "/api/v1/checkin"
ME_API = "/api/v1/me"
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)
DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "notify": True,
    "onlyonce": False,
    "cookie": "",
    "user_agent": DEFAULT_UA,
    "time_zone": "Asia/Shanghai",
    "timeout": 30,
    "use_proxy": False,
    "cron": "0 8 * * *",
    "history_days": 30,
}


class NodelocSignin(_PluginBase):
    plugin_name = "NodeLoc 签到"
    plugin_desc = "NodeLoc 每日签到 · 自动读取站点 Cookie · 今日已签到自动跳过 · 积分与连续天数记录"
    plugin_icon = "https://favicon.im/nodeloc.com"
    plugin_version = "1.3.7"
    plugin_author = "colin"
    author_url = ""
    plugin_config_prefix = "nodelocsignin_"
    plugin_order = 62
    auth_level = 1

    def __init__(self) -> None:
        super().__init__()
        self._config = dict(DEFAULTS)
        self._error = ""
        self._lock = threading.Lock()

    def init_plugin(self, config: Optional[dict] = None) -> None:
        self._config = {**DEFAULTS, **(config or {})}
        self._error = ""
        try:
            self._trigger()
            self._config["timeout"] = max(5, min(120, int(self._config.get("timeout") or 30)))
            self._config["history_days"] = max(1, min(365, int(self._config.get("history_days") or 30)))
        except (ValueError, TypeError, KeyError):
            self._error = "定时表达式、超时或历史天数配置无效"
            logger.error(f"{self.plugin_name}：{self._error}")
        if self._config.get("onlyonce"):
            self._config["onlyonce"] = False
            self.update_config(dict(self._config))
            threading.Thread(target=self.run, kwargs={"manual": True, "source": "command"}, daemon=True).start()

    def _trigger(self) -> CronTrigger:
        return CronTrigger.from_crontab(str(self._config.get("cron") or ""), timezone=ZONE)

    def get_state(self) -> bool:
        return bool(self._config.get("enabled")) and not self._error

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [{
            "cmd": "/nodeloc",
            "event": EventType.PluginAction,
            "desc": "NodeLoc 立即签到",
            "category": "站点",
            "data": {"action": "nodeloc_signin"},
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {"path": "/workbench", "endpoint": self._api_workbench, "methods": ["GET"], "auth": "bear"},
            {"path": "/signin", "endpoint": self._api_signin, "methods": ["POST"], "auth": "bear"},
        ]

    @staticmethod
    def _dedupe_history(rows: Any) -> list:
        if not isinstance(rows, list):
            return []
        by_date = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            date = str(row.get("date") or "")[:10]
            if date:
                by_date[date] = row
        return [by_date[date] for date in sorted(by_date)]

    def _has_cookie(self) -> bool:
        try:
            return bool(self._cookie())
        except Exception:
            return False

    def _api_workbench(self) -> Dict[str, Any]:
        last = self.get_data("last") or {}
        history = self._dedupe_history(self.get_data("history") or [])
        today = datetime.now(ZONE).strftime("%Y-%m-%d")
        signed = last.get("date") == today and last.get("status") in ("success", "already")
        if isinstance(last, dict):
            signed_days = [str(row.get("date"))[:10] for row in history if isinstance(row, dict) and row.get("status") in ("success", "already")]
            last = dict(last)
            last["streak"] = self._streak_from_days(signed_days, last.get("streak"))
        return {
            "last": last if isinstance(last, dict) else {},
            "history": history if isinstance(history, list) else [],
            "enabled": bool(self._config.get("enabled")),
            "cron": str(self._config.get("cron") or "0 8 * * *"),
            "configured": self._has_cookie(),
            "signed_today": signed,
            "today": today,
            "username": str(last.get("username") or "") if isinstance(last, dict) else "",
            "icon": self.plugin_icon,
            "updated_at": datetime.now(ZONE).strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _api_signin(self) -> Dict[str, Any]:
        return self.run(manual=True, source="api")

    def get_service(self) -> List[Dict[str, Any]]:
        if not self.get_state():
            return []
        return [{
            "id": f"{self.__class__.__name__}.daily",
            "name": self.plugin_name,
            "trigger": self._trigger(),
            "func": self.run,
            "kwargs": {"max_instances": 1, "coalesce": True, "misfire_grace_time": 120},
        }]

    def stop_service(self) -> None:
        return None

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        def field(component: str, model: str, label: str, hint: str = "", **props: Any) -> dict:
            value = {"component": component, "props": {"model": model, "label": label, **props}}
            if hint:
                value["props"].update({"hint": hint, "persistent-hint": True})
            return value

        def col(width: int, item: dict) -> dict:
            return {"component": "VCol", "props": {"cols": 12, "md": width}, "content": [item]}

        def card(title: str, rows: list[dict], icon: str = "mdi-cog") -> dict:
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

        form = [{
            "component": "VForm",
            "content": [
                card("基础设置", [
                    {"component": "VRow", "content": [
                        col(4, field("VSwitch", "enabled", "启用定时签到", "关闭后仅手动执行", color="primary")),
                        col(4, field("VSwitch", "notify", "发送通知", "成功、已签到和失败都会通知", color="success")),
                        col(4, field("VSwitch", "onlyonce", "保存后立即执行一次")),
                    ]},
                ], "mdi-calendar-check"),
                card("站点认证", [
                    {"component": "VRow", "content": [
                        col(12, field("VTextField", "cookie", "NodeLoc Cookie（留空自动读取站点管理）",
                                     "留空时读取 MoviePilot 站点管理中 nodeloc.com / www.nodeloc.com 的 Cookie；填写则优先使用",
                                     type="password", clearable=True)),
                    ]},
                    {"component": "VRow", "content": [
                        col(12, field("VTextField", "user_agent", "User-Agent",
                                      "留空使用内置 Chrome UA", clearable=True)),
                    ]},
                    {"component": "VAlert", "props": {
                        "type": "info", "variant": "tonal", "class": "mt-2",
                        "text": "Cookie 需要包含 nl_session 等登录字段。插件不会输出 Cookie 内容。",
                    }},
                ], "mdi-account-key"),
                card("执行设置", [
                    {"component": "VRow", "content": [
                        col(6, field("VCronField", "cron", "执行周期", "默认每天 08:00（北京时间）")),
                        col(3, field("VTextField", "timeout", "请求超时（秒）", type="number", min="5", max="120")),
                        col(3, field("VTextField", "history_days", "历史保留天数", type="number", min="1", max="365")),
                    ]},
                    {"component": "VRow", "content": [
                        col(6, field("VSwitch", "use_proxy", "使用系统代理",
                                     "使用 MoviePilot 的 PROXY 配置")),
                        col(6, field("VTextField", "time_zone", "时区请求头",
                                     "默认 Asia/Shanghai")),
                    ]},
                ], "mdi-clock-outline"),
                {"component": "VAlert", "props": {
                    "type": "warning", "variant": "tonal",
                    "text": "每天只成功签到一次；当天已签到会跳过 POST，不会重复领取。北京时间 0 点重置。",
                }},
            ],
        }]
        return form, dict(DEFAULTS)

    @staticmethod
    def get_render_mode():
        entry = os.path.join(os.path.dirname(__file__), "dist", "assets_v137", "remoteEntry.js")
        return ("vue", "dist/assets_v137") if os.path.isfile(entry) else ("vuetify", None)

    def get_page(self) -> List[dict]:
        if self.get_render_mode()[0] == "vue":
            return []
        last = self.get_data("last") or {}
        history = self._dedupe_history(self.get_data("history") or [])
        today = datetime.now(ZONE).strftime("%Y-%m-%d")
        signed = last.get("date") == today and last.get("status") in ("success", "already")
        failed = last.get("date") == today and last.get("status") == "failure"
        status_text = "今日已签到" if signed else ("签到失败" if failed else "今日未签到")
        status_color = "#7ad6a2" if signed else ("#f08a8a" if failed else "#f2a65a")
        icon = self.plugin_icon

        surface = "#171a20"
        surface_soft = "#1e2229"
        line = "#2b3038"
        text = "#e7e9ec"
        muted = "#8b929c"
        green = "#7ad6a2"
        orange = "#f2a65a"

        def panel(title: str, content: list[dict], subtitle: str = "") -> dict:
            children = [{"component": "div", "props": {"style": "display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px"}, "content": [
                {"component": "div", "content": [
                    {"component": "div", "props": {"style": f"font-size:16px;font-weight:700;color:{text}"}, "text": title},
                    *([{"component": "div", "props": {"style": f"font-size:12px;color:{muted};margin-top:3px"}, "text": subtitle}] if subtitle else []),
                ]},
            ]}, {"component": "VDivider", "props": {"style": f"border-color:{line}"}}, {"component": "div", "props": {"style": "padding-top:12px"}, "content": content}]
            return {"component": "VCard", "props": {"variant": "flat", "style": f"background:{surface};border:1px solid {line};border-radius:16px;color:{text};height:100%"}, "content": [{"component": "VCardText", "props": {"style": "padding:18px"}, "content": children}]}

        def metric(icon_text: str, label: str, value: str, note: str = "", accent: str = green) -> dict:
            return {"component": "VCard", "props": {"variant": "flat", "style": f"background:{surface};border:1px solid {line};border-radius:14px;height:100%"}, "content": [{"component": "VCardText", "props": {"style": "padding:16px"}, "content": [
                {"component": "div", "props": {"style": "display:flex;align-items:center;justify-content:space-between"}, "content": [
                    {"component": "div", "props": {"style": f"font-size:20px;color:{accent}"}, "text": icon_text},
                    {"component": "div", "props": {"style": f"font-size:11px;color:{muted}"}, "text": label},
                ]},
                {"component": "div", "props": {"style": f"font-size:clamp(1.05rem,3vw,1.45rem);font-weight:750;color:{text};margin-top:10px;overflow-wrap:anywhere"}, "text": value},
                *([{"component": "div", "props": {"style": f"font-size:11px;color:{muted};margin-top:3px"}, "text": note}] if note else []),
            ]}]}

        rows = []
        for item in reversed(history[-30:]):
            state = {"success": "成功", "already": "已签到", "failure": "失败"}.get(item.get("status", ""), item.get("status", ""))
            state_color = green if item.get("status") in ("success", "already") else "#f08a8a"
            points = item.get("today_points")
            rows.append({"component": "tr", "content": [
                {"component": "td", "props": {"style": f"color:{muted};border-color:{line};white-space:nowrap"}, "text": item.get("time", "—")},
                {"component": "td", "props": {"style": f"color:{state_color};border-color:{line};white-space:nowrap"}, "text": state},
                {"component": "td", "props": {"style": f"color:{text};border-color:{line};min-width:180px"}, "text": item.get("message", "")},
                {"component": "td", "props": {"style": f"color:{orange};border-color:{line};text-align:right;white-space:nowrap"}, "text": (f"{points:g}" if isinstance(points, (int, float)) else "—")},
            ]})
        table = {"component": "VTable", "props": {"hover": True, "density": "compact", "style": "background:transparent;color:#e7e9ec"}, "content": [
            {"component": "thead", "content": [{"component": "tr", "content": [
                {"component": "th", "props": {"style": f"color:{muted};border-color:{line};font-weight:600"}, "text": "时间"},
                {"component": "th", "props": {"style": f"color:{muted};border-color:{line};font-weight:600"}, "text": "状态"},
                {"component": "th", "props": {"style": f"color:{muted};border-color:{line};font-weight:600"}, "text": "结果"},
                {"component": "th", "props": {"style": f"color:{muted};border-color:{line};font-weight:600;text-align:right"}, "text": "积分"},
            ]}]},
            {"component": "tbody", "content": rows or [{"component": "tr", "content": [
                {"component": "td", "props": {"colspan": 4, "style": f"color:{muted};text-align:center;border-color:{line};padding:28px"}, "text": "暂无签到记录，配置 Cookie 后运行一次"},
            ]}]},
        ]}

        hero = {"component": "VCard", "props": {"variant": "flat", "style": f"background:linear-gradient(135deg,{surface} 0%,#20252b 100%);border:1px solid {line};border-radius:18px;color:{text}"}, "content": [{"component": "VCardText", "props": {"style": "padding:24px"}, "content": [
            {"component": "div", "props": {"style": "display:flex;align-items:center;gap:16px;flex-wrap:wrap"}, "content": [
                {"component": "VImg", "props": {"src": icon, "width": 58, "height": 58, "style": "border-radius:14px;flex-shrink:0"}},
                {"component": "div", "props": {"style": "flex:1;min-width:180px"}, "content": [
                    {"component": "div", "props": {"style": "font-size:12px;letter-spacing:2px;color:" + orange}, "text": "NODELOC · DAILY CHECK-IN"},
                    {"component": "div", "props": {"style": "font-size:26px;font-weight:800;color:" + text + ";margin-top:2px"}, "text": "NodeLoc 签到"},
                    {"component": "div", "props": {"style": "font-size:12px;color:" + muted + ";margin-top:4px"}, "text": "每日签到 · 能量与连续记录"},
                ]},
                {"component": "VChip", "props": {"style": f"background:{status_color}1f;color:{status_color};border:1px solid {status_color}55;font-weight:700"}, "text": status_text},
            ]},
            {"component": "div", "props": {"style": "display:flex;gap:24px;flex-wrap:wrap;margin-top:20px;padding-top:16px;border-top:1px solid " + line}, "content": [
                {"component": "div", "content": [{"component": "div", "props": {"style": f"font-size:11px;color:{muted}"}, "text": "最近执行"}, {"component": "div", "props": {"style": f"font-size:13px;color:{text};margin-top:3px"}, "text": last.get("time") or "尚未执行"}]},
                {"component": "div", "content": [{"component": "div", "props": {"style": f"font-size:11px;color:{muted}"}, "text": "定时任务"}, {"component": "div", "props": {"style": f"font-size:13px;color:{text};margin-top:3px"}, "text": str(self._config.get("cron") or "—")}]},
                {"component": "div", "content": [{"component": "div", "props": {"style": f"font-size:11px;color:{muted}"}, "text": "账号"}, {"component": "div", "props": {"style": f"font-size:13px;color:{text};margin-top:3px"}, "text": last.get("username") or "—"}]},
            ]},
        ]}]}

        metrics = [
            metric("⚡", "今日积分", f"{last.get('today_points'):g}" if isinstance(last.get("today_points"), (int, float)) else "—", "签到获得", orange),
            metric("🔥", "连续签到", f"{last.get('streak')} 天" if isinstance(last.get("streak"), int) else "—", "连续天数", green),
            metric("🏅", "累计积分", f"{last.get('total'):,}" if isinstance(last.get("total"), (int, float)) else "—", "账户累计", orange),
            metric("✅", "今日状态", status_text, "北京时间 0 点重置", status_color),
        ]

        message = last.get("message") or "配置 Cookie 后运行一次签到。"
        alert = {"component": "VAlert", "props": {"variant": "tonal", "style": f"background:{surface_soft};border:1px solid {line};color:{text};border-radius:14px", "text": message}}

        main = {"component": "div", "props": {"style": "display:grid;grid-template-columns:minmax(0,2fr) minmax(260px,1fr);gap:16px;margin-top:16px;align-items:stretch"}, "content": [
            panel("签到记录", [{"component": "div", "props": {"style": "overflow-x:auto"}, "content": [table]}], "最近 30 条本地记录"),
            {"component": "div", "props": {"style": "display:flex;flex-direction:column;gap:16px"}, "content": [
                panel("签到规则", [
                    {"component": "div", "props": {"style": f"font-size:12px;line-height:1.9;color:{muted}"}, "content": [
                        {"component": "div", "text": "• 每天只签到一次，已签到不会重复 POST"},
                        {"component": "div", "text": "• 先查询站点状态，再决定是否签到"},
                        {"component": "div", "text": "• 失败会在下一次定时任务重试"},
                        {"component": "div", "text": "• 时间按 Asia/Shanghai 计算"},
                    ]},
                ], "自动防重复"),
                panel("积分说明", [
                    {"component": "div", "props": {"style": f"font-size:12px;color:{muted};line-height:1.8"}, "content": [
                        {"component": "div", "text": "今日积分：本次签到获得"},
                        {"component": "div", "text": "连续签到：连续签到天数"},
                        {"component": "div", "text": "累计积分：站点返回的账户总分"},
                    ]},
                ], "数据来自 NodeLoc"),
            ]},
        ]}

        root = {"component": "div", "props": {"style": "background:#101216;border-radius:18px;padding:18px;color:#e7e9ec"}, "content": [
            hero,
            {"component": "div", "props": {"style": "display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:16px"}, "content": metrics},
            {"component": "div", "props": {"style": "margin-top:16px"}, "content": [alert]},
            main,
        ]}
        return [root]

    @eventmanager.register(EventType.PluginAction)
    def _on_command(self, event: Event) -> None:
        if (event.event_data or {}).get("action") != "nodeloc_signin":
            return
        self.run(manual=True, source="command")

    def _cookie(self) -> str:
        cookie = str(self._config.get("cookie") or "").strip()
        if not cookie:
            oper = SiteOper()
            for domain in (SITE_DOMAIN, "www." + SITE_DOMAIN):
                try:
                    site = oper.get_by_domain(domain)
                except Exception:
                    site = None
                cookie = str(getattr(site, "cookie", "") or "").strip()
                if cookie and cookie.lower() != "cookie":
                    break
        if cookie.lower().startswith("cookie:"):
            cookie = cookie.split(":", 1)[1].strip()
        if not cookie:
            raise RuntimeError("未配置 NodeLoc Cookie，且站点管理中未找到 nodeloc.com")
        return cookie

    def _proxy_url(self) -> str:
        if not self._config.get("use_proxy"):
            return ""
        raw = getattr(settings, "PROXY", None)
        if isinstance(raw, dict):
            return str(raw.get("https") or raw.get("http") or "").strip()
        return str(raw or "").strip()

    def _headers(self, cookie: str, idempotency_key: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Origin": BASE_URL,
            "Referer": BASE_URL + "/achievements",
            "User-Agent": str(self._config.get("user_agent") or DEFAULT_UA),
            "X-Time-Zone": str(self._config.get("time_zone") or "Asia/Shanghai"),
            "Cookie": cookie,
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _request(self, method: str, path: str, cookie: str,
                 idempotency_key: Optional[str] = None) -> Tuple[int, Dict[str, Any], str]:
        data = b"" if method == "POST" else None
        request = Request(BASE_URL + path, data=data, headers=self._headers(cookie, idempotency_key), method=method)
        if method == "POST":
            request.add_header("Content-Length", "0")
        timeout = int(self._config.get("timeout") or 30)
        proxy = self._proxy_url()
        opener = build_opener(ProxyHandler({"http": proxy, "https": proxy})) if proxy else None
        try:
            response = opener.open(request, timeout=timeout) if opener else urlopen(request, timeout=timeout)
            with response:
                body = response.read().decode("utf-8", "replace")
                status = int(getattr(response, "status", 200))
        except HTTPError as error:
            status = int(error.code)
            body = error.read().decode("utf-8", "replace")
        except URLError as error:
            raise RuntimeError(f"请求失败：{error.reason}") from error
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            payload = {}
        return status, payload if isinstance(payload, dict) else {}, body

    @staticmethod
    def _error_message(payload: Dict[str, Any], body: str) -> str:
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or body[:200])
        return str(payload.get("message") or payload.get("msg") or body[:200] or "未知响应")

    def _status(self, cookie: str) -> Dict[str, Any]:
        status, payload, body = self._request("GET", CHECKIN_API, cookie)
        if status in (401, 403):
            raise RuntimeError("Cookie 已失效，请更新 NodeLoc Cookie")
        if status != 200:
            raise RuntimeError(f"查询签到状态失败（HTTP {status}）：{self._error_message(payload, body)}")
        days = payload.get("days") if isinstance(payload.get("days"), list) else []
        return {
            "checked_in_today": bool(payload.get("checked_in_today")),
            "days": [str(item)[:10] for item in days if str(item)[:10]],
            "streak": payload.get("streak"),
            "today_points": payload.get("today_points"),
            "total": payload.get("total"),
        }

    def _checkin(self, cookie: str) -> Dict[str, Any]:
        status, payload, body = self._request("POST", CHECKIN_API, cookie, idempotency_key=str(uuid.uuid4()))
        if status in (401, 403):
            raise RuntimeError("Cookie 已失效，请更新 NodeLoc Cookie")
        error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        error_code = str(error.get("code") or "")
        if status == 409 or error_code == "already_checked_in":
            return {"already": True, "message": "今天已经签到过了"}
        if status not in (200, 201):
            raise RuntimeError(f"签到失败（HTTP {status}）：{self._error_message(payload, body)}")
        return {"already": False, "payload": payload}

    @staticmethod
    def _streak_from_days(days: list, fallback: Any) -> Any:
        parsed = []
        for item in days or []:
            try:
                parsed.append(datetime.strptime(str(item)[:10], "%Y-%m-%d").date())
            except ValueError:
                continue
        if not parsed:
            return fallback
        unique = sorted(set(parsed), reverse=True)
        expected = unique[0]
        count = 0
        for day in unique:
            if day != expected:
                break
            count += 1
            expected = day - timedelta(days=1)
        if isinstance(fallback, int) and not isinstance(fallback, bool):
            return max(count, fallback)
        return count

    def _save_result(self, today: str, status: str, message: str, data: Dict[str, Any]) -> None:
        record = {
            "date": today,
            "status": status,
            "message": message,
            "time": datetime.now(ZONE).strftime("%Y-%m-%d %H:%M:%S"),
            "today_points": data.get("today_points"),
            "streak": data.get("streak"),
            "total": data.get("total"),
            "username": data.get("username"),
        }
        self.save_data("last", record)
        history = self.get_data("history") or []
        if not isinstance(history, list):
            history = []
        cutoff = (datetime.now(ZONE).date() - timedelta(days=int(self._config.get("history_days") or 30) - 1)).isoformat()
        history = [item for item in history if isinstance(item, dict) and str(item.get("date") or "") >= cutoff and str(item.get("date") or "") != today]
        history.append(record)
        self.save_data("history", history[-365:])

    def _notify(self, title: str, text: str) -> None:
        if not self._config.get("notify"):
            return
        try:
            self.post_message(mtype=MessageType.Plugin, title=title, text=text)
        except Exception as error:
            logger.warning(f"{self.plugin_name}：发送通知失败：{error}")

    def run(self, manual: bool = False, source: str = "cron") -> Dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            return {"success": False, "message": "签到任务正在运行"}
        today = datetime.now(ZONE).strftime("%Y-%m-%d")
        try:
            last = self.get_data("last") or {}
            if not manual and last.get("date") == today and last.get("status") in ("success", "already"):
                logger.info(f"{self.plugin_name}：今日已签到成功，跳过本次执行")
                return {"success": True, "message": "今日已签到，跳过"}

            try:
                cookie = self._cookie()
                status = self._status(cookie)
                profile_status, profile, _ = self._request("GET", ME_API, cookie)
                username = ""
                if profile_status == 200 and isinstance(profile.get("user"), dict):
                    username = str(profile["user"].get("username") or profile["user"].get("name") or "")
                if status["checked_in_today"]:
                    data = dict(status)
                    data["username"] = username
                    data["streak"] = self._streak_from_days(status.get("days") or [], status.get("streak"))
                    message = "今天已经签到过了"
                    self._save_result(today, "already", message, data)
                    logger.info(f"{self.plugin_name}：{message}")
                    self._notify("NodeLoc 签到 · 已签到", message)
                    return {"success": True, "message": message, "data": data}

                outcome = self._checkin(cookie)
                if outcome.get("already"):
                    data = dict(status)
                    data["username"] = username
                    message = "今天已经签到过了"
                    self._save_result(today, "already", message, data)
                    logger.info(f"{self.plugin_name}：{message}")
                    self._notify("NodeLoc 签到 · 已签到", message)
                    return {"success": True, "message": message, "data": data}

                confirm = self._status(cookie)
                data = {
                    "today_points": confirm.get("today_points", outcome.get("payload", {}).get("today_points")),
                    "streak": self._streak_from_days(confirm.get("days") or [], confirm.get("streak")),
                    "total": confirm.get("total", outcome.get("payload", {}).get("total")),
                    "username": username,
                }
                message = "签到成功"
                if isinstance(data.get("today_points"), (int, float)):
                    message += f"，获得 {data['today_points']:g} 积分"
                if isinstance(data.get("streak"), int):
                    message += f"，连续 {data['streak']} 天"
                self._save_result(today, "success", message, data)
                logger.info(f"{self.plugin_name}：{message}")
                self._notify("NodeLoc 签到 · 成功", message)
                return {"success": True, "message": message, "data": data}
            except Exception as error:
                message = str(error) or "签到失败"
                self._save_result(today, "failure", message, {})
                logger.warning(f"{self.plugin_name}：{message}")
                self._notify("NodeLoc 签到 · 失败", message)
                return {"success": False, "message": message}
        finally:
            self._lock.release()
