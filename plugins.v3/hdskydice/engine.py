"""后台执行引擎：开奖状态机 + 自动下注队列。

两个线程各自独立：

- `Monitor`   按 30 秒级精度跟随轮次，到了开奖时间就去抓结果
- `BetQueue`  每轮按策略排入若干条下注，到点逐条发出

配置通过 `apply_config()` 原地更新，插件保存配置后无需重启线程。
"""

from __future__ import annotations

import threading
import time
import traceback
from datetime import datetime
from typing import Any, Callable, Optional

from . import analytics
from .analytics import AmountOverflow, StrategyError
from .client import (
    HdskyClient,
    HdskyError,
    Topic,
    build_body,
    parse_draw_time,
    validate_amount,
)
from .store import TIME_FMT, Store, now_text

PHASE_TEXT = {
    "booting": "启动中",
    "no_cookie": "未配置 Cookie",
    "awaiting_open_time": "等待公布开奖时间",
    "awaiting_draw": "等待开奖",
    "fetching_result": "等待开奖结果",
    "awaiting_new_round": "等待新一轮",
    "error": "网络异常，稍后重试",
    "disabled": "插件未启用",
}

STATUS_TEXT = {
    "idle": "未开始",
    "running": "进行中",
    "stopped": "已停止",
    "done": "已完成",
}

STOP_TEXT = {
    "win": "已中奖停止",
    "rounds": "轮数已用完",
    "amount_limit": "金额超限停止",
    "manual": "手动结束",
}

Notifier = Callable[[str, str], None]


def _int(value: Any, fallback: int) -> int:
    try:
        return max(1, int(float(str(value))))
    except (TypeError, ValueError):
        return fallback


def _safe_int(value: Any, fallback: int) -> int:
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return fallback


def _safe_float(value: Any, fallback: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return fallback


def _bool_flag(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    try:
        return bool(int(value))
    except (TypeError, ValueError):
        return default


class Monitor(threading.Thread):
    """开奖轮次状态机。"""

    def __init__(self, store: Store, config: dict, notifier: Optional[Notifier] = None) -> None:
        super().__init__(name="hdskydice-monitor", daemon=True)
        self.store = store
        self.config = config
        self.notifier = notifier
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._client: Optional[HdskyClient] = None
        self._client_key: Optional[tuple] = None
        self._next_ts = 0.0
        self._current: Optional[Topic] = None
        self._phase = "booting"
        self._last_error: Optional[str] = None
        self._last_poll_at: Optional[str] = None
        self._polls = 0
        self._trigger = threading.Event()

    # ---------------- 生命周期 ----------------

    def run(self) -> None:  # pragma: no cover - 线程入口
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as error:  # noqa: BLE001 - 线程不能被单个异常带走
                self._last_error = f"{type(error).__name__}: {error}"
                self._phase = "error"
                self.store.log("error", f"监控异常：{self._last_error}")
                traceback.print_exc()
                self._schedule(30)
            self._stop_event.wait(1.0)

    def stop(self) -> None:
        self._stop_event.set()
        self._trigger.set()
        client, self._client = self._client, None
        if client is not None:
            client.close()

    def trigger(self) -> None:
        """立即执行一次（页面上的「立即刷新」）。"""
        self._trigger.set()
        self._next_ts = 0.0

    # ---------------- 状态 ----------------

    def snapshot(self) -> dict:
        with self._lock:
            current = self._current
            return {
                "phase": self._phase if not self._stop_event.is_set() else "disabled",
                "phase_text": PHASE_TEXT.get(
                    self._phase if not self._stop_event.is_set() else "disabled", self._phase
                ),
                "topicid": current.topicid if current else None,
                "title": current.title if current else None,
                "draw_time": current.draw_time_text if current else None,
                "result": (
                    {"kind": current.kind, "dice": list(current.dice)}
                    if current and current.has_result and current.dice
                    else None
                ),
                "pending_open_time": bool(current and current.draw_time is None),
                "next_action_at": (
                    datetime.fromtimestamp(self._next_ts).strftime(TIME_FMT) if self._next_ts else None
                ),
                "last_poll_at": self._last_poll_at,
                "polls": self._polls,
                "last_error": self._last_error,
                "live_trading": bool(self.config.get("live_trading")),
                "running": not self._stop_event.is_set(),
                "server_time": datetime.now().strftime(TIME_FMT),
                "server_ts": time.time(),
                "next_action_ts": self._next_ts,
            }

    def _schedule(self, seconds: float) -> None:
        with self._lock:
            self._next_ts = time.time() + max(1.0, seconds)

    def _schedule_at(self, timestamp: float) -> None:
        with self._lock:
            self._next_ts = max(time.time(), timestamp)

    # ---------------- 客户端 ----------------

    def client_for(self, config: Optional[dict] = None) -> HdskyClient:
        """供 API 层复用同一条限速连接（下注 / 登录检测）。"""
        return self._get_client(config or self.config)

    def _get_client(self, config: dict) -> HdskyClient:
        cookie = str(config.get("cookie") or "")
        proxy = str(config.get("proxy") or "")
        ua = str(config.get("ua") or "")
        base_url = str(config.get("base_url") or "")
        key = (cookie, proxy, ua, base_url)
        with self._lock:
            if self._client is None or self._client_key != key:
                if self._client is not None:
                    self._client.close()
                self._client = HdskyClient(
                    cookie=cookie,
                    proxy=proxy or None,
                    min_interval=1.0,
                    ua=ua,
                    base_url=base_url,
                )
                self._client_key = key
            return self._client

    # ---------------- 主循环体 ----------------

    def tick(self) -> None:
        now = time.time()
        if not self._trigger.is_set() and now < self._next_ts:
            return
        self._trigger.clear()

        config = dict(self.config)
        poll = _int(config.get("poll_seconds"), 30)
        delay = _int(config.get("draw_delay_seconds"), 30)
        client = self._get_client(config)

        if not client.cookie:
            with self._lock:
                self._phase = "no_cookie"
            self._schedule(15)
            return

        self._polls += 1
        self._last_poll_at = datetime.now().strftime(TIME_FMT)

        try:
            topics = client.fetch_list(0)
        except HdskyError as error:
            self._last_error = str(error)
            with self._lock:
                self._phase = "error"
            self.store.log("error", f"拉取列表失败：{error}")
            self._schedule(poll)
            return

        self._last_error = None
        self._ingest(topics, "list")

        current = topics[0] if topics else None

        # 列表页可能还没刷出刚创建的新主题：若缓存轮次更新且未开奖，优先采用
        with self._lock:
            cached = self._current
        if cached is not None and not cached.has_result and (current is None or cached.topicid > current.topicid):
            current = cached

        # 情况 c：当前轮已结束，等新 topicid 出现
        if current is not None and current.has_result:
            with self._lock:
                self._current = current
                self._phase = "awaiting_new_round"
            if _bool_flag(config.get("probe_next_topic"), True):
                self._probe_next(current, client, delay)
            self._schedule(poll)
            return

        with self._lock:
            changed = self._current is None or self._current.topicid != (current.topicid if current else None)
            self._current = current

        if current is None:
            with self._lock:
                self._phase = "awaiting_new_round"
            self._schedule(poll)
            return

        # 情况 b：还没有开奖时间
        if current.draw_time is None:
            with self._lock:
                self._phase = "awaiting_open_time"
            self._schedule(poll)
            return

        # 情况 a：有开奖时间，等到「开奖时间 + 延迟」再拉结果
        target = current.draw_time.timestamp() + delay
        if now < target:
            with self._lock:
                self._phase = "awaiting_draw"
            self._schedule_at(target)
            if changed:
                self.store.log("info", f"新一轮 #{current.topicid}，开奖时间 {current.draw_time_text}", current.topicid)
            return

        # 到点：列表页还没有结果，直接抓主题页（正文里先出现结果）
        with self._lock:
            self._phase = "fetching_result"
        try:
            fresh = client.fetch_topic(current.topicid)
        except HdskyError as error:
            self._last_error = str(error)
            self.store.log("warn", f"拉取结果失败 #{current.topicid}：{error}", current.topicid)
            self._schedule(poll)
            return

        if fresh.has_result:
            self._ingest([fresh], "topic")
            with self._lock:
                self._current = fresh
                self._phase = "awaiting_new_round"
            self._schedule(poll)
        elif fresh.draw_time and current.draw_time and fresh.draw_time != current.draw_time:
            with self._lock:
                self._current = fresh
                self._phase = "awaiting_draw"
            self.store.log("info", f"开奖时间顺延至 {fresh.draw_time_text}", fresh.topicid)
            self._schedule_at(fresh.draw_time.timestamp() + delay)
        else:
            self.store.log("info", f"结果尚未公布 #{current.topicid}，稍后重试", current.topicid)
            self._schedule(poll)

    # ---------------- 辅助 ----------------

    def _ingest(self, topics: list[Topic], source: str) -> None:
        new_draws = 0
        for topic in topics:
            if not topic.has_result:
                continue
            if self.store.upsert_draw(
                topic.topicid, topic.draw_time_text, topic.kind, topic.dice
            ):
                new_draws += 1
                self._notify_draw(topic, source)
        if new_draws:
            self.store.log("info", f"新增 {new_draws} 期开奖记录")

    def _notify_draw(self, topic: Topic, source: str) -> None:
        if not self.notifier or not _bool_flag(self.config.get("notify"), True):
            return
        if not topic.dice:
            return
        dice = ",".join(str(value) for value in topic.dice)
        try:
            self.notifier(
                "HDSky 开奖",
                f"第 {topic.topicid} 轮：{topic.kind} {dice}\n开奖时间：{topic.draw_time_text or '未知'}",
            )
        except Exception as error:  # noqa: BLE001 - 通知失败不该影响抓取
            self.store.log("warn", f"开奖通知发送失败：{error}")

    def _probe_next(self, current: Topic, client: HdskyClient, delay: int) -> None:
        """列表页刷新有延迟时，主动探测下一个 topicid 是否已创建。"""
        candidate = current.topicid + 1
        try:
            fresh = client.fetch_topic(candidate)
        except HdskyError:
            return
        if not fresh.exists or not fresh.title:
            return
        if fresh.has_result:
            self._ingest([fresh], "probe")
            return
        with self._lock:
            self._current = fresh
            self._phase = "awaiting_draw" if fresh.draw_time else "awaiting_open_time"
        self.store.log("info", f"发现新主题 #{fresh.topicid}", fresh.topicid)
        if fresh.draw_time:
            self._schedule_at(fresh.draw_time.timestamp() + delay)


class BetQueue(threading.Thread):
    """自动下注队列执行器。

    一条队列 = 「按策略每轮下这一组，最多 N 轮」：
    - 同一轮内多个选项按 interval 逐条拆开发送
    - 任一选项命中（开奖标签与选项一致）立即停止，或跑满轮数
    - 支持随时停止（未发送的条目立即取消），停止后可继续
    """

    def __init__(self, store: Store, monitor: Monitor) -> None:
        super().__init__(name="hdskydice-queue", daemon=True)
        self.store = store
        self.monitor = monitor
        self._stop_event = threading.Event()
        self._lock = threading.RLock()

    def run(self) -> None:  # pragma: no cover - 线程入口
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as error:  # noqa: BLE001
                self.store.log("error", f"下注队列异常：{type(error).__name__}: {error}")
                traceback.print_exc()
            self._stop_event.wait(1.0)

    def stop(self) -> None:
        self._stop_event.set()

    # ---------------- 队列读写 ----------------

    def _load(self) -> Optional[dict]:
        return self.store.get_queue()

    def _save(self, queue: Optional[dict]) -> None:
        self.store.save_queue(queue)

    # ---------------- 对外操作 ----------------

    def start_task(
        self,
        options: list[dict],
        rounds: int,
        interval: int,
        live: bool,
        mode: str = analytics.MODE_FIXED,
        increment: int = 0,
        multiplier: float = 2.0,
        stop_on_win: bool = True,
    ) -> dict:
        mode = analytics.mode_of(mode)
        cleaned = self._clean_options(options)
        increment = analytics.clean_increment(increment) if mode == analytics.MODE_STEP else 0
        multiplier = analytics.clean_multiplier(multiplier) if mode == analytics.MODE_MULTIPLY else 2.0
        rounds = max(1, min(200, int(rounds)))
        interval = max(0, min(600, int(interval)))

        # 起手就超上限直接拒绝，避免中途被动停
        try:
            analytics.round_amounts(cleaned, mode, 0, increment, multiplier)
        except AmountOverflow as error:
            raise StrategyError(str(error)) from None

        snapshot = self.monitor.snapshot()
        topicid = snapshot.get("topicid")
        if not topicid:
            raise ValueError("当前还没有可下注的轮次，请稍后再试")
        if snapshot.get("result"):
            raise ValueError("当前轮已开奖，请等下一轮")

        with self._lock:
            queue = {
                "status": "running",
                "options": cleaned,
                "rounds_total": rounds,
                "rounds_done": 0,
                "interval_seconds": interval,
                "live": bool(live),
                "mode": mode,
                "increment": increment,
                "multiplier": multiplier,
                "stop_on_win": bool(stop_on_win),
                "start_topicid": int(topicid),
                "last_topicid": None,
                "counted_topicid": None,
                "items": [],
                "stop_reason": None,
                "win_topicid": None,
                "win_kind": None,
                "created_at": now_text(),
                "updated_at": now_text(),
            }
            self._save(queue)

        bodies = "、".join(f"{item['option']} {item['amount']}" for item in cleaned)
        how = analytics.describe(mode, increment, multiplier)
        budget = analytics.total_budget(cleaned, mode, rounds, increment, multiplier)
        budget_text = f"，满轮最大投入 {budget}" if budget is not None else ""
        stop_text = "命中即停" if stop_on_win else "命中不停止，跑满轮数"
        self.store.log(
            "info",
            f"队列启动：{bodies}｜{how}｜最多 {rounds} 轮，间隔 {interval}s"
            f"｜{stop_text}（{'实盘' if live else '模拟'}）{budget_text}",
            int(topicid),
        )
        return self.snapshot()

    def stop_task(self) -> dict:
        with self._lock:
            queue = self._load()
            if queue:
                queue["status"] = "stopped"
                queue["stop_reason"] = queue.get("stop_reason") or "manual"
                for item in queue.get("items", []):
                    if item.get("status") == "pending":
                        item["status"] = "cancelled"
                        item["message"] = "已手动停止"
                queue["updated_at"] = now_text()
                self._save(queue)
        self.store.log("warn", "队列已停止，未发送的条目已取消")
        return self.snapshot()

    def resume_task(self) -> dict:
        with self._lock:
            queue = self._load()
            if queue is None:
                raise ValueError("没有可继续的任务")
            if queue.get("stop_reason") == "win":
                raise ValueError("任务已中奖结束，如需继续请新建任务")
            if int(queue.get("rounds_done") or 0) >= int(queue.get("rounds_total") or 0):
                raise ValueError("任务已完成")
            if queue.get("status") != "stopped":
                raise ValueError("当前任务不在停止状态")
            queue["status"] = "running"
            queue["stop_reason"] = None
            queue["updated_at"] = now_text()
            self._save(queue)
        self.store.log("info", "队列继续执行")
        return self.snapshot()

    def reset_task(self) -> dict:
        with self._lock:
            queue = self._load()
            if queue:
                queue["status"] = "done"
                queue["stop_reason"] = "manual"
                for item in queue.get("items", []):
                    if item.get("status") == "pending":
                        item["status"] = "cancelled"
                        item["message"] = "任务已结束"
                queue["updated_at"] = now_text()
                self._save(queue)
        self.store.log("info", "队列已结束")
        return self.snapshot()

    def clear_task(self) -> dict:
        with self._lock:
            self._save(None)
        self.store.log("info", "队列记录已清空")
        return self.snapshot()

    # ---------------- 状态 ----------------

    def snapshot(self) -> dict:
        config = dict(self.monitor.config)
        base_interval = _safe_int(config.get("bet_interval_seconds"), 30)
        with self._lock:
            queue = self._load()

        if not queue:
            return {
                "status": "idle",
                "status_text": STATUS_TEXT["idle"],
                "rounds_total": 0,
                "rounds_done": 0,
                "interval_seconds": base_interval,
                "live": bool(config.get("live_trading")),
                "options": [],
                "items": [],
                "next_due_at": None,
                "next_due_ts": None,
                "mode": analytics.MODE_FIXED,
                "mode_text": analytics.MODE_TEXT[analytics.MODE_FIXED],
                "strategy_text": "固定",
                "increment": 0,
                "multiplier": 2.0,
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

        items = list(queue.get("items") or [])
        current_items = [item for item in items if item.get("topicid") == queue.get("last_topicid")]
        pending = [item for item in current_items if item.get("status") == "pending"]
        next_due = min((item.get("due_at") or 0 for item in pending), default=None) or None
        status = queue.get("status") or "idle"

        mode = queue.get("mode") or analytics.MODE_FIXED
        increment = _safe_int(queue.get("increment"), 0)
        multiplier = _safe_float(queue.get("multiplier"), 2.0)
        rounds_total = int(queue.get("rounds_total") or 0)
        rounds_done = int(queue.get("rounds_done") or 0)

        try:
            budget = analytics.total_budget(queue.get("options") or [], mode, rounds_total, increment, multiplier)
        except Exception:  # noqa: BLE001 - 预算算不出来不该挡住状态展示
            budget = None

        stop_reason = queue.get("stop_reason")
        status_text = STATUS_TEXT.get(status, status)
        if status == "done" and stop_reason in STOP_TEXT:
            status_text = STOP_TEXT[stop_reason]

        return {
            "status": status,
            "status_text": status_text,
            "rounds_total": rounds_total,
            "rounds_done": rounds_done,
            "interval_seconds": int(queue.get("interval_seconds") or 0),
            "live": bool(queue.get("live")),
            "options": queue.get("options") or [],
            "items": current_items,
            "next_due_at": (
                datetime.fromtimestamp(next_due).strftime(TIME_FMT) if next_due else None
            ),
            "next_due_ts": next_due,
            "start_topicid": queue.get("start_topicid"),
            "last_topicid": queue.get("last_topicid"),
            "running": status == "running",
            "mode": mode,
            "mode_text": analytics.MODE_TEXT.get(mode, mode),
            "strategy_text": analytics.describe(mode, increment, multiplier),
            "increment": increment,
            "multiplier": multiplier,
            "stop_reason": stop_reason,
            "stop_reason_text": STOP_TEXT.get(stop_reason or "", None),
            "win_kind": queue.get("win_kind"),
            "win_topicid": queue.get("win_topicid"),
            "preview": analytics.plan_preview(
                queue.get("options") or [], mode, rounds_total, increment, multiplier
            ),
            "budget": budget,
            "stop_on_win": _bool_flag(queue.get("stop_on_win")),
        }

    # ---------------- 调度 ----------------

    def tick(self) -> None:
        with self._lock:
            queue = self._load()
        if not queue or queue.get("status") != "running":
            return

        now = time.time()
        for item in [row for row in queue.get("items", []) if row.get("status") == "pending" and (row.get("due_at") or 0) <= now][:5]:
            self._send(item, queue)

        self._advance_round()

        with self._lock:
            queue = self._load()
        if not queue or queue.get("status") != "running":
            return
        if self._settle_if_hit(queue):
            return
        self._plan_round(queue)

    def _send(self, item: dict, queue: dict) -> None:
        snapshot = self.monitor.snapshot()

        if item.get("topicid") != snapshot.get("topicid"):
            self._mark_item(item["id"], "cancelled", "轮次已切换")
            return
        if snapshot.get("result"):
            self._mark_item(item["id"], "cancelled", "本轮已开奖")
            return

        draw_at = parse_draw_time(snapshot.get("draw_time"))
        if draw_at is not None and draw_at.timestamp() <= time.time():
            self._mark_item(item["id"], "cancelled", "已过开奖时间")
            return

        config = dict(self.monitor.config)
        topic = Topic(topicid=int(item["topicid"]), title=snapshot.get("title") or "", draw_time=draw_at)
        client = self.monitor.client_for(config)
        live = bool(queue.get("live"))

        result = place_bet(
            self.store, client, topic, item["option"], item["amount"], live, force=False
        )
        status = result.get("status")
        if result.get("ok"):
            self._mark_item(item["id"], "sent", str(result.get("message") or ""))
        elif status == "duplicate":
            self._mark_item(item["id"], "skipped", "本轮已有相同选项")
        else:
            self._mark_item(item["id"], "failed", str(result.get("message") or ""))

    def _mark_item(self, item_id: int, status: str, message: str = "") -> None:
        with self._lock:
            queue = self._load()
            if not queue:
                return
            for item in queue.get("items", []):
                if item.get("id") == item_id:
                    item["status"] = status
                    item["message"] = message[:400]
                    break
            queue["updated_at"] = now_text()
            self._save(queue)

    def _settle_if_hit(self, queue: dict) -> bool:
        """本轮开奖后判断是否命中。"""
        last = queue.get("last_topicid")
        if not last:
            return False
        topicid = int(last)
        if self._has_pending(topicid):
            return False
        draw = self.store.get_draw(topicid)
        if not draw or not draw.get("kind"):
            return False
        options = queue.get("options") or []
        if not analytics.is_win(options, draw["kind"]):
            return False

        if not _bool_flag(queue.get("stop_on_win")):
            with self._lock:
                latest = self._load()
                if latest and latest.get("win_topicid") != topicid:
                    latest["win_topicid"] = topicid
                    latest["win_kind"] = draw["kind"]
                    latest["updated_at"] = now_text()
                    self._save(latest)
                    self.store.log(
                        "info",
                        f"命中 {draw['kind']}（#{topicid}），已关闭「命中即停」，继续按轮数下注",
                        topicid,
                    )
            return False

        with self._lock:
            latest = self._load() or queue
            latest["status"] = "done"
            latest["stop_reason"] = "win"
            latest["win_topicid"] = topicid
            latest["win_kind"] = draw["kind"]
            for item in latest.get("items", []):
                if item.get("status") == "pending":
                    item["status"] = "cancelled"
                    item["message"] = "已中奖，任务结束"
            latest["updated_at"] = now_text()
            self._save(latest)
        self.store.log(
            "info",
            f"命中 {draw['kind']}（#{topicid}），任务停止，共下注 {int(queue.get('rounds_done') or 1)} 轮",
            topicid,
        )
        return True

    def _advance_round(self) -> None:
        with self._lock:
            queue = self._load()
            if not queue or not queue.get("last_topicid"):
                return
            last = int(queue["last_topicid"])
            if self._has_pending(last):
                return
            if queue.get("counted_topicid") == last:
                return
            done = int(queue.get("rounds_done") or 0) + 1
            queue["rounds_done"] = done
            queue["counted_topicid"] = last
            if done >= int(queue.get("rounds_total") or 0):
                queue["status"] = "done"
                queue["stop_reason"] = "rounds"
                for item in queue.get("items", []):
                    if item.get("status") == "pending":
                        item["status"] = "cancelled"
                        item["message"] = "轮数已用完"
            queue["updated_at"] = now_text()
            self._save(queue)
            total = int(queue.get("rounds_total") or 0)
            status = queue["status"]

        if status == "done":
            self.store.log("info", f"队列完成：已下注 {done} 轮，未命中")
        else:
            self.store.log("info", f"第 {done}/{total} 轮完成（#{last}）", last)

    def _plan_round(self, queue: dict) -> None:
        snapshot = self.monitor.snapshot()
        topicid = snapshot.get("topicid")
        if not topicid:
            return
        if snapshot.get("result"):
            self._hurry_next_round(snapshot)
            return
        rounds_done = int(queue.get("rounds_done") or 0)
        if rounds_done >= int(queue.get("rounds_total") or 0):
            return
        if int(queue.get("last_topicid") or 0) == int(topicid):
            return
        if self._has_pending(int(topicid)):
            return

        draw_at = parse_draw_time(snapshot.get("draw_time"))
        if draw_at is not None and draw_at.timestamp() <= time.time():
            return

        mode = queue.get("mode") or analytics.MODE_FIXED
        increment = _safe_int(queue.get("increment"), 0)
        multiplier = _safe_float(queue.get("multiplier"), 2.0)

        try:
            amounts = analytics.round_amounts(
                queue.get("options") or [], mode, rounds_done, increment, multiplier
            )
        except AmountOverflow as error:
            with self._lock:
                latest = self._load() or queue
                latest["status"] = "done"
                latest["stop_reason"] = "amount_limit"
                for item in latest.get("items", []):
                    if item.get("status") == "pending":
                        item["status"] = "cancelled"
                        item["message"] = str(error)
                latest["updated_at"] = now_text()
                self._save(latest)
            self.store.log("error", f"队列停止：{error}", int(topicid))
            return

        if not amounts:
            return

        with self._lock:
            latest = self._load() or queue
            items = list(latest.get("items") or [])
            next_id = (max((int(item.get("id") or 0) for item in items), default=0)) + 1
            base_ts = time.time()
            interval = int(latest.get("interval_seconds") or 0)
            for index, row in enumerate(amounts):
                items.append(
                    {
                        "id": next_id + index,
                        "topicid": int(topicid),
                        "option": row["option"],
                        "amount": row["amount"],
                        "body": f"{row['option']} {row['amount']}",
                        "due_at": base_ts + index * interval,
                        "status": "pending",
                        "message": "",
                        "round_index": rounds_done,
                        "created_at": now_text(),
                    }
                )
            latest["items"] = items
            latest["last_topicid"] = int(topicid)
            latest["updated_at"] = now_text()
            self._save(latest)
            total = int(latest.get("rounds_total") or 0)
            interval_text = interval

        bodies = "、".join(f"{row['option']} {row['amount']}" for row in amounts)
        self.store.log(
            "info",
            f"第 {rounds_done + 1}/{total} 轮排入 #{topicid}：{bodies}（间隔 {interval_text}s）",
            int(topicid),
        )

    def _has_pending(self, topicid: int) -> bool:
        with self._lock:
            queue = self._load()
            if not queue:
                return False
            return any(
                item.get("status") == "pending" and item.get("topicid") == topicid
                for item in queue.get("items", [])
            )

    def _hurry_next_round(self, snapshot: dict) -> None:
        """本轮已开奖时，催一下监控尽快发现新轮次。"""
        last_poll = snapshot.get("last_poll_at")
        if not last_poll:
            return
        try:
            elapsed = (datetime.now() - datetime.strptime(last_poll, TIME_FMT)).total_seconds()
        except ValueError:
            return
        if elapsed >= 20:
            self.monitor.trigger()

    @staticmethod
    def _clean_options(options: list[dict]) -> list[dict]:
        """校验并规范化 options：[{option, amount}]，amount 为起始金额。"""
        cleaned: list[dict] = []
        seen: set[str] = set()
        for item in options or []:
            option = str((item or {}).get("option") or "").strip()
            if option in seen:
                continue
            if option not in ("大", "小", "顺子", "豹子"):
                raise StrategyError(f"不支持的选项：{option or '空'}")
            amount = validate_amount(str((item or {}).get("amount") or ""))
            seen.add(option)
            cleaned.append({"option": option, "amount": amount})
        if not cleaned:
            raise StrategyError("至少选择一个下注选项")
        return cleaned


def place_bet(
    store: Store,
    client: HdskyClient,
    topic: Topic,
    option: str,
    amount: str,
    live: bool,
    force: bool = False,
) -> dict:
    """统一下注入口：校验 → 提交/模拟 → 落库。"""
    body = build_body(option, amount)
    amount_value = body.split(" ", 1)[1]

    if not force and store.bet_exists(topic.topicid, option):
        return {"ok": False, "status": "duplicate", "message": f"本轮已下过 {option}，如需重下请强制"}

    if topic.has_result:
        return {"ok": False, "status": "closed", "message": "该轮已开奖，无法下注"}
    if topic.draw_time and topic.draw_time.timestamp() < time.time():
        return {"ok": False, "status": "closed", "message": "已过开奖时间，无法下注"}

    if not live:
        store.add_bet(topic.topicid, option, amount_value, body, "dry_run", "dry_run", "模拟模式未提交")
        store.log("info", f"模拟下注 {body} #{topic.topicid}", topic.topicid)
        return {"ok": True, "status": "dry_run", "message": f"模拟模式：{body} 已记录，未提交"}

    result = client.reply(topic.topicid, body)
    status = "submitted" if result.get("ok") else "failed"
    store.add_bet(
        topic.topicid,
        option,
        amount_value,
        body,
        "live",
        status,
        str(result.get("message", ""))[:500],
    )
    store.log(
        "info" if result.get("ok") else "error",
        f"实盘下注 {body} #{topic.topicid} → "
        f"{'成功' if result.get('ok') else '失败：' + str(result.get('message'))}",
        topic.topicid,
    )
    return {
        "ok": bool(result.get("ok")),
        "status": status,
        "message": result.get("message", ""),
    }
