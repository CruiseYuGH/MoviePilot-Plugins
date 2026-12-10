"""救济金流程的本地状态与流水（插件数据目录，不落宿主数据库）。"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

TIME_FMT = "%Y-%m-%d %H:%M:%S"
MAX_EVENTS = 400
MAX_BETS = 400
MAX_RUNS = 60

DEFAULT_STATE: dict[str, Any] = {
    # 是否有一轮流程在跑（后台线程据此决定要不要干活）
    "running": False,
    # idle / checking / betting / waiting_result / await_bet / await_confirm /
    # claiming / verifying / done / unverified / error
    "phase": "idle",
    # 这一轮下注的目的：claim = 压空去领救济金；burn = 到账后继续压空（步骤 7）
    "stage": "",
    "message": "",
    "reason": "",
    "bonus": None,
    "bonus_at": "",
    "due_at": "",
    "last_claim": "",
    # 到点自动开跑：已消费的到期窗口 / 失败重试时间 / 该窗口内累计失败次数
    "auto_due": "",
    "auto_retry_at": "",
    "auto_retries": 0,
    "rounds": 0,
    "bet": None,
    "claim_at": "",
    "claim_topic": "",
    "verify": {},
    "error": "",
    "started_at": "",
    "finished_at": "",
    "updated_at": "",
}


def now_text() -> str:
    return datetime.now().strftime(TIME_FMT)


class Store:
    """state.json + events.jsonl + bets.jsonl，全部在插件数据目录。"""

    def __init__(self, data_path: str) -> None:
        self._dir = Path(data_path)
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self._lock = threading.RLock()

    # ---------------- 状态 ----------------

    def state(self) -> dict[str, Any]:
        with self._lock:
            data = self._read_json("state.json") or {}
        merged = dict(DEFAULT_STATE)
        merged.update({key: value for key, value in data.items() if key in DEFAULT_STATE})
        return merged

    def update_state(self, **changes: Any) -> dict[str, Any]:
        with self._lock:
            state = self.state()
            state.update(changes)
            state["updated_at"] = now_text()
            self._write_json("state.json", state)
            return state

    def reset_state(self, running: bool = False, phase: str = "idle", message: str = "") -> dict[str, Any]:
        with self._lock:
            state = dict(DEFAULT_STATE)
            state.update(
                {
                    "running": bool(running),
                    "phase": phase,
                    "message": message,
                    "started_at": now_text() if running else "",
                    "updated_at": now_text(),
                }
            )
            self._write_json("state.json", state)
            return state

    # ---------------- 流水 ----------------

    def log(self, level: str, message: str, topicid: Optional[int] = None) -> None:
        record = {"time": now_text(), "level": level, "message": str(message)[:500]}
        if topicid:
            record["topicid"] = int(topicid)
        self._append("events.jsonl", record, MAX_EVENTS)

    def events(self, limit: int = 60) -> list[dict[str, Any]]:
        rows = self._read_jsonl("events.jsonl")
        return rows[-max(1, int(limit)):][::-1]

    def add_bet(self, record: dict[str, Any]) -> None:
        row = {"time": now_text(), **record}
        self._append("bets.jsonl", row, MAX_BETS)
        self._append("runs.jsonl", row, MAX_RUNS)

    def bets(self, limit: int = 40) -> list[dict[str, Any]]:
        return self._read_jsonl("bets.jsonl")[-max(1, int(limit)):][::-1]

    # ---------------- 文件读写 ----------------

    def _path(self, name: str) -> Path:
        return self._dir / name

    def _read_json(self, name: str) -> Optional[dict[str, Any]]:
        try:
            with self._path(name).open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _write_json(self, name: str, data: dict[str, Any]) -> None:
        target = self._path(name)
        temp = target.with_suffix(target.suffix + ".tmp")
        try:
            with temp.open("w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
            temp.replace(target)
        except OSError:
            try:
                temp.unlink()
            except OSError:
                pass

    def _read_jsonl(self, name: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        try:
            with self._path(name).open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict):
                        rows.append(item)
        except OSError:
            return []
        return rows

    def _append(self, name: str, record: dict[str, Any], keep: int) -> None:
        with self._lock:
            rows = self._read_jsonl(name)
            rows.append(record)
            rows = rows[-keep:]
            target = self._path(name)
            temp = target.with_suffix(target.suffix + ".tmp")
            try:
                with temp.open("w", encoding="utf-8") as handle:
                    for row in rows:
                        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                temp.replace(target)
            except OSError:
                try:
                    temp.unlink()
                except OSError:
                    pass
