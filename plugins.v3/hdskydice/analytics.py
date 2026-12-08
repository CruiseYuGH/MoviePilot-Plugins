"""统计、收益结算与下注策略。

三块都是纯函数，不碰网络和存储，方便单独测试：

- 开奖统计：位置点数分布、和值分布、形态分布与当前盘面
- 收益结算：按赔率互斥结算，区分实盘 / 模拟
- 下注策略：固定 / 递增 / 倍注的逐轮金额推进，以及命中判定
"""

from __future__ import annotations

from typing import Any, Optional

FACE_VALUES = (1, 2, 3, 4, 5, 6)
KINDS = ("大", "小", "顺子", "豹子")

# 理论概率（三颗骰子共 216 种等可能组合，形态互斥）
# 大/小 各 108 种，其中各含 3 种豹子、12 种顺子 → 各 93 种
# 顺子 4 组连续各 6 种排列 = 24 种；豹子 6 种
KIND_THEORY = {
    "大": 93 / 216,
    "小": 93 / 216,
    "顺子": 24 / 216,
    "豹子": 6 / 216,
}

# ---------------- 下注策略 ----------------

MODE_FIXED = "fixed"
MODE_STEP = "step"
MODE_MULTIPLY = "multiply"

MODE_TEXT = {
    MODE_FIXED: "固定",
    MODE_STEP: "递增",
    MODE_MULTIPLY: "倍注",
}

# 单条金额上限，防止倍注失控；超过即停止任务而不是继续加注
MAX_AMOUNT = 10_000_000
MULTIPLIER_MAX = 10.0
INCREMENT_MAX = 10_000_000


class StrategyError(ValueError):
    """策略参数不合法。"""


class AmountOverflow(Exception):
    """某一轮金额超过上限。"""


def mode_of(value: Optional[str]) -> str:
    mode = (value or MODE_FIXED).strip()
    if mode not in MODE_TEXT:
        raise StrategyError("投注方式只能是 固定 / 递增 / 倍注")
    return mode


def clean_increment(value: Any) -> int:
    try:
        increment = int(float(str(value or 0).strip() or 0))
    except (TypeError, ValueError):
        raise StrategyError("递增值必须是整数") from None
    if increment < 0:
        raise StrategyError("递增值不能为负")
    if increment > INCREMENT_MAX:
        raise StrategyError(f"递增值不能超过 {INCREMENT_MAX}")
    return increment


def clean_multiplier(value: Any) -> float:
    try:
        multiplier = float(str(value or 2).strip() or 2)
    except (TypeError, ValueError):
        raise StrategyError("倍率必须是数字") from None
    if multiplier <= 1:
        raise StrategyError("倍率必须大于 1")
    if multiplier > MULTIPLIER_MAX:
        raise StrategyError(f"倍率不能超过 {MULTIPLIER_MAX}")
    return round(multiplier, 4)


def round_amounts(
    options: list[dict],
    mode: str,
    round_index: int,
    increment: int = 0,
    multiplier: float = 2.0,
) -> list[dict]:
    """计算第 round_index（0 起）轮每个选项的金额。"""
    result: list[dict] = []
    for item in options:
        base = int(item["amount"])
        if mode == MODE_STEP:
            amount = base + increment * round_index
        elif mode == MODE_MULTIPLY:
            amount = int(round(base * (multiplier**round_index)))
        else:
            amount = base
        if amount > MAX_AMOUNT:
            raise AmountOverflow(
                f"{item['option']} 第 {round_index + 1} 轮金额 {amount} 超过上限 {MAX_AMOUNT}"
            )
        result.append({"option": item["option"], "amount": str(max(1, amount))})
    return result


def describe(mode: str, increment: int, multiplier: float) -> str:
    if mode == MODE_STEP:
        return f"递增 +{increment}/轮"
    if mode == MODE_MULTIPLY:
        return f"倍注 ×{multiplier}/轮"
    return "固定"


def is_win(options: list[dict], kind: Optional[str]) -> bool:
    """互斥判定：只认开奖标签与选项是否一致。"""
    if not kind:
        return False
    return any(str(item.get("option") or "") == kind for item in options)


def plan_preview(
    options: list[dict],
    mode: str,
    rounds: int,
    increment: int = 0,
    multiplier: float = 2.0,
    sample: int = 5,
) -> list[dict]:
    """给出前若干轮 + 末轮的金额预览，用于展示总额。"""
    rounds = max(1, rounds)
    indexes = list(range(min(sample, rounds)))
    if rounds - 1 not in indexes:
        indexes.append(rounds - 1)
    preview: list[dict] = []
    for index in indexes:
        try:
            amounts = round_amounts(options, mode, index, increment, multiplier)
        except AmountOverflow:
            preview.append({"round": index + 1, "amounts": None, "overflow": True, "total": None})
            continue
        preview.append(
            {
                "round": index + 1,
                "amounts": amounts,
                "overflow": False,
                "total": sum(int(item["amount"]) for item in amounts),
            }
        )
    return preview


def total_budget(
    options: list[dict],
    mode: str,
    rounds: int,
    increment: int = 0,
    multiplier: float = 2.0,
) -> Optional[int]:
    """全部轮次的理论最大投入（未命中一路走完）；超上限返回 None。"""
    total = 0
    for index in range(max(1, rounds)):
        try:
            amounts = round_amounts(options, mode, index, increment, multiplier)
        except AmountOverflow:
            return None
        total += sum(int(item["amount"]) for item in amounts)
    return total


# ---------------- 开奖统计 ----------------


def _empty_faces() -> dict[str, int]:
    return {str(face): 0 for face in FACE_VALUES}


def window_stats(draws: list[dict]) -> dict:
    """draws 为按时间倒序的列表，取前 len(draws) 期做统计。"""
    count = len(draws)
    positions = [_empty_faces() for _ in range(3)]
    sums: dict[str, int] = {str(total): 0 for total in range(3, 19)}
    kinds: dict[str, int] = {kind: 0 for kind in KINDS}

    for draw in draws:
        dice = draw.get("dice") or []
        if len(dice) != 3:
            continue
        total = 0
        for index, face in enumerate(dice):
            key = str(int(face))
            total += int(face)
            if key in positions[index]:
                positions[index][key] += 1
        sums[str(total)] = sums.get(str(total), 0) + 1
        kind = draw.get("kind")
        if kind in kinds:
            kinds[kind] += 1

    return {
        "count": count,
        "positions": positions,
        "sums": sums,
        "kinds": kinds,
        "kind_rates": {kind: (kinds[kind] / count if count else 0.0) for kind in KINDS},
        "kind_theory": dict(KIND_THEORY),
        "faces_total": [sum(row.values()) for row in positions],
    }


def market_state(draws_desc: list[dict]) -> dict:
    """当前盘面：大小连续、各形态遗漏、最近一期。"""
    size_streak_kind = None
    size_streak = 0
    for draw in draws_desc:
        kind = draw.get("kind")
        if kind not in ("大", "小"):
            break
        if size_streak_kind is None:
            size_streak_kind = kind
            size_streak = 1
        elif kind == size_streak_kind:
            size_streak += 1
        else:
            break

    kind_miss: dict[str, int] = {}
    for kind in KINDS:
        miss = 0
        for draw in draws_desc:
            if draw.get("kind") == kind:
                break
            miss += 1
        kind_miss[kind] = miss

    latest = draws_desc[0] if draws_desc else None
    return {
        "latest": latest,
        "size_streak_kind": size_streak_kind,
        "size_streak": size_streak if size_streak_kind else 0,
        "straight_miss": kind_miss.get("顺子", 0),
        "leopard_miss": kind_miss.get("豹子", 0),
        "kind_miss": kind_miss,
    }


def compute_stats(draws_desc: list[dict], window: int = 50, total: Optional[int] = None) -> dict:
    """统计指定期数窗口。

    draws_desc: 按开奖时间倒序的开奖列表
    window: 期望统计的期数，超过实际可用期数时按实际最大值
    total: 库内总期数，用于提示「实际可用」
    """
    try:
        requested = int(window)
    except (TypeError, ValueError):
        requested = 50
    requested = max(1, min(10000, requested))

    available = len(draws_desc)
    effective = min(requested, available)
    subset = draws_desc[:effective]

    result = window_stats(subset)
    result.update(
        {
            "requested": requested,
            "window": effective,
            "available": available,
            "total": total if total is not None else available,
            "clamped": requested > available,
            "market": market_state(draws_desc[: max(500, effective)]),
            "recent": subset[:10],
        }
    )
    return result


# ---------------- 收益结算 ----------------

OPTION_ORDER = ("大", "小", "顺子", "豹子")
SCOPES = ("all", "live", "dry")

ODDS_KEYS = {
    "大": "odds_big_small",
    "小": "odds_big_small",
    "顺子": "odds_straight",
    "豹子": "odds_leopard",
}

ODDS_FALLBACK = {"大": 2.0, "小": 2.0, "顺子": 5.0, "豹子": 10.0}


def odds_map(settings: dict[str, Any]) -> dict[str, float]:
    odds: dict[str, float] = {}
    for option, key in ODDS_KEYS.items():
        fallback = ODDS_FALLBACK[option]
        try:
            value = float(str(settings.get(key) or fallback))
        except (TypeError, ValueError):
            value = fallback
        odds[option] = value if value > 0 else fallback
    return odds


def _bucket() -> dict:
    return {"bets": 0, "stake": 0, "returned": 0, "hits": 0}


def _scoped() -> dict:
    return {scope: _bucket() for scope in SCOPES}


def _finish(bucket: dict) -> dict:
    stake = bucket["stake"]
    net = bucket["returned"] - stake
    return {
        "bets": bucket["bets"],
        "stake": stake,
        "returned": bucket["returned"],
        "net": net,
        "hits": bucket["hits"],
        "roi": (net / stake) if stake else 0.0,
        "hit_rate": (bucket["hits"] / bucket["bets"]) if bucket["bets"] else 0.0,
    }


def compute_profit(
    rows: list[dict],
    settings: dict[str, Any],
    pending: int = 0,
    daily_days: int = 14,
    recent: int = 24,
) -> dict:
    """rows 需包含 option / amount / mode / draw_kind / topicid / draw_time。"""
    odds = odds_map(settings)

    totals = _scoped()
    by_option = {option: _scoped() for option in OPTION_ORDER}
    by_day: dict[str, dict] = {}
    rounds: set[int] = set()
    details: list[dict] = []

    for row in rows:
        try:
            amount = int(float(str(row.get("amount") or 0)))
        except (TypeError, ValueError):
            continue
        if amount <= 0:
            continue

        option = str(row.get("option") or "")
        kind = row.get("draw_kind")
        hit = bool(kind) and kind == option
        rate = odds.get(option, 2.0)
        returned = int(round(amount * rate)) if hit else 0
        scope = "live" if row.get("mode") == "live" else "dry"

        for key in ("all", scope):
            bucket = totals[key]
            bucket["bets"] += 1
            bucket["stake"] += amount
            bucket["returned"] += returned
            if hit:
                bucket["hits"] += 1

            slot = by_option.get(option)
            if slot is not None:
                target = slot[key]
                target["bets"] += 1
                target["stake"] += amount
                target["returned"] += returned
                if hit:
                    target["hits"] += 1

            stamp = str(row.get("draw_time") or row.get("created_at") or "")
            day = stamp[:10]
            if day:
                day_slot = by_day.setdefault(day, {inner: _bucket() for inner in SCOPES})
                day_target = day_slot[key]
                day_target["bets"] += 1
                day_target["stake"] += amount
                day_target["returned"] += returned
                if hit:
                    day_target["hits"] += 1

        topicid = row.get("topicid")
        if topicid is not None:
            rounds.add(int(topicid))

        if len(details) < recent:
            details.append(
                {
                    "id": row.get("id"),
                    "topicid": topicid,
                    "option": option,
                    "amount": amount,
                    "draw_kind": kind,
                    "hit": hit,
                    "odds": rate,
                    "returned": returned,
                    "net": returned - amount,
                    "mode": scope,
                    "draw_time": row.get("draw_time"),
                }
            )

    days = sorted(by_day.items(), reverse=True)[:daily_days]

    return {
        "odds": odds,
        "totals": {**_finish(totals["all"]), "rounds": len(rounds), "pending": pending},
        "live": _finish(totals["live"]),
        "dry": _finish(totals["dry"]),
        "by_option": {
            option: {scope: _finish(bucket) for scope, bucket in scoped.items()}
            for option, scoped in by_option.items()
        },
        "by_day": [
            {"date": day, **{scope: _finish(bucket) for scope, bucket in scoped.items()}}
            for day, scoped in days
        ],
        "recent": details,
    }
