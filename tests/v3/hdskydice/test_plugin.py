"""HdskyDice 插件单测：解析、统计、策略、持久化、队列调度与插件骨架。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import hdskydice
from hdskydice import analytics
from hdskydice.client import (
    Topic,
    build_body,
    parse_list_page,
    parse_title,
    parse_topic_page,
    validate_amount,
)
from hdskydice.engine import BetQueue, Monitor, place_bet
from hdskydice.store import TIME_FMT, Store

# ---------------- 解析 ----------------

LIST_HTML = """
<table>
  <tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=50003">本轮开奖时间: 2026-12-08 15:30:00 【 大 6,3,2 】</a></td></tr>
  <tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=50002">本轮开奖时间: 2026-12-08 15:00:00 【 豹子 6,6,6 】</a></td></tr>
  <tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=50001">本轮开奖时间待定</a></td></tr>
  <tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=49999">无关键字主题</a></td></tr>
</table>
"""


def test_parse_list_page_keeps_pending_and_result_rounds():
    topics = parse_list_page(LIST_HTML)
    assert [topic.topicid for topic in topics] == [50003, 50002, 50001]

    newest = topics[0]
    assert newest.kind == "大"
    assert newest.dice == (6, 3, 2)
    assert newest.draw_time == datetime(2026, 12, 8, 15, 30, 0)

    pending = topics[2]
    assert pending.pending is True
    assert pending.draw_time is None
    assert pending.has_result is False


def test_parse_title_ignores_non_draw_titles():
    assert parse_title("无关键字主题", 1) is None


def test_parse_topic_page_falls_back_to_body():
    html = """
    <html><body>
    <a href="forums.php?action=viewtopic&forumid=71&topicid=50010">查看主题 "本轮开奖时间: 2026-12-08 16:00:00"</a>
    <div class="post">本轮开奖: 4,5,4 大</div>
    </body></html>
    """
    topic = parse_topic_page(html, 50010)
    assert topic.has_result is True
    assert topic.dice == (4, 5, 4)
    assert topic.kind == "大"


def test_validate_amount_accepts_wan_suffix():
    assert validate_amount("1000") == "1000"
    assert validate_amount("1w") == "10000"
    assert validate_amount("1.5w") == "15000"
    assert build_body("大", "2w") == "大 20000"

    for bad in ("", "0", "abc", "1.5"):
        with pytest.raises(ValueError):
            validate_amount(bad)

    with pytest.raises(ValueError):
        build_body("单", "100")


# ---------------- 统计与策略 ----------------

def _draws():
    return [
        {"topicid": 5, "draw_time": "2026-12-08 15:00:00", "kind": "大", "dice": [6, 3, 2]},
        {"topicid": 4, "draw_time": "2026-12-08 14:30:00", "kind": "小", "dice": [1, 2, 3]},
        {"topicid": 3, "draw_time": "2026-12-08 14:00:00", "kind": "顺子", "dice": [2, 3, 4]},
        {"topicid": 2, "draw_time": "2026-12-08 13:30:00", "kind": "豹子", "dice": [5, 5, 5]},
        {"topicid": 1, "draw_time": "2026-12-08 13:00:00", "kind": "大", "dice": [4, 5, 4]},
    ]


def test_stats_position_distribution_and_rates():
    stats = analytics.compute_stats(_draws(), window=5)
    assert stats["window"] == 5
    assert stats["kinds"]["大"] == 2
    assert stats["kinds"]["小"] == 1
    # 1 号位出现过 6,1,2,5,4
    assert stats["positions"][0]["1"] == 1
    assert stats["positions"][0]["5"] == 1
    assert stats["kind_rates"]["大"] == pytest.approx(2 / 5)


def test_stats_clamps_window_to_available():
    stats = analytics.compute_stats(_draws(), window=50)
    assert stats["requested"] == 50
    assert stats["window"] == 5
    assert stats["clamped"] is True


def test_market_state_streak_and_misses():
    market = analytics.market_state(_draws())
    assert market["size_streak_kind"] == "大"
    assert market["size_streak"] == 1
    assert market["straight_miss"] == 2  # 顺子在倒数第 3 期
    assert market["leopard_miss"] == 3


def test_strategy_modes_and_budget():
    options = [{"option": "大", "amount": "1000"}]

    fixed = analytics.round_amounts(options, analytics.MODE_FIXED, 2)
    assert fixed[0]["amount"] == "1000"

    step = analytics.round_amounts(options, analytics.MODE_STEP, 2, increment=500)
    assert step[0]["amount"] == "2000"

    multiply = analytics.round_amounts(options, analytics.MODE_MULTIPLY, 3, multiplier=2)
    assert multiply[0]["amount"] == "8000"

    assert analytics.total_budget(options, analytics.MODE_FIXED, 3) == 3000
    assert analytics.total_budget(options, analytics.MODE_MULTIPLY, 3, multiplier=2) == 7000

    with pytest.raises(analytics.AmountOverflow):
        analytics.round_amounts(options, analytics.MODE_MULTIPLY, 30, multiplier=2)


def test_strategy_hit_detection_and_validation():
    options = [{"option": "大", "amount": "1000"}, {"option": "顺子", "amount": "500"}]
    assert analytics.is_win(options, "大") is True
    assert analytics.is_win(options, "小") is False
    assert analytics.is_win(options, None) is False

    with pytest.raises(analytics.StrategyError):
        analytics.mode_of("martingale")
    with pytest.raises(analytics.StrategyError):
        analytics.clean_multiplier(1)


def test_profit_settlement_splits_live_and_dry():
    rows = [
        {"id": 1, "topicid": 5, "option": "大", "amount": "1000", "mode": "live", "draw_kind": "大",
         "draw_time": "2026-12-08 15:00:00"},
        {"id": 2, "topicid": 4, "option": "大", "amount": "1000", "mode": "dry_run", "draw_kind": "小",
         "draw_time": "2026-12-08 14:30:00"},
    ]
    settings = {"odds_big_small": 2, "odds_straight": 5, "odds_leopard": 10}
    profit = analytics.compute_profit(rows, settings, pending=1)

    assert profit["totals"]["bets"] == 2
    assert profit["totals"]["stake"] == 2000
    assert profit["totals"]["returned"] == 2000
    assert profit["totals"]["net"] == 0
    assert profit["totals"]["pending"] == 1

    assert profit["live"]["hits"] == 1
    assert profit["live"]["net"] == 1000
    assert profit["dry"]["net"] == -1000


# ---------------- 持久化 ----------------

def test_store_roundtrip_and_dedup(tmp_path: Path):
    store = Store(tmp_path / "data")
    assert store.count_draws() == 0

    assert store.upsert_draw(1, "2026-12-08 13:00:00", "大", (4, 5, 4)) is True
    # 同一条重复写入不算新增
    assert store.upsert_draw(1, "2026-12-08 13:00:00", "大", (4, 5, 4)) is False
    assert store.upsert_draw(2, "2026-12-08 13:30:00", "豹子", [5, 5, 5]) is True
    # 信息不全直接丢弃
    assert store.upsert_draw(3, None, "小", (1, 2, 3)) is False

    assert store.count_draws() == 2
    assert store.get_draw(2)["kind"] == "豹子"

    # 重新打开后数据还在
    reopened = Store(tmp_path / "data")
    assert reopened.count_draws() == 2
    assert reopened.latest_draw()["topicid"] == 2


def test_store_import_seed_from_jsonl(tmp_path: Path):
    seed = tmp_path / "hdsky_draws_raw.jsonl"
    lines = [
        {"topicid": 100, "draw_time": "2026-03-01 15:18:13", "kind": "大", "dice": "4,5,4"},
        {"topicid": 101, "draw_time": "2026-03-02 15:18:13", "body_line": "5,5,5 豹子", "dice": None},
        {"topicid": 102, "draw_time": "2026-03-03 15:18:13", "title_result": "小 1,2,3"},
        {"topicid": 103, "draw_time": None},
        "not-a-dict",
    ]
    seed.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")

    store = Store(tmp_path / "data")
    result = store.import_seed(seed)

    assert result["ok"] is True
    assert result["imported"] == 3
    assert result["total"] == 3
    assert store.get_draw(101)["kind"] == "豹子"
    assert store.get_draw(102)["dice"] == [1, 2, 3]


def test_store_bets_and_settlement(tmp_path: Path):
    store = Store(tmp_path / "data")
    store.upsert_draw(7, "2026-12-08 15:00:00", "大", (6, 3, 2))
    store.add_bet(7, "大", "1000", "大 1000", "dry_run", "dry_run", "模拟")
    store.add_bet(8, "小", "500", "小 500", "live", "submitted", "已提交")

    assert store.bet_exists(7, "大") is True
    assert store.bet_exists(7, "小") is False
    assert store.pending_bet_count() == 1  # 第 8 轮还没开奖

    settled = store.settled_bets()
    assert len(settled) == 1
    assert settled[0]["draw_kind"] == "大"


# ---------------- 队列调度 ----------------

def _fake_monitor(store: Store, draw_at: datetime, result: bool = False) -> Monitor:
    monitor = Monitor(
        store,
        {
            "cookie": "x",
            "poll_seconds": 30,
            "draw_delay_seconds": 30,
            "bet_interval_seconds": 5,
            "live_trading": False,
            "notify": False,
        },
    )
    topic = Topic(topicid=900, title="本轮开奖时间", draw_time=draw_at)
    if result:
        topic.kind = "大"
        topic.dice = (6, 3, 2)
    monitor._current = topic
    return monitor


def test_queue_plans_and_sends_dry_run(tmp_path: Path):
    store = Store(tmp_path / "data")
    monitor = _fake_monitor(store, datetime.now() + timedelta(minutes=10))
    queue = BetQueue(store, monitor)

    snapshot = queue.start_task(
        options=[{"option": "大", "amount": "1000"}],
        rounds=2,
        interval=0,
        live=False,
        mode=analytics.MODE_FIXED,
    )
    assert snapshot["status"] == "running"
    assert snapshot["rounds_total"] == 2

    queue.tick()  # 排入本轮条目
    queue.tick()  # 到点发送

    bets = store.recent_bets()
    assert len(bets) == 1
    assert bets[0]["mode"] == "dry_run"
    assert bets[0]["topicid"] == 900
    assert bets[0]["amount"] == "1000"

    latest = queue.snapshot()
    assert latest["rounds_done"] == 1
    assert latest["items"][0]["status"] == "sent"


def test_queue_stops_on_win(tmp_path: Path):
    store = Store(tmp_path / "data")
    monitor = _fake_monitor(store, datetime.now() + timedelta(minutes=10))
    queue = BetQueue(store, monitor)
    queue.start_task(
        options=[{"option": "大", "amount": "1000"}],
        rounds=5,
        interval=0,
        live=False,
    )
    queue.tick()
    queue.tick()

    # 本轮开奖命中「大」
    store.upsert_draw(900, "2026-12-08 15:00:00", "大", (6, 3, 2))
    queue.tick()

    snapshot = queue.snapshot()
    assert snapshot["status"] == "done"
    assert snapshot["stop_reason"] == "win"
    assert snapshot["win_kind"] == "大"


def test_place_bet_rejects_duplicates_and_closed_rounds(tmp_path: Path):
    store = Store(tmp_path / "data")
    client = hdskydice.client.HdskyClient(cookie="x")
    topic = Topic(topicid=901, title="本轮开奖时间", draw_time=datetime.now() + timedelta(minutes=5))

    first = place_bet(store, client, topic, "大", "1000", live=False)
    assert first["ok"] is True

    duplicate = place_bet(store, client, topic, "大", "1000", live=False)
    assert duplicate["status"] == "duplicate"

    closed = Topic(topicid=902, title="本轮开奖时间", draw_time=datetime.now() - timedelta(minutes=1))
    assert place_bet(store, client, closed, "小", "1000", live=False)["status"] == "closed"


# ---------------- 插件骨架 ----------------

def sys_modules_plugin_base():
    import sys

    return sys.modules["app.sdk.plugin"]._PluginBase


def test_plugin_metadata_and_form(monkeypatch, tmp_path):
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)
    plugin = hdskydice.HdskyDice()

    assert plugin.plugin_version == "1.0.0"
    assert hdskydice.CONFIG_DEFAULTS["live_trading"] is False

    form, defaults = plugin.get_form()
    assert form[0]["component"] == "VForm"
    assert defaults["bet_options"] == "大:1000"
    assert defaults["enabled"] is False


def test_plugin_disabled_state(monkeypatch, tmp_path):
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)
    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False})

    assert plugin.get_state() is False
    page = plugin.get_page()
    assert page and page[0]["component"] == "VAlert"
    assert plugin.get_dashboard() is None
    plugin.stop_service()


def test_plugin_enabled_without_cookie_shows_hint(monkeypatch, tmp_path):
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)
    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": True, "cookie": ""})

    try:
        assert plugin.get_state() is True
        page = plugin.get_page()
        assert page and "Cookie" in page[0]["props"]["text"]
        # 未配置 Cookie 时仪表板给提示而不是空白
        dashboard = plugin.get_dashboard()
        assert dashboard is not None
    finally:
        plugin.stop_service()


def test_parse_options_from_config_text():
    parsed = hdskydice.HdskyDice._parse_options("大:1000,小：500\n顺子=200")
    assert parsed == [
        {"option": "大", "amount": "1000"},
        {"option": "小", "amount": "500"},
        {"option": "顺子", "amount": "200"},
    ]

    with pytest.raises(ValueError):
        hdskydice.HdskyDice._parse_options("")
    with pytest.raises(ValueError):
        hdskydice.HdskyDice._parse_options("中:1000")
