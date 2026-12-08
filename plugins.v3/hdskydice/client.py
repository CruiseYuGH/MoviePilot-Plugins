"""HDSky `forumid=71`（掷骰子）版块的解析与请求客户端。

- 列表页解析当前轮 / 历史轮次标题
- 主题页解析正文结果（列表标题还没更新时兜底）
- 回帖下注（body 形如 `大 1000`）

HTTP 走宿主自带的 `httpx2`（V3 的 HTTP 客户端），拿不到时退回 `httpx`，
两者接口一致，这里只用到最基础的 get / post。
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from typing import Optional

BASE_URL = "https://hdsky.me"
LIST_URL = BASE_URL + "/forums.php?action=viewforum&forumid=71"
POST_URL = BASE_URL + "/forums.php?action=post"
TOPIC_URL = BASE_URL + "/forums.php?action=viewtopic&forumid=71&topicid={topicid}"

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


def infer_kind(dice: tuple[int, int, int] | None) -> Optional[str]:
    """根据三颗骰子推断形态（用于历史数据缺 kind 时补齐）。"""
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


@dataclass
class Topic:
    """列表页 / 主题页里的一轮开奖。"""

    topicid: int
    title: str
    draw_time: Optional[datetime] = None
    kind: Optional[str] = None
    dice: Optional[tuple[int, int, int]] = None
    pending: bool = False
    exists: bool = True

    @property
    def has_result(self) -> bool:
        return bool(self.kind and self.dice)

    @property
    def draw_time_text(self) -> Optional[str]:
        return self.draw_time.strftime(TIME_FMT) if self.draw_time else None

    def to_dict(self) -> dict:
        return {
            "topicid": self.topicid,
            "title": self.title,
            "draw_time": self.draw_time_text,
            "kind": self.kind,
            "dice": list(self.dice) if self.dice else None,
            "pending": self.pending,
            "has_result": self.has_result,
        }


def parse_title(text: str, topicid: int = 0) -> Optional[Topic]:
    """解析一个标题文本，非开奖主题返回 None。"""
    clean = normalize(text)
    if not clean.startswith("本轮开奖时间"):
        return None

    topic = Topic(topicid=topicid, title=clean)
    time_match = TITLE_TIME_RE.search(clean)
    if time_match:
        topic.draw_time = parse_draw_time(time_match.group(1))

    result_match = RESULT_RE.search(clean)
    if result_match:
        topic.kind = result_match.group(1)
        topic.dice = (
            int(result_match.group(2)),
            int(result_match.group(3)),
            int(result_match.group(4)),
        )
    elif "待定" in clean or "等待您的下注" in clean or not time_match:
        topic.pending = topic.draw_time is None

    return topic


def parse_list_page(html: str) -> list[Topic]:
    """解析版块列表页，返回所有「本轮开奖时间」主题（按 topicid 倒序）。"""
    topics: dict[int, Topic] = {}
    for match in LINK_RE.finditer(html):
        href = unescape(match.group(1))
        id_match = re.search(r"topicid=(\d+)", href)
        if not id_match:
            continue
        topicid = int(id_match.group(1))
        text = strip_tags(match.group(2))
        topic = parse_title(text, topicid)
        if topic is None:
            continue
        # 同一个 topicid 可能出现多次（标题 + 分页链接），保留信息最全的一条
        existing = topics.get(topicid)
        if existing is None or _score(topic) > _score(existing):
            topics[topicid] = topic
    return sorted(topics.values(), key=lambda item: item.topicid, reverse=True)


def _score(topic: Topic) -> int:
    return (2 if topic.has_result else 0) + (1 if topic.draw_time else 0)


def parse_topic_page(html: str, topicid: int) -> Topic:
    """解析单个主题页：标题优先，正文「本轮开奖:」兜底。"""
    exists = "查看主题" in html
    title_text = ""
    title_match = TOPIC_TITLE_RE.search(html)
    if title_match:
        title_text = normalize(title_match.group(1))

    topic = parse_title(title_text, topicid) or Topic(topicid=topicid, title=title_text)
    topic.exists = exists

    if not topic.has_result:
        text = strip_tags(html)
        body_match = BODY_RESULT_RE.search(text)
        if body_match:
            dice = (int(body_match.group(1)), int(body_match.group(2)), int(body_match.group(3)))
            kind = body_match.group(4) or infer_kind(dice)
            topic.dice = dice
            topic.kind = kind if kind in OPTIONS else infer_kind(dice)

    if topic.draw_time is None:
        time_match = TITLE_TIME_RE.search(strip_tags(html))
        if time_match:
            topic.draw_time = parse_draw_time(time_match.group(1))

    return topic


def validate_amount(text: str) -> str:
    """校验并规范化下注金额（支持 1000 / 1w / 1.5w）。"""
    value = (text or "").strip().lower().replace(",", "")
    if not value:
        raise ValueError("金额不能为空")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(w?)", value)
    if not match:
        raise ValueError("金额格式应为数字，或 1w / 1.5w 这种写法")
    number = float(match.group(1))
    if number <= 0:
        raise ValueError("金额必须大于 0")
    if match.group(2) == "w":
        number *= 10000
    if number != int(number):
        raise ValueError("金额必须是整数")
    return f"{int(number)}"


def build_body(option: str, amount_text: str) -> str:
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
    """带全局限速的同步客户端，供后台线程使用。"""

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
        # UA 与站点地址可由站点管理提供，留空则用内置默认值
        self.user_agent = (ua or "").strip() or DEFAULT_UA
        self.base_url = ((base_url or "").strip() or BASE_URL).rstrip("/")
        self._lock = threading.Lock()
        self._client = None
        self._client_key: Optional[tuple] = None

    @property
    def list_url(self) -> str:
        return f"{self.base_url}/forums.php?action=viewforum&forumid=71"

    @property
    def post_url(self) -> str:
        return f"{self.base_url}/forums.php?action=post"

    def topic_url(self, topicid: int) -> str:
        return f"{self.base_url}/forums.php?action=viewtopic&forumid=71&topicid={topicid}"

    # ---------------- 基础请求 ----------------

    def _headers(self, referer: Optional[str] = None) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer or self.list_url,
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    def _http(self):
        """惰性创建 httpx 客户端；代理参数在不同版本里名字不同，逐个试。"""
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
            else:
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
        if not self.min_interval:
            return
        with self._lock:
            elapsed = time.time() - getattr(self, "_last_request_at", 0.0)
            last = getattr(self, "_last_request_at", 0.0)
            wait = self.min_interval - elapsed if last and elapsed < self.min_interval else 0
            self._last_request_at = time.time() + wait
        if wait:
            time.sleep(wait)

    def _request(
        self,
        url: str,
        data: Optional[dict] = None,
        referer: Optional[str] = None,
    ) -> tuple[int, str]:
        self._throttle()
        try:
            response = self._http().request(
                "POST" if data is not None else "GET",
                url,
                data=data,
                headers=self._headers(referer),
            )
        except Exception as error:  # noqa: BLE001 - 网络异常统一转成 HdskyError
            raise HdskyError(f"网络错误: {type(error).__name__}: {error}") from error
        return response.status_code, response.text

    # ---------------- 业务接口 ----------------

    def fetch_list(self, page: int = 0) -> list[Topic]:
        url = f"{self.list_url}&page={page}"
        status, html = self._request(url)
        if status != 200:
            raise HdskyError(f"列表页返回 HTTP {status}")
        if "viewtopic" not in html:
            raise HdskyError("列表页内容异常（可能 Cookie 已失效）")
        return parse_list_page(html)

    def fetch_topic(self, topicid: int) -> Topic:
        status, html = self._request(self.topic_url(topicid))
        if status != 200:
            raise HdskyError(f"主题页返回 HTTP {status}")
        return parse_topic_page(html, topicid)

    def reply(self, topicid: int, body: str) -> dict:
        """回帖下注，body 形如 `大 1000`。"""
        referer = self.topic_url(topicid)
        try:
            status, html = self._request(
                self.post_url,
                data={"id": str(topicid), "type": "reply", "body": body},
                referer=referer,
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
        for keyword in ("太快", "不能", "禁止", "无权", "错误", "失败", "不足以", "上限", "锁定"):
            index = page_text.find(keyword)
            if index >= 0:
                hint = page_text[max(0, index - 30) : index + 60]
                break
        message = f"HTTP {status}" + (f" · {hint}" if hint else "")
        return {"ok": False, "status": status, "message": message}

    def check_login(self) -> dict:
        try:
            status, html = self._request(self.list_url)
        except HdskyError as error:
            return {"ok": False, "message": str(error)}
        if status != 200:
            return {"ok": False, "message": f"HTTP {status}"}
        logged_in = "logout.php" in html and "viewtopic" in html
        return {
            "ok": bool(logged_in),
            "message": "Cookie 有效" if logged_in else "Cookie 可能已失效（未检测到登录态）",
        }
