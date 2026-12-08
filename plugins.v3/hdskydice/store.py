"""插件本地持久层。

所有数据落在插件数据目录（`get_data_path()`）下的文件里，不触碰宿主数据库：

- `draws.jsonl`  开奖流水，追加写，一行一期
- `bets.json`    下注流水
- `events.json`  运行日志
- `queue.json`   自动下注队列的当前状态

这样插件升级、容器重建都不会丢数据，也不需要在宿主库里建表。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

TIME_FMT = "%Y-%m-%d %H:%M:%S"

DRAWS_FILE = "draws.jsonl"
BETS_FILE = "bets.json"
EVENTS_FILE = "events.json"
QUEUE_FILE = "queue.json"

# 下注流水与日志只保留最近若干条，避免文件无限增长
MAX_BETS = 1000
MAX_EVENTS = 300
# 单轮队列条目超过这个量就裁剪掉更早的轮次
MAX_QUEUE_ITEMS = 120


def now_text() -> str:
    """当前本地时间文本，格式与站点一致。"""
    return datetime.now().strftime(TIME_FMT)


def _read_json(path: Path, default: Any) -> Any:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(path: Path, payload: Any) -> None:
    """先写临时文件再替换，避免写到一半断电留下半截 JSON。"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    tmp.replace(path)


class Store:
    """插件数据的读写门面，线程安全。"""

    def __init__(self, data_dir: str | Path) -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

        # topicid -> {"topicid", "draw_time", "kind", "dice"}
        self._draws: dict[int, dict] = {}
        self._bets: list[dict] = []
        self._events: list[dict] = []
        self._queue: Optional[dict] = None
        self._bet_seq = 0
        self._event_seq = 0
        self._load()

    # ---------------- 加载 ----------------

    def _load(self) -> None:
        self._load_draws()

        payload = _read_json(self._dir / BETS_FILE, {})
        self._bets = list(payload.get("rows") or [])
        self._bet_seq = int(payload.get("seq") or (self._bets[0]["id"] if self._bets else 0))

        payload = _read_json(self._dir / EVENTS_FILE, {})
        self._events = list(payload.get("rows") or [])
        self._event_seq = int(payload.get("seq") or (self._events[0]["id"] if self._events else 0))

        queue = _read_json(self._dir / QUEUE_FILE, None)
        self._queue = queue if isinstance(queue, dict) else None

    def _load_draws(self) -> None:
        path = self._dir / DRAWS_FILE
        if not path.is_file():
            return
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                draw = _normalize_record(row)
                if draw:
                    self._draws[draw["topicid"]] = draw

    # ---------------- 开奖 ----------------

    def upsert_draw(
        self,
        topicid: int,
        draw_time: Optional[str],
        kind: Optional[str],
        dice: Optional[Iterable[int]],
    ) -> bool:
        """写入一期开奖；返回是否为新记录。信息不全的记录直接丢弃。"""
        if not topicid or not draw_time or not kind or not dice:
            return False
        values = [int(value) for value in dice]
        if len(values) != 3:
            return False

        draw = {
            "topicid": int(topicid),
            "draw_time": str(draw_time),
            "kind": str(kind),
            "dice": values,
        }
        with self._lock:
            existed = self._draws.get(int(topicid))
            if existed == draw:
                return False
            self._draws[int(topicid)] = draw
            with (self._dir / DRAWS_FILE).open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(_compact(draw), ensure_ascii=False) + "\n")
        return existed is None

    def count_draws(self) -> int:
        with self._lock:
            return len(self._draws)

    def recent_draws(self, limit: int = 50) -> list[dict]:
        """按开奖时间倒序返回最近若干期（同一时间只保留一条）。"""
        with self._lock:
            rows = sorted(
                self._draws.values(),
                key=lambda row: (row["draw_time"], row["topicid"]),
                reverse=True,
            )
        seen: set[str] = set()
        result: list[dict] = []
        for row in rows:
            if row["draw_time"] in seen:
                continue
            seen.add(row["draw_time"])
            result.append(dict(row))
            if len(result) >= limit:
                break
        return result

    def latest_draw(self) -> Optional[dict]:
        rows = self.recent_draws(1)
        return rows[0] if rows else None

    def get_draw(self, topicid: int) -> Optional[dict]:
        with self._lock:
            row = self._draws.get(int(topicid))
            return dict(row) if row else None

    def import_seed(self, path: str | Path) -> dict:
        """导入抓取脚本留下的 jsonl（兼容 title_result / body_line 两种来源）。"""
        file = Path(path)
        if not file.is_file():
            return {"ok": False, "message": "文件不存在", "imported": 0, "total": self.count_draws()}

        incoming: dict[int, dict] = {}
        skipped = 0
        try:
            with file.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        skipped += 1
                        continue
                    draw = _normalize_record(record)
                    if draw:
                        incoming[draw["topicid"]] = draw
                    else:
                        skipped += 1
        except OSError as error:
            return {"ok": False, "message": f"读取失败：{error}", "imported": 0, "total": self.count_draws()}

        with self._lock:
            before = len(self._draws)
            self._draws.update(incoming)
            added = len(self._draws) - before
            self._rewrite_draws()

        return {
            "ok": True,
            "imported": added,
            "skipped": skipped,
            "total": self.count_draws(),
            "message": f"新增 {added} 期，跳过 {skipped} 行，库内共 {self.count_draws()} 期",
        }

    def _rewrite_draws(self) -> None:
        """整表重写（只在批量导入后调用）。"""
        tmp = (self._dir / DRAWS_FILE).with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            for draw in sorted(self._draws.values(), key=lambda row: row["topicid"]):
                handle.write(json.dumps(_compact(draw), ensure_ascii=False) + "\n")
        tmp.replace(self._dir / DRAWS_FILE)

    # ---------------- 下注 ----------------

    def add_bet(
        self,
        topicid: Optional[int],
        option: str,
        amount: str,
        body: str,
        mode: str,
        status: str,
        message: str = "",
    ) -> int:
        with self._lock:
            self._bet_seq += 1
            row = {
                "id": self._bet_seq,
                "topicid": topicid,
                "option": option,
                "amount": amount,
                "body": body,
                "mode": mode,
                "status": status,
                "message": message[:400],
                "created_at": now_text(),
            }
            self._bets.insert(0, row)
            del self._bets[MAX_BETS:]
            _write_json(self._dir / BETS_FILE, {"seq": self._bet_seq, "rows": self._bets})
            return self._bet_seq

    def recent_bets(self, limit: int = 20) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._bets[:limit]]

    def bet_exists(self, topicid: int, option: str) -> bool:
        with self._lock:
            return any(
                row.get("topicid") == int(topicid)
                and row.get("option") == option
                and row.get("status") in ("submitted", "dry_run")
                for row in self._bets
            )

    def settled_bets(self, limit: int = 3000) -> list[dict]:
        """已下注且已有开奖结果的流水，用于收益结算。"""
        with self._lock:
            rows = list(self._bets)
            draws = dict(self._draws)
        result: list[dict] = []
        for row in rows:
            if row.get("status") not in ("submitted", "dry_run"):
                continue
            draw = draws.get(int(row.get("topicid") or 0))
            if not draw:
                continue
            merged = dict(row)
            merged["draw_kind"] = draw.get("kind")
            merged["draw_time"] = draw.get("draw_time")
            result.append(merged)
            if len(result) >= limit:
                break
        return result

    def pending_bet_count(self) -> int:
        """已下注但还没开奖的笔数。"""
        with self._lock:
            return sum(
                1
                for row in self._bets
                if row.get("status") in ("submitted", "dry_run")
                and int(row.get("topicid") or 0) not in self._draws
            )

    # ---------------- 队列 ----------------

    def get_queue(self) -> Optional[dict]:
        with self._lock:
            return json.loads(json.dumps(self._queue)) if self._queue else None

    def save_queue(self, queue: Optional[dict]) -> None:
        with self._lock:
            if queue is None:
                self._queue = None
                _write_json(self._dir / QUEUE_FILE, {})
                return
            items = list(queue.get("items") or [])
            if len(items) > MAX_QUEUE_ITEMS:
                queue = dict(queue)
                queue["items"] = items[-MAX_QUEUE_ITEMS:]
            self._queue = queue
            _write_json(self._dir / QUEUE_FILE, self._queue)

    # ---------------- 日志 ----------------

    def log(self, level: str, message: str, topicid: Optional[int] = None) -> None:
        with self._lock:
            self._event_seq += 1
            row = {
                "id": self._event_seq,
                "ts": now_text(),
                "level": level,
                "topicid": topicid,
                "message": message[:500],
            }
            self._events.insert(0, row)
            del self._events[MAX_EVENTS:]
            _write_json(self._dir / EVENTS_FILE, {"seq": self._event_seq, "rows": self._events})

    def recent_events(self, limit: int = 30) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._events[:limit]]


def _compact(draw: dict) -> dict:
    """落盘用短键，2 万多期时文件体积能小一半。"""
    return {"t": draw["topicid"], "time": draw["draw_time"], "k": draw["kind"], "d": draw["dice"]}


def _normalize_record(record: dict) -> Optional[dict]:
    """把 seed 行或落盘行统一成内存结构。"""
    if not isinstance(record, dict):
        return None
    topicid = record.get("topicid") or record.get("t")
    draw_time = record.get("draw_time") or record.get("time")
    kind = record.get("kind") or record.get("k")
    dice = (
        record.get("dice")
        or record.get("d")
        or record.get("title_result")
        or record.get("body_line")
    )
    if not topicid or not draw_time:
        return None

    values = _parse_dice(dice)
    if not values:
        return None
    if not kind:
        kind = _kind_from_text(
            str(record.get("body_line") or record.get("title_result") or record.get("title") or "")
        )
    try:
        topicid_value = int(topicid)
    except (TypeError, ValueError):
        return None
    return {
        "topicid": topicid_value,
        "draw_time": str(draw_time).strip(),
        "kind": kind or infer_kind(values),
        "dice": values,
    }


def _parse_dice(value: Any) -> Optional[list[int]]:
    if not value:
        return None
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        try:
            return [int(value[0]), int(value[1]), int(value[2])]
        except (TypeError, ValueError):
            return None
    import re

    match = re.search(r"([1-6])\s*[,，]\s*([1-6])\s*[,，]\s*([1-6])", str(value))
    if not match:
        return None
    return [int(match.group(1)), int(match.group(2)), int(match.group(3))]


def _kind_from_text(text: str) -> Optional[str]:
    for keyword in ("豹子", "顺子", "大", "小"):
        if keyword in text:
            return keyword
    return None


def infer_kind(dice: Iterable[int]) -> str:
    """按三颗骰子推断形态（历史数据缺 kind 时补齐）。"""
    a, b, c = list(dice)[:3]
    if a == b == c:
        return "豹子"
    ordered = sorted((a, b, c))
    if ordered[1] - ordered[0] == 1 and ordered[2] - ordered[1] == 1:
        return "顺子"
    return "大" if (a + b + c) >= 11 else "小"
