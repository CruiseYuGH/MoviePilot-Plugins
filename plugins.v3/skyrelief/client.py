"""HDSky 救济金流程用到的站点请求。

只做四件事：读魔力、找当前可下注的轮次、等某一轮开奖、回帖（下注 / 领救济金）。
下注规则与 HdskyDice 插件一致：在 `forumid=71` 的轮次主题下回帖，正文形如 `豹子 100000`。

HTTP 走宿主自带的 `httpx2`（V3 的 HTTP 客户端），取不到时退回 `httpx`。
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from typing import Any, Optional

BASE_URL = "https://hdsky.me"

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)

TIME_FMT = "%Y-%m-%d %H:%M:%S"
OPTIONS = ("大", "小", "顺子", "豹子")

# 本轮开奖时间: 2026-10-29 09:36:11
TITLE_TIME_RE = re.compile(
    r"本轮开奖时间\s*[:：]\s*(\d{4}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}:\d{2})"
)
# 【 大 6,3,2 】 / 【 豹子 6,6,6 】
RESULT_RE = re.compile(
    r"【\s*(大|小|顺子|豹子)\s*[,，]?\s*([1-6])\s*[,，]\s*([1-6])\s*[,，]\s*([1-6])\s*】"
)
# 正文：本轮开奖: 4,5,4 大
BODY_RESULT_RE = re.compile(
    r"本轮开奖(?!时间)\s*[:：]\s*([1-6])\s*[,，]\s*([1-6])\s*[,，]\s*([1-6])\s*"
    r"(?:([大|小|顺子|豹子]{1,4}))?"
)
LINK_RE = re.compile(r'<a\s+[^>]*href="([^"]*viewtopic[^"]*)"[^>]*>(.*?)</a>', re.S | re.I)
TOPIC_TITLE_RE = re.compile(r"查看主题\s+(?:&quot;|\")(.+?)(?:&quot;|\")", re.S)

# 魔力显示各站皮肤写法略有差别，多套几个兜底：
#   魔力值 [使用]: 1,234,567.8    /    魔力值 </a> : <b>1,234,567.8</b>
BONUS_PATTERNS = (
    re.compile(r"魔力值\s*(?:\[[^\]]{0,24}\])?[^0-9]{0,32}([\d][\d,]*(?:\.\d+)?)"),
    re.compile(r"魔力值[^0-9]{0,64}?([\d][\d,]*(?:\.\d+)?)"),
    re.compile(r"mybonus\.php[^>]*>[^<]{0,16}</a>[^0-9]{0,32}([\d][\d,]*(?:\.\d+)?)"),
)


class HdskyError(RuntimeError):
    """抓取或提交过程中的可预期错误。"""


def strip_tags(fragment: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", fragment)
    text = re.sub(r"(?s)<br\s*/?>", "\n", text)
    text = re.sub(r"(?s)</(p|div|td|tr|li|h[1-6])>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return unescape(text)


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", unescape(text)).strip()


def infer_kind(dice: Optional[tuple[int, int, int]]) -> Optional[str]:
    if not dice:
        return None
    a, b, c = dice
    if a == b == c:
        return "豹子"
    ordered = sorted(dice)
    if ordered[1] - ordered[0] == 1 and ordered[2] - ordered[1] == 1:
        return "顺子"
    return "大" if sum(dice) >= 11 else "小"


def parse_draw_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), TIME_FMT)
    except (ValueError, AttributeError):
        return None


def parse_bonus(html: str) -> Optional[float]:
    """从 index.php / mybonus.php 里抠出魔力值；抠不到返回 None。"""
    if not html:
        return None
    texts = [strip_tags(html), html]

    # 未登录页面（login.php / 让输入账号密码）直接放弃，避免把其它数字当魔力
    lowered = html.lower()
    if "login.php" in lowered and "logout.php" not in lowered:
        return None

    for text in texts:
        for pattern in BONUS_PATTERNS:
            match = pattern.search(text)
            if not match:
                continue
            raw = match.group(1).replace(",", "").strip()
            try:
                value = float(raw)
            except ValueError:
                continue
            if value >= 0:
                return value
    return None


@dataclass
class Round:
    """掷骰子版块里的一轮。"""

    topicid: int
    title: str
    draw_time: Optional[datetime] = None
    kind: Optional[str] = None
    dice: Optional[tuple[int, int, int]] = None
    pending: bool = False

    @property
    def has_result(self) -> bool:
        return bool(self.kind and self.dice)

    @property
    def draw_time_text(self) -> Optional[str]:
        return self.draw_time.strftime(TIME_FMT) if self.draw_time else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "topicid": self.topicid,
            "title": self.title,
            "draw_time": self.draw_time_text,
            "kind": self.kind,
            "dice": list(self.dice) if self.dice else None,
            "has_result": self.has_result,
        }


def parse_title(text: str, topicid: int = 0) -> Optional[Round]:
    clean = normalize(text)
    if not clean.startswith("本轮开奖时间"):
        return None

    round_ = Round(topicid=topicid, title=clean)
    time_match = TITLE_TIME_RE.search(clean)
    if time_match:
        round_.draw_time = parse_draw_time(time_match.group(1))

    result_match = RESULT_RE.search(clean)
    if result_match:
        round_.kind = result_match.group(1)
        round_.dice = (
            int(result_match.group(2)),
            int(result_match.group(3)),
            int(result_match.group(4)),
        )
    elif "待定" in clean or not time_match:
        round_.pending = round_.draw_time is None
    return round_


def parse_list_page(html: str) -> list[Round]:
    """解析版块列表页，返回「本轮开奖时间」主题，按 topicid 倒序。"""
    found: dict[int, Round] = {}
    for match in LINK_RE.finditer(html):
        href = unescape(match.group(1))
        id_match = re.search(r"topicid=(\d+)", href)
        if not id_match:
            continue
        topicid = int(id_match.group(1))
        parsed = parse_title(strip_tags(match.group(2)), topicid)
        if parsed is None:
            continue
        existing = found.get(topicid)
        if existing is None or _score(parsed) > _score(existing):
            found[topicid] = parsed
    return sorted(found.values(), key=lambda item: item.topicid, reverse=True)


def _score(round_: Round) -> int:
    return (2 if round_.has_result else 0) + (1 if round_.draw_time else 0)


def parse_topic_page(html: str, topicid: int) -> Round:
    """解析单个主题页：标题优先，正文「本轮开奖:」兜底。"""
    title_match = TOPIC_TITLE_RE.search(html)
    title_text = normalize(title_match.group(1)) if title_match else ""
    round_ = parse_title(title_text, topicid) or Round(topicid=topicid, title=title_text)

    if not round_.has_result:
        body_match = BODY_RESULT_RE.search(strip_tags(html))
        if body_match:
            dice = (int(body_match.group(1)), int(body_match.group(2)), int(body_match.group(3)))
            kind = body_match.group(4) or infer_kind(dice)
            round_.dice = dice
            round_.kind = kind if kind in OPTIONS else infer_kind(dice)

    if round_.draw_time is None:
        time_match = TITLE_TIME_RE.search(strip_tags(html))
        if time_match:
            round_.draw_time = parse_draw_time(time_match.group(1))
    return round_


def validate_amount(text: Any) -> str:
    """校验下注金额（支持 100000 / 10w / 1.5w）。"""
    value = str(text or "").strip().lower().replace(",", "")
    if not value:
        raise ValueError("金额不能为空")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(w?)", value)
    if not match:
        raise ValueError("金额格式应为数字，或 10w / 1.5w 这种写法")
    number = float(match.group(1))
    if number <= 0:
        raise ValueError("金额必须大于 0")
    if match.group(2) == "w":
        number *= 10000
    if number != int(number):
        raise ValueError("金额必须是整数")
    return f"{int(number)}"


def build_body(option: str, amount_text: Any) -> str:
    if option not in OPTIONS:
        raise ValueError(f"下注选项必须是 {', '.join(OPTIONS)}")
    return f"{option} {validate_amount(amount_text)}"


def _http_module():
    """优先用宿主的 httpx2，取不到（或版本不兼容）时退回 httpx。"""
    try:
        import httpx2  # type: ignore

        if hasattr(httpx2, "Client"):
            return httpx2
    except ImportError:
        pass

    import httpx

    return httpx


class HdskyClient:
    """同步客户端，只在后台线程里用，自带最小请求间隔。"""

    def __init__(
        self,
        cookie: str,
        timeout: float = 25.0,
        min_interval: float = 1.0,
        proxy: Optional[str] = None,
        ua: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> None:
        self.cookie = cookie or ""
        self.timeout = timeout
        self.min_interval = max(0.0, min_interval)
        self.proxy = (proxy or "").strip() or None
        self.user_agent = (ua or "").strip() or DEFAULT_UA
        self.base_url = ((base_url or "").strip() or BASE_URL).rstrip("/")
        self._lock = threading.Lock()
        self._client = None
        self._client_key: Optional[tuple] = None
        self._last_request_at = 0.0

    # ---------------- 地址 ----------------

    @property
    def index_url(self) -> str:
        return f"{self.base_url}/index.php"

    @property
    def bonus_url(self) -> str:
        return f"{self.base_url}/mybonus.php"

    @property
    def list_url(self) -> str:
        return f"{self.base_url}/forums.php?action=viewforum&forumid=71"

    @property
    def post_url(self) -> str:
        return f"{self.base_url}/forums.php?action=post"

    def topic_url(self, topicid: int) -> str:
        return f"{self.base_url}/forums.php?action=viewtopic&forumid=71&topicid={int(topicid)}"

    # ---------------- 基础请求 ----------------

    def _headers(self, referer: Optional[str] = None) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer or f"{self.base_url}/index.php",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    def _http(self):
        key = (self.proxy, self.timeout)
        with self._lock:
            if self._client is not None and self._client_key == key:
                return self._client
            module = _http_module()
            common = {"timeout": self.timeout, "follow_redirects": True}
            client = None
            if self.proxy:
                for option in ("proxy", "proxies"):
                    try:
                        client = module.Client(**{**common, option: self.proxy})
                        break
                    except TypeError:
                        continue
            if client is None:
                client = module.Client(**common)
            self._client = client
            self._client_key = key
            return client

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
            self._client_key = None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响流程
                pass

    def _throttle(self) -> None:
        wait = 0.0
        with self._lock:
            last = self._last_request_at
            if self.min_interval and last:
                elapsed = time.time() - last
                if elapsed < self.min_interval:
                    wait = self.min_interval - elapsed
            self._last_request_at = time.time() + wait
        if wait > 0:
            time.sleep(wait)

    def _request(self, url: str, data: Optional[dict] = None, referer: Optional[str] = None
                 ) -> tuple[int, str]:
        self._throttle()
        try:
            response = self._http().request(
                "POST" if data is not None else "GET", url, data=data, headers=self._headers(referer)
            )
        except Exception as error:  # noqa: BLE001 - 网络异常统一转成 HdskyError
            raise HdskyError(f"网络错误: {type(error).__name__}: {error}") from error
        return response.status_code, response.text

    # ---------------- 业务 ----------------

    def fetch_bonus(self) -> float:
        """读当前魔力。index.php 解析不到时退到 mybonus.php 再试一次。"""
        status, html = self._request(self.index_url)
        if status != 200:
            raise HdskyError(f"index.php 返回 HTTP {status}")
        value = parse_bonus(html)
        if value is not None:
            return value
        status, html = self._request(self.bonus_url)
        if status == 200:
            value = parse_bonus(html)
            if value is not None:
                return value
        raise HdskyError("读不到魔力值（Cookie 可能已失效，或页面结构变了）")

    def fetch_rounds(self) -> list[Round]:
        status, html = self._request(f"{self.list_url}&page=0")
        if status != 200:
            raise HdskyError(f"版块列表返回 HTTP {status}")
        if "viewtopic" not in html:
            raise HdskyError("版块列表内容异常（可能 Cookie 已失效）")
        return parse_list_page(html)

    def fetch_open_round(self) -> Optional[Round]:
        """当前还没开奖、且还能下注的那一轮。"""
        rounds = self.fetch_rounds()
        now = time.time()
        for round_ in rounds:
            if round_.has_result:
                continue
            if round_.draw_time and round_.draw_time.timestamp() <= now:
                continue  # 过了开奖时间，等结果
            return round_
        return None

    def fetch_round(self, topicid: int) -> Round:
        status, html = self._request(self.topic_url(topicid))
        if status != 200:
            raise HdskyError(f"主题页返回 HTTP {status}")
        return parse_topic_page(html, topicid)

    def reply(self, topicid: int, body: str) -> dict[str, Any]:
        """在指定主题下回帖（下注或领救济金）。"""
        try:
            status, html = self._request(
                self.post_url,
                data={"id": str(int(topicid)), "type": "reply", "body": body},
                referer=self.topic_url(topicid),
            )
        except HdskyError as error:
            return {"ok": False, "status": None, "message": str(error)}

        needle = re.sub(r"\s+", "", body)
        page_text = re.sub(r"\s+", "", strip_tags(html))
        if needle and needle in page_text:
            return {"ok": True, "status": status, "message": "已提交"}
        if status in (301, 302, 303):
            return {"ok": True, "status": status, "message": "已提交（跳转）"}

        hint = ""
        for keyword in ("太快", "不能", "禁止", "无权", "错误", "失败", "不足以", "上限", "锁定", "间隔"):
            index = page_text.find(keyword)
            if index >= 0:
                hint = page_text[max(0, index - 30): index + 60]
                break
        return {
            "ok": False,
            "status": status,
            "message": f"HTTP {status}" + (f" · {hint}" if hint else ""),
        }

    def check_login(self) -> dict[str, Any]:
        try:
            status, html = self._request(self.index_url)
        except HdskyError as error:
            return {"ok": False, "message": str(error)}
        if status != 200:
            return {"ok": False, "message": f"HTTP {status}"}
        bonus = parse_bonus(html)
        logged_in = "logout.php" in html and bonus is not None
        return {
            "ok": bool(logged_in),
            "message": "Cookie 有效" if logged_in else "Cookie 可能已失效（未检测到登录态或魔力值）",
            "bonus": bonus,
        }
