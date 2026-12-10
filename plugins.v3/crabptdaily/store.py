"""插件持久层：登录态、当日结果、运行记录、抽奖流水。

全部落在插件数据目录，不碰宿主数据库：

- `token.json`  登录 token 与过期时间
- `state.json`  当日任务结果（按日期自动过期）
- `runs.jsonl`  每次执行的记录（追加写）
- `draws.jsonl` 抽奖明细（追加写）
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

RUNS_KEEP = 200
DRAWS_KEEP = 500


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


class Store:
    """文件名固定、结构简单，读写都用「临时文件 + replace」保证不写坏。"""

    def __init__(self, data_path: Any) -> None:
        self.root = Path(str(data_path))
        self.root.mkdir(parents=True, exist_ok=True)

    # ---------------- 底层 ----------------

    def _read_json(self, name: str, default: Any) -> Any:
        path = self.root / name
        if not path.is_file():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 文件坏了就当没有，不让插件起不来
            return default

    def _write_json(self, name: str, payload: Any) -> None:
        path = self.root / name
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)

    def _append_jsonl(self, name: str, row: dict, keep: int) -> None:
        path = self.root / name
        with path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(row, ensure_ascii=False) + "\n")
        try:
            # 超过上限就截断，避免文件无限长
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > keep:
                path.write_text("\n".join(lines[-keep:]) + "\n", encoding="utf-8")
        except Exception:  # noqa: BLE001 - 截断失败不影响写入
            pass

    def _read_jsonl(self, name: str, limit: int) -> list[dict]:
        path = self.root / name
        if not path.is_file():
            return []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
        except Exception:  # noqa: BLE001
            return []
        rows: list[dict] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:  # noqa: BLE001 - 单行坏了跳过
                continue
        return rows

    # ---------------- 登录态 ----------------

    def load_token(self) -> dict:
        data = self._read_json("token.json", {})
        return data if isinstance(data, dict) else {}

    def save_token(self, token: str, account: str, expires_at: Optional[int]) -> None:
        self._write_json(
            "token.json",
            {
                "token": token,
                "account": account,
                "expires_at": expires_at,
                "updated_at": _now(),
            },
        )

    def clear_token(self) -> None:
        try:
            (self.root / "token.json").unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    # ---------------- 当日状态 ----------------

    def state(self) -> dict:
        data = self._read_json("state.json", {})
        if not isinstance(data, dict):
            data = {}
        if data.get("date") != _today():
            # 跨天自动清空，只保留积分基数
            data = {"date": _today(), "points": data.get("points")}
        data.setdefault("checkin", {})
        data.setdefault("packet", {})
        data.setdefault("lottery", {})
        return data

    def save_state(self, state: dict) -> None:
        payload = dict(state)
        payload["date"] = _today()
        payload["updated_at"] = _now()
        self._write_json("state.json", payload)

    def update_state(self, **kwargs: Any) -> dict:
        state = self.state()
        state.update(kwargs)
        self.save_state(state)
        return state

    # ---------------- 运行记录 ----------------

    def log(self, action: str, ok: bool, message: str, extra: Optional[dict] = None) -> None:
        row: dict[str, Any] = {
            "at": _now(),
            "ts": int(time.time()),
            "action": action,
            "ok": bool(ok),
            "message": str(message or ""),
        }
        if extra:
            row.update(extra)
        self._append_jsonl("runs.jsonl", row, RUNS_KEEP)

    def runs(self, limit: int = 12) -> list[dict]:
        return list(reversed(self._read_jsonl("runs.jsonl", max(1, limit))))

    # ---------------- 抽奖流水 ----------------

    def add_draw(self, record: dict) -> None:
        row = dict(record)
        row.setdefault("at", _now())
        self._append_jsonl("draws.jsonl", row, DRAWS_KEEP)

    def draws(self, limit: int = 10) -> list[dict]:
        return list(reversed(self._read_jsonl("draws.jsonl", max(1, limit))))

    def today_draws(self) -> list[dict]:
        today = _today()
        return [row for row in self._read_jsonl("draws.jsonl", DRAWS_KEEP) if str(row.get("at", "")).startswith(today)]
