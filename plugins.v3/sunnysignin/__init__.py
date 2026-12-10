"""SunnyPT 每日签到（MoviePilot V3）。"""
from __future__ import annotations

import base64
import glob
import hashlib
import hmac
import json
import os
import shutil
import struct
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from apscheduler.triggers.cron import CronTrigger

from app.schemas.types import EventType, MessageType, NotificationChannel
from app.sdk.events import Event, eventmanager
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

ZONE = ZoneInfo("Asia/Shanghai")
BASE_URL = "https://sunnypt.top"
API_BASE = "https://api.sunnypt.top"
LOGIN_URL = f"{BASE_URL}/api/auth/session/login"
CHECKIN_URL = f"{API_BASE}/api/v1/attendance/check-in"
USER_INFO_URL = f"{API_BASE}/api/v1/user/details/info"
ATTENDANCE_URL = f"{API_BASE}/api/v1/attendance/status"
ICON_URL = "https://sunnypt.top/images/common/logo-light.png"
DEFAULT_CRON = "2 0-23 * * *"
CHECKIN_STATE_KEY = "sunny_checkin_state"
COMPLETED_STATUSES = ("success", "already")
MEANINGFUL_STATUSES = ("success", "already", "failed")
DAY_BOUNDARY_HOUR = 8
DAY_BOUNDARY_MINUTE = 10
MAX_SKIP_TRIGGERS = 8
DEFAULT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36 Edg/152.0.0.0")
DEFAULTS = {
    "enabled": False,
    "notify": True,
    "use_proxy": False,
    "username": "",
    "password": "",
    "token": "",
    "totp_secret": "",
    "cron": DEFAULT_CRON,
    "history_days": 30,
}
ALREADY_CHECKED_CODE = 400001
TOKEN_RENEW_WINDOW = 1800


def _now() -> datetime:
    return datetime.now(ZONE)


def _bool(value: Any) -> bool:
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def _number(value: Any) -> Optional[int]:
    """站点金额多是浮点（如 seed_bonus=251942.66），统一四舍五入成整数。"""
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _int(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _pick(data: Any, keys: Tuple[str, ...]) -> Any:
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if value not in (None, "", []):
            return value
    return None


class SunnySignin(_PluginBase):
    plugin_name = "SunnyPT签到"
    plugin_desc = "SunnyPT 每日签到：账号密码自动登录换取 Token，签到并记录积分、连续天数与排名。"
    plugin_icon = "https://sunnypt.top/images/common/logo-light.png"
    plugin_version = "1.1.5"
    plugin_author = "colin"
    author_url = ""
    plugin_config_prefix = "sunnysignin_"
    plugin_order = 70
    auth_level = 2

    def __init__(self):
        super().__init__()
        self._config = dict(DEFAULTS)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 生命周期

    def init_plugin(self, config: Optional[dict] = None):
        try:
            self._applyConfig(config)
        except Exception as error:
            logger.error(f"SunnyPT签到：加载配置失败，回退默认值 {type(error).__name__}: {error}")
            self._config = dict(DEFAULTS)

    def _applyConfig(self, config: Optional[dict] = None):
        with self._lock:
            self._config = {**DEFAULTS, **(config or {})}
            for key in ("enabled", "notify", "use_proxy"):
                self._config[key] = _bool(self._config.get(key))
            for key in ("username", "password", "token", "totp_secret"):
                self._config[key] = str(self._config.get(key) or "").strip()
            self._config["cron"] = str(self._config.get("cron") or DEFAULT_CRON).strip()
            if self._config["cron"] == "5 8 * * *":
                self._config["cron"] = DEFAULT_CRON
            self._config["history_days"] = max(1, min(365, _int(self._config.get("history_days"), 30) or 30))
            # 宿主前端只对 http(s) 开头的 plugin_icon 走图片代理，纯文件名要靠静态目录；
            # 因此优先把图标发布到前端静态目录，失败再回退站点公网图标。
            self.plugin_icon = self._publishStaticIcon() or ICON_URL

    def _publishStaticIcon(self) -> str:
        source = Path(__file__).with_name("sunny.png")
        if not source.is_file():
            return ""
        candidates: List[Path] = []
        root = getattr(settings, "ROOT_PATH", None)
        if root:
            candidates.append(Path(root) / "public" / "plugin_icon")
            candidates.append(Path(root) / "plugin_icon")
        candidates.extend([Path("/public/plugin_icon"), Path("/app/public/plugin_icon")])
        for target in candidates:
            try:
                target.mkdir(parents=True, exist_ok=True)
                destination = target / "sunny.png"
                if not destination.is_file() or destination.stat().st_size != source.stat().st_size:
                    shutil.copyfile(source, destination)
                logger.info(f"SunnyPT签到：图标已发布到静态目录 {destination}")
                return "sunny.png"
            except Exception:
                continue
        logger.info("SunnyPT签到：前端静态目录不可写，图标改用站点公网地址")
        return ""

    def get_state(self) -> bool:
        return bool(self._config.get("enabled"))

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [{
            "cmd": "/sunnypt",
            "event": EventType.PluginAction,
            "desc": "执行 SunnyPT 签到",
            "category": "站点",
            "data": {"action": "sunnypt_signin"},
        }]

    def get_service(self):
        if not self.get_state():
            return []
        if not self._config.get("username") and not self._config.get("token"):
            return []
        try:
            return [{
                "id": "SunnySignin",
                "name": self.plugin_name,
                "trigger": CronTrigger.from_crontab(self._config["cron"], timezone=ZONE),
                "func": self._run_task,
                "kwargs": {},
            }]
        except Exception as error:
            logger.warning(f"SunnyPT签到：cron 配置无效，跳过定时任务 {type(error).__name__}: {error}")
            return []

    @eventmanager.register(EventType.PluginAction)
    def _handle_action(self, event: Event):
        if not event:
            return
        if (event.event_data or {}).get("action") == "sunnypt_signin":
            threading.Thread(target=self._run_task, kwargs={"manual": True}, daemon=True).start()

    # ------------------------------------------------------------------ API

    def get_api(self):
        return [
            {"path": "/workbench", "endpoint": self._api_workbench, "methods": ["GET"], "auth": "bear"},
            {"path": "/run", "endpoint": self._api_run, "methods": ["POST"], "auth": "bear"},
            {"path": "/refresh", "endpoint": self._api_refresh, "methods": ["POST"], "auth": "bear"},
        ]

    def _api_workbench(self):
        try:
            snapshot = self.get_data("sunny_snapshot") or {}
            return {
                "config": dict(self._config),
                "enabled": bool(self._config.get("enabled")),
                "session": snapshot.get("session") or {},
                "history": self._history("sunny_history"),
                "updated_at": snapshot.get("updated_at") or "",
                "today": _now().strftime("%Y-%m-%d"),
                "checkin_state": self._checkinState(),
                "cron": self._config.get("cron"),
            }
        except Exception as error:
            logger.error(f"SunnyPT签到：读取工作台失败 {type(error).__name__}: {error}")
            return {"config": dict(self._config), "enabled": False, "session": {}, "history": [],
                    "updated_at": "", "error": str(error)}

    def _api_run(self):
        try:
            result = self._run_task(manual=True)
            return {"success": bool(result.get("ok")), "message": result.get("message"), "data": result}
        except Exception as error:
            logger.error(f"SunnyPT签到：执行任务失败 {type(error).__name__}: {error}")
            return {"success": False, "message": f"{type(error).__name__}: {error}"}

    def _api_refresh(self):
        try:
            token = self._ensureToken()
            session = self._fetchUserInfo(token) if token else {}
            if not session:
                return {"success": False, "message": "读取失败，请检查 Token 或账号密码"}
            attendance = self._fetchAttendance(token)
            for key in ("days", "totalDays", "makeupCards", "checkedToday", "todayPoints"):
                if attendance.get(key) is not None:
                    session[key] = attendance[key]
            self._saveCheckinState(lastRunAt=int(time.time()))
            if attendance.get("checkedToday") is False:
                self.resetCompleted("刷新发现今日未签到")
            self._saveSnapshot(session)
            return {"success": True, "message": "数据已刷新", "data": session}
        except Exception as error:
            logger.error(f"SunnyPT签到：刷新失败 {type(error).__name__}: {error}")
            return {"success": False, "message": f"{type(error).__name__}: {error}"}

    # ------------------------------------------------------------------ HTTP

    def _proxy_map(self) -> Dict[str, str]:
        if not self._config.get("use_proxy"):
            return {}
        raw = getattr(settings, "PROXY", None)
        if isinstance(raw, dict):
            return {key: str(value).strip() for key, value in raw.items()
                    if key in ("http", "https") and str(value).strip()}
        server = str(getattr(settings, "PROXY_SERVER", "") or raw or "").strip()
        return {"http": server, "https": server} if server else {}

    def _browserHeaders(self) -> Dict[str, str]:
        return {
            "accept": "*/*",
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
            "origin": BASE_URL,
            "referer": BASE_URL + "/",
            "user-agent": DEFAULT_UA,
        }

    @staticmethod
    def _decodeJwt(token: str) -> Dict[str, Any]:
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            raw = base64.urlsafe_b64decode(payload)
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _totpCode(self) -> str:
        """未配置 2FA Secret 时返回空串，登录请求就不带验证码。"""
        secret = "".join(str(self._config.get("totp_secret") or "").split()).upper().rstrip("=")
        if not secret:
            return ""
        try:
            key = base64.b32decode(secret + "=" * (-len(secret) % 8))
        except Exception as error:
            logger.warning(f"SunnyPT签到：2FA Secret 不是合法的 Base32（{type(error).__name__}），本次不带验证码")
            return ""
        digest = hmac.new(key, struct.pack(">Q", int(time.time()) // 30), hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1000000
        return f"{code:06d}"

    def _login(self) -> str:
        username = self._config.get("username") or ""
        password = self._config.get("password") or ""
        if not username or not password:
            logger.warning("SunnyPT签到：未配置账号或密码，无法登录")
            return ""
        headers = {**self._browserHeaders(), "content-type": "application/json",
                   "referer": f"{BASE_URL}/auth/sign-in"}
        code = self._totpCode()
        if code:
            logger.info("SunnyPT签到：已生成 2FA 验证码（TOTP/30 秒），随登录请求提交")
        else:
            logger.info("SunnyPT签到：未配置 2FA Secret，登录不填 code")
        payload = {"code": code, "password": password, "rememberMe": True, "username": username}
        started = time.time()
        try:
            response = requests.post(LOGIN_URL, headers=headers, json=payload,
                                     proxies=self._proxy_map(), timeout=30)
        except Exception as error:
            logger.warning(f"SunnyPT签到：登录请求异常 {type(error).__name__}: {error}")
            return ""
        logger.info(f"SunnyPT签到：登录请求 HTTP {response.status_code} 耗时={time.time() - started:.2f}s")
        if response.status_code != 200:
            detail = str(response.text or "")[:160]
            logger.warning(f"SunnyPT签到：登录失败 HTTP {response.status_code} {detail}")
            lowered = detail.lower()
            if code and any(word in lowered for word in ("code", "otp", "2fa", "验证码", "two-factor")):
                logger.warning("SunnyPT签到：登录被二次验证拒绝，请检查 2FA Secret 是否正确、设备时间是否同步")
            return ""
        session_cookie = response.cookies.get("AuthSession")
        if not session_cookie:
            logger.warning("SunnyPT签到：登录响应未返回 AuthSession Cookie")
            return ""
        decoded = self._decodeJwt(session_cookie)
        access_token = str(decoded.get("accessToken") or "")
        if not access_token:
            logger.warning("SunnyPT签到：AuthSession 中未找到 accessToken 字段")
            return ""
        expiry = self._tokenExpiry(access_token) or self._tokenExpiry(session_cookie)
        self.save_data("sunny_token", access_token)
        self.save_data("sunny_token_exp", expiry)
        if expiry:
            logger.info("SunnyPT签到：登录成功，accessToken 有效期至 %s",
                        datetime.fromtimestamp(expiry, ZONE).strftime("%Y-%m-%d %H:%M"))
        else:
            logger.info(f"SunnyPT签到：登录成功，已获取 accessToken（{access_token[:12]}…，无 exp 字段）")
        return access_token

    def _tokenExpiry(self, token: str) -> int:
        payload = self._decodeJwt(token or "")
        try:
            return int(payload.get("exp") or 0)
        except (TypeError, ValueError):
            return 0

    def _fetchUserInfo(self, token: str) -> Dict[str, Any]:
        if not token:
            return {}
        headers = {**self._browserHeaders(), "authorization": f"Bearer {token}"}
        started = time.time()
        try:
            response = requests.get(USER_INFO_URL, headers=headers, proxies=self._proxy_map(), timeout=30)
        except Exception as error:
            logger.warning(f"SunnyPT签到：读取用户信息异常 {type(error).__name__}: {error}")
            return {}
        if response.status_code != 200:
            logger.warning(f"SunnyPT签到：读取用户信息 HTTP {response.status_code}")
            return {}
        try:
            body = response.json()
        except ValueError:
            logger.warning("SunnyPT签到：用户信息响应不是 JSON")
            return {}
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        medals = data.get("medal_wear_list")
        session = {
            "uid": _pick(data, ("id", "uid")),
            "username": str(_pick(data, ("username", "name", "nickname", "userName")) or ""),
            "email": str(_pick(data, ("email",)) or ""),
            "userClass": _pick(data, ("class",)),
            "points": _number(_pick(data, ("seed_bonus",))),
            "seedPoints": _pick(data, ("seed_points",)),
            "seedBonus": _pick(data, ("seed_bonus",)),
            "ratio": _pick(data, ("ratio",)),
            "uploaded": _pick(data, ("uploaded",)),
            "downloaded": _pick(data, ("downloaded",)),
            "realUploaded": _pick(data, ("real_uploaded",)),
            "realDownloaded": _pick(data, ("real_downloaded",)),
            "seedingRatio": _pick(data, ("seeding_leeching_ratio",)),
            "seedingTime": _pick(data, ("seeding_time",)),
            "leechingTime": _pick(data, ("leeching_time",)),
            "seedingCount": _pick(data, ("upload_num",)),
            "seedingSize": _pick(data, ("seeding_size",)),
            "invites": _pick(data, ("invites",)),
            "temporaryInvites": _pick(data, ("temporary_invites",)),
            "medalCount": len(medals) if isinstance(medals, list) else None,
            "addedAt": self._epoch(_pick(data, ("added",))),
            "lastLogin": self._epoch(_pick(data, ("last_login",))),
            "lastAccess": self._epoch(_pick(data, ("last_access",))),
            "rainbowUntil": self._epoch(_pick(data, ("rainbow_deadline",))),
            "vipUntil": self._epoch(_pick(data, ("vip_until",))),
            "signIn": _pick(data, ("sign_in",)),
            "days": _pick(data, ("days", "continuous_days", "continuous", "signInDays")),
            "totalDays": _pick(data, ("total_days", "total", "totalSignDays")),
            "checkedToday": self._checkedFlag(data),
            "tokenValid": True,
            "checkedAt": _now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        logger.info(f"SunnyPT签到：用户信息 账号={session['username'] or '-'} UID={session['uid']} "
                    f"等级={session['userClass']} 做种={session['seedingCount']} 个 "
                    f"分享率={session['ratio']} 耗时={time.time() - started:.2f}s")
        return session

    @staticmethod
    def _epoch(value: Any) -> str:
        """站点用秒级时间戳，0 表示没有该特权。"""
        try:
            stamp = int(value or 0)
        except (TypeError, ValueError):
            return ""
        if stamp <= 0:
            return ""
        return datetime.fromtimestamp(stamp, ZONE).strftime("%Y-%m-%d %H:%M")

    def _fetchAttendance(self, token: str) -> Dict[str, Any]:
        """出勤状态：连续/累计天数、魔力、补签卡、今日是否已签。"""
        if not token:
            return {}
        headers = {**self._browserHeaders(), "authorization": f"Bearer {token}"}
        try:
            response = requests.get(ATTENDANCE_URL, headers=headers, proxies=self._proxy_map(), timeout=30)
        except Exception as error:
            logger.warning(f"SunnyPT签到：读取出勤状态异常 {type(error).__name__}: {error}")
            return {}
        if response.status_code != 200:
            logger.warning(f"SunnyPT签到：出勤状态 HTTP {response.status_code}")
            return {}
        try:
            body = response.json()
        except ValueError:
            logger.warning("SunnyPT签到：出勤状态响应不是 JSON")
            return {}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        if not data:
            logger.warning(f"SunnyPT签到：出勤状态无数据 {str(body)[:120]}")
            return {}
        attendance = {
            "checkedToday": bool(data.get("checked_in")),
            "days": _int(data.get("days"), None),
            "totalDays": _int(data.get("total_days"), None),
            "todayPoints": _int(data.get("points"), None),
            "makeupCards": _int(data.get("makeup_cards"), None),
            "streakBonuses": data.get("streak_bonuses") if isinstance(data.get("streak_bonuses"), list) else [],
        }
        logger.info(f"SunnyPT签到：[数据] 出勤 已签={attendance['checkedToday']} 连续={attendance['days']} 天 "
                    f"累计={attendance['totalDays']} 天 今日魔力={attendance['todayPoints']} "
                    f"补签卡={attendance['makeupCards']}")
        return attendance

    @staticmethod
    def _checkedFlag(data: Any) -> Optional[bool]:
        value = _pick(data, ("checkedToday", "checked_in", "signed", "isSigned", "attendance"))
        if isinstance(value, bool):
            return value
        if value is None:
            return None
        return bool(value)

    def _ensureToken(self) -> str:
        """配置里的 Token 最优先；缓存的 Token 距过期还早则直接复用，否则探活或重新登录。"""
        configured = self._config.get("token") or ""
        token = configured or str(self.get_data("sunny_token") or "")
        if not token:
            logger.info("SunnyPT签到：没有可用 Token，使用账号密码登录换取")
            return self._login()
        expiry = 0 if configured else int(self.get_data("sunny_token_exp") or 0)
        remaining = expiry - int(time.time()) if expiry else 0
        if remaining > TOKEN_RENEW_WINDOW:
            logger.info(f"SunnyPT签到：Token 剩余 {remaining // 60} 分钟，直接复用（不探活）")
            return token
        if self._fetchUserInfo(token):
            logger.info("SunnyPT签到：Token 探活通过，继续复用")
            return token
        logger.info("SunnyPT签到：Token 已失效或临近过期，重新登录换取")
        return self._login()

    # ------------------------------------------------------------------ 签到

    def _checkin(self, token: str) -> Dict[str, Any]:
        headers = {**self._browserHeaders(), "authorization": f"Bearer {token}",
                   "sec-fetch-site": "same-site"}
        started = time.time()
        try:
            response = requests.post(CHECKIN_URL, headers=headers, data=b"",
                                     proxies=self._proxy_map(), timeout=30)
        except Exception as error:
            logger.warning(f"SunnyPT签到：签到请求异常 {type(error).__name__}: {error}")
            return {"status": "failed", "message": f"{type(error).__name__}: {error}"}
        text = response.text or ""
        logger.info(f"SunnyPT签到：签到请求 HTTP {response.status_code} {len(text)}B "
                    f"耗时={time.time() - started:.2f}s 响应={text[:160]}")
        try:
            body = response.json()
        except ValueError:
            return {"status": "failed", "message": f"响应格式异常 HTTP {response.status_code}"}
        code = body.get("code")
        message = str(body.get("msg") or body.get("message") or "").strip()
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        if code == 0:
            return {"status": "success", "message": message or "签到成功", **self._rewardParts(data, message)}
        if code == ALREADY_CHECKED_CODE:
            return {"status": "already", "message": message or "今日已签到", **self._rewardParts(data, message)}
        logger.warning(f"SunnyPT签到：签到失败 code={code} message={message}")
        return {"status": "failed", "message": message or f"签到失败 code={code}"}

    @staticmethod
    def _rewardParts(data: Dict[str, Any], message: str) -> Dict[str, Any]:
        points = _pick(data, ("points", "point"))
        days = _pick(data, ("days", "continuous_days", "continuous"))
        total_days = _pick(data, ("total_days", "total"))
        rank = _pick(data, ("rank",))
        total_users = _pick(data, ("total_users",))
        return {"points": _int(points, None) if points is not None else None,
                "days": _int(days, None) if days is not None else None,
                "totalDays": _int(total_days, None) if total_days is not None else None,
                "rank": _int(rank, None) if rank is not None else None,
                "totalUsers": _int(total_users, None) if total_users is not None else None}

    # ------------------------------------------------------------------ 任务

    def _run_task(self, manual: bool = False) -> Dict[str, Any]:
        started = time.time()
        today = _now().strftime("%Y-%m-%d")
        logger.info(f"SunnyPT签到：[决策] 触发={'手动' if manual else '定时'} 通知={'开' if self._config.get('notify') else '关'} "
                    f"代理={'开' if self._config.get('use_proxy') else '关'} 账号={self._config.get('username') or '-'}")
        if not self._config.get("username") and not self._config.get("token"):
            return self._fail("未配置账号密码，也没有可用的 Token")

        with self._lock:
            if not manual:
                if self.shouldSkipForToday():
                    state = self._checkinState()
                    logger.info(f"SunnyPT签到：[静默] 今日已完成（{state['completedDate']}），不再请求任何接口")
                    return {"ok": True, "status": "silent", "message": "今日已完成，静默跳过"}
                if self.shouldWaitForRetry():
                    state = self._checkinState()
                    self._saveCheckinState(skipRemaining=state["skipRemaining"] - 1)
                    logger.info(f"SunnyPT签到：[退避] 连续失败 {state['failureCount']} 次，跳过本次触发"
                                f"（剩余 {state['skipRemaining'] - 1} 次）")
                    return {"ok": False, "status": "skipped", "message": "失败退避中，跳过本次触发"}

            try:
                token = self._ensureToken()
            except Exception as error:
                return self._fail(f"获取 Token 失败 {type(error).__name__}: {error}")
            if not token:
                return self._fail("登录失败，未能获取 accessToken")

            logger.info("SunnyPT签到：[2/5] 查询出勤状态 GET /api/v1/attendance/status")
            attendance = self._fetchAttendance(token)
            self._saveCheckinState(lastRunAt=int(time.time()))
            if attendance.get("checkedToday"):
                if not manual and not self.shouldAcceptAlready(attendance):
                    logger.info("SunnyPT签到：[日界] 站点仍按昨日计（连续天数未变化），"
                                "等本地 08:10 之后再确认，本次不发签到请求")
                    return {"ok": False, "status": "waiting", "message": "站点日界未切换，等待确认"}
                result = {"status": "already", "message": "今日已签到"}
            else:
                logger.info("SunnyPT签到：[3/5] 提交签到 POST /api/v1/attendance/check-in")
                result = self._checkin(token)
                attendance = self._fetchAttendance(token) or attendance

            ok = result.get("status") in COMPLETED_STATUSES and (
                attendance.get("checkedToday") is not False)
            session = self._mergeSession(attendance, result)
            record = {
                "time": _now().strftime("%Y-%m-%d %H:%M:%S"),
                "date": today,
                "status": result.get("status"),
                "message": result.get("message"),
                "points": session.get("todayPoints"),
                "days": session.get("days"),
                "totalDays": session.get("totalDays"),
                "balance": session.get("points"),
                "username": session.get("username"),
            }
            session["error"] = "" if ok else str(result.get("message") or "")
            self._saveSnapshot(session)
            self._upsertDailyRecord(record)

            if ok:
                self.markCompleted(session.get("days"))
            else:
                self.markFailure()
            self._saveCheckinState(lastRunAt=int(time.time()))

            logger.info(f"SunnyPT签到：[5/5] 执行结束 账号={session.get('username') or '-'} 结果={record['status']} "
                        f"{record['message']} 今日魔力={session.get('todayPoints')} 当前魔力={session.get('points')} "
                        f"耗时={time.time() - started:.2f}s")
            if self._config.get("notify"):
                self._notifyOnce(bool(ok), result, session)
            return {"ok": bool(ok), "status": record["status"], "message": record["message"], "data": record}

    def _mergeSession(self, attendance: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
        session = dict(self.get_data("sunny_session") or {})
        if not session.get("username"):
            session.update(self._fetchUserInfo(str(self.get_data("sunny_token") or "")) or {})
        for key in ("days", "totalDays", "makeupCards"):
            if attendance.get(key) is not None:
                session[key] = attendance[key]
        if attendance.get("checkedToday") is not None:
            session["checkedToday"] = attendance["checkedToday"]
        todayPoints = attendance.get("todayPoints")
        if todayPoints is None:
            todayPoints = result.get("points")
        if todayPoints is not None:
            session["todayPoints"] = todayPoints
        session["loginAt"] = _now().strftime("%Y-%m-%d %H:%M:%S")
        session["tokenValid"] = True
        return session

    def _upsertDailyRecord(self, record: Dict[str, Any]):
        """一天只保留一条记录：同日的旧记录合并成一条，成功状态不会被后续失败覆盖。"""
        rows = self._history("sunny_history")
        sameDay = [row for row in rows if str(row.get("date") or "") == record["date"]]
        others = [row for row in rows if str(row.get("date") or "") != record["date"]]

        merged: Dict[str, Any] = {}
        for row in sameDay:
            for key, value in row.items():
                if value not in (None, ""):
                    merged[key] = value
        alreadyCompleted = merged.get("status") in COMPLETED_STATUSES
        incomingCompleted = record.get("status") in COMPLETED_STATUSES
        if alreadyCompleted and not incomingCompleted:
            record = {key: value for key, value in record.items() if key in ("error",)}
        for key, value in record.items():
            if value not in (None, "") or key not in merged:
                merged[key] = value
        if alreadyCompleted and not incomingCompleted:
            merged["status"] = "already" if merged.get("status") == "already" else "success"
        elif "success" in (merged.get("status"), record.get("status")):
            merged["status"] = "success"

        others.append(merged)
        others.sort(key=lambda row: str(row.get("time") or ""))
        self.save_data("sunny_history", others[-200:])

    def _fail(self, message: str) -> Dict[str, Any]:
        logger.warning(f"SunnyPT签到：执行失败 {message}")
        self._append("sunny_history", {"time": _now().strftime("%Y-%m-%d %H:%M:%S"),
                                       "date": _now().strftime("%Y-%m-%d"),
                                       "status": "failed", "message": message})
        if self._config.get("notify"):
            self._notifyOnce(False, {"status": "failed", "message": message}, {"error": message})
        return {"ok": False, "status": "failed", "message": message}

    # ------------------------------------------------------------------ 存储

    def _checkinState(self) -> Dict[str, Any]:
        """当日完成标记与失败退避状态，用于「成功后接口全部静默」。"""
        state = self.get_data(CHECKIN_STATE_KEY) or {}
        if not isinstance(state, dict):
            state = {}
        return {
            "completedDate": str(state.get("completedDate") or ""),
            "completedAt": int(state.get("completedAt") or 0),
            "lastCompletedDays": state.get("lastCompletedDays"),
            "failureCount": int(state.get("failureCount") or 0),
            "skipRemaining": int(state.get("skipRemaining") or 0),
            "lastRunAt": int(state.get("lastRunAt") or 0),
        }

    def _saveCheckinState(self, **changes: Any) -> Dict[str, Any]:
        state = self._checkinState()
        state.update(changes)
        self.save_data(CHECKIN_STATE_KEY, state)
        return state

    def shouldSkipForToday(self) -> bool:
        return self._checkinState()["completedDate"] == _now().strftime("%Y-%m-%d")

    def shouldWaitForRetry(self) -> bool:
        return self._checkinState()["skipRemaining"] > 0

    def markCompleted(self, continuousDays: Any):
        self._saveCheckinState(completedDate=_now().strftime("%Y-%m-%d"),
                               completedAt=int(time.time()),
                               lastCompletedDays=continuousDays,
                               failureCount=0,
                               skipRemaining=0)

    def markFailure(self):
        state = self._checkinState()
        failureCount = state["failureCount"] + 1
        skipTriggers = min(2 ** (failureCount - 1), MAX_SKIP_TRIGGERS)
        self._saveCheckinState(failureCount=failureCount, skipRemaining=skipTriggers)
        logger.warning(f"SunnyPT签到：连续失败 {failureCount} 次，接下来跳过 {skipTriggers} 次触发")

    def resetCompleted(self, reason: str):
        state = self._checkinState()
        if not state["completedDate"]:
            return
        self._saveCheckinState(completedDate="", completedAt=0)
        logger.info(f"SunnyPT签到：清除今日完成标记（{reason}），下次定时执行会补签")

    def shouldAcceptAlready(self, attendance: Dict[str, Any]) -> bool:
        """站点可能按 UTC 换日：北京 0 点拿到「已签」未必是今天那次。

        连续天数比上次完成时更大说明站点已经跨日记录；否则等本地 08:10 之后一律认。
        """
        continuousDays = attendance.get("days")
        lastCompletedDays = self._checkinState()["lastCompletedDays"]
        if continuousDays is not None and lastCompletedDays is not None:
            try:
                if int(continuousDays) > int(lastCompletedDays):
                    return True
            except (TypeError, ValueError):
                pass
        moment = _now()
        return moment.hour > DAY_BOUNDARY_HOUR or (
            moment.hour == DAY_BOUNDARY_HOUR and moment.minute >= DAY_BOUNDARY_MINUTE)

    def _saveSnapshot(self, session: Dict[str, Any]):
        session["updated_at"] = _now().strftime("%Y-%m-%d %H:%M:%S")
        self.save_data("sunny_snapshot", {"session": session, "updated_at": session["updated_at"]})
        self.save_data("sunny_session", session)

    def _history(self, key: str) -> List[Dict[str, Any]]:
        rows = self.get_data(key) or []
        if not isinstance(rows, list):
            return []
        cutoff = (_now() - timedelta(days=int(self._config.get("history_days") or 30))).date()
        kept = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            moment = str(row.get("date") or row.get("time") or "")[:10]
            try:
                if datetime.strptime(moment, "%Y-%m-%d").date() < cutoff:
                    continue
            except ValueError:
                pass
            if not self._isMeaningfulRecord(row):
                continue
            kept.append(row)
        if len(kept) != len(rows):
            self.save_data(key, kept)
        return kept[-200:]

    @staticmethod
    def _isMeaningfulRecord(row: Dict[str, Any]) -> bool:
        """只保留有信息量的记录：失败留痕，成功/已签必须带数值。"""
        status = str(row.get("status") or "")
        if status not in MEANINGFUL_STATUSES:
            return False
        if status == "failed":
            return True
        return any(row.get(key) not in (None, "") for key in ("points", "days", "totalDays", "balance"))

    def _append(self, key: str, record: Dict[str, Any]):
        rows = self._history(key)
        rows.append(record)
        self.save_data(key, rows[-200:])

    # ------------------------------------------------------------------ 通知

    def _notifyOnce(self, ok: bool, result: Dict[str, Any], session: Dict[str, Any]):
        today = _now().strftime("%Y-%m-%d")
        key = "sunny_notified_ok" if ok else "sunny_notified_fail"
        if str(self.get_data(key) or "") == today:
            logger.info(f"SunnyPT签到：[通知] 今日{'成功' if ok else '失败'}通知已发送过，跳过")
            return
        if self._notify(result, session):
            self.save_data(key, today)
            logger.info(f"SunnyPT签到：[通知] 今日首条{'成功' if ok else '失败'}通知已发送")

    @staticmethod
    def _short(value: Any, limit: int = 22) -> str:
        text = " ".join(str(value or "").split())
        return text if len(text) <= limit else text[: limit - 1] + "…"

    def _notify(self, result: Dict[str, Any], session: Dict[str, Any]) -> bool:
        status = result.get("status")
        icon = {"success": "✅", "already": "🟡", "failed": "⚠️"}.get(status, "•")
        points = session.get("points")
        today_points = session.get("todayPoints")
        days = session.get("days")
        total_days = session.get("totalDays")
        cards = session.get("makeupCards")
        level = session.get("userClass")
        lines = [
            f"🌞 SunnyPT {_now().strftime('%m-%d %H:%M')}",
            f"👤 {self._short(session.get('username') or '未读取', 12)}"
            f"{(' Lv' + str(level)) if level else ''}",
            f"📅 今日签到 {icon} {self._short(result.get('message') or status, 16)}"
            f"{(' +' + str(today_points)) if today_points is not None else ''}",
            f"💰 魔力 {points if points is not None else '—'}"
            f" · 连续 {days if days is not None else '—'} 天",
            f"📈 累计 {total_days if total_days is not None else '—'} 天"
            f" · 补签卡 {cards if cards is not None else '—'} 张",
        ]
        kwargs = {"channel": NotificationChannel.Web, "mtype": MessageType.Plugin,
                  "title": "SunnyPT · 今日签到成功" if result.get("status") in COMPLETED_STATUSES
                  else "SunnyPT · 签到未完成",
                  "text": "\n".join(lines)}
        try:
            kwargs["icon"] = self._iconUrl()
        except Exception:
            pass
        try:
            self.post_message(**kwargs)
            logger.info(f"SunnyPT签到：[通知] 已发送 共{len(lines)}行")
            return True
        except Exception as error:
            logger.error(f"SunnyPT签到：[通知] 发送失败 {type(error).__name__}: {error}")
            return False

    def _iconUrl(self) -> str:
        base = os.path.dirname(os.path.abspath(__file__))
        plugin_dir = os.path.basename(base)
        candidates = sorted(glob.glob(os.path.join(base, "dist", "*", "sunny.png")), key=os.path.getmtime, reverse=True)
        relative = [os.path.relpath(item, base).replace(os.sep, "/") for item in candidates]
        relative.extend(["sunny.png", "icon.png"])
        for item in relative:
            try:
                return settings.MP_DOMAIN(f"api/v1/plugin/file/{plugin_dir}/{item}")
            except Exception:
                continue
        return ICON_URL

    # ------------------------------------------------------------------ 表单

    def stop_service(self) -> None:
        return None

    def get_form(self):
        return [
            {"component": "VSwitch", "props": {"model": "enabled", "title": "启用插件"}},
            {"component": "VSwitch", "props": {"model": "notify", "title": "发送结果通知"}},
            {"component": "VSwitch", "props": {"model": "use_proxy", "title": "使用系统代理"}},
            {"component": "VTextField", "props": {"model": "username", "title": "用户名"}},
            {"component": "VTextField", "props": {"model": "password", "title": "密码", "type": "password"}},
            {"component": "VTextField", "props": {"model": "totp_secret", "title": "2FA Secret（可选）", "type": "password", "placeholder": "开启谷歌验证时填写，留空则登录不填 code"}},
            {"component": "VTextField", "props": {"model": "token", "title": "Token（可选）", "type": "password", "placeholder": "留空则用账号密码自动登录"}},
            {"component": "VTextField", "props": {"model": "cron", "title": "执行周期", "placeholder": DEFAULT_CRON}},
            {"component": "VTextField", "props": {"model": "history_days", "title": "记录保留天数", "type": "number"}},
        ], dict(self._config)

    def get_page(self):
        return []

    @staticmethod
    def get_render_mode():
        base = os.path.dirname(__file__)
        entry = os.path.join(base, "dist", "assets_sunny100", "remoteEntry.js")
        if os.path.isfile(entry):
            return ("vue", "dist/assets_sunny100")
        candidates = glob.glob(os.path.join(base, "dist", "*", "remoteEntry.js"))
        if candidates:
            newest = max(candidates, key=os.path.getmtime)
            return ("vue", os.path.relpath(os.path.dirname(newest), base).replace(os.sep, "/"))
        return ("vuetify", None)