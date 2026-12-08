"""HdskyDice 插件单测：解析、统计、策略、持久化、队列调度与插件骨架。"""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import hdskydice
from hdskydice import analytics
from hdskydice.client import (
    Topic,
    HdskyClient,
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

    assert plugin.plugin_version == "1.1.1"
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


# ---------------- 历史数据导入 ----------------

def _write_seed(path: Path, count: int = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "topicid": 1000 + index,
            "draw_time": f"2026-03-{index + 1:02d} 15:18:13",
            "kind": "大",
            "dice": "4,5,4",
        }
        for index in range(count)
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    return path


def test_seed_candidates_put_configured_absolute_path_first(monkeypatch, tmp_path):
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path / "HdskyDice")
    plugin = hdskydice.HdskyDice()
    plugin._config = {"seed_file": "/srv/seed/custom.jsonl"}

    candidates = plugin._seed_candidates()
    assert str(candidates[0]) == "/srv/seed/custom.jsonl"
    # 相对路径按插件数据目录展开，并带上默认文件名作为兜底
    assert tmp_path / "HdskyDice" / "hdsky_draws_raw.jsonl" in candidates
    assert tmp_path / "HdskyDice" / "seed" / "hdsky_draws_raw.jsonl" in candidates


def test_seed_search_finds_nested_file_in_data_dir(monkeypatch, tmp_path):
    data = tmp_path / "HdskyDice"
    seed = _write_seed(data / "import" / "hdsky_draws_raw.jsonl")
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: data)

    plugin = hdskydice.HdskyDice()
    plugin._config = {"seed_file": "hdsky_draws_raw.jsonl"}
    assert plugin._search_seed() == seed


def test_seed_search_checks_sibling_hdsky_dir(monkeypatch, tmp_path):
    data = tmp_path / "plugins" / "HdskyDice"
    seed = _write_seed(tmp_path / "plugins" / "hdsky_migrated" / "old" / "hdsky_draws_raw.jsonl")
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: data)

    plugin = hdskydice.HdskyDice()
    plugin._config = {}
    assert plugin._search_seed() == seed


def test_seed_search_ignores_unrelated_sibling_dirs(monkeypatch, tmp_path):
    data = tmp_path / "plugins" / "HdskyDice"
    _write_seed(tmp_path / "plugins" / "SomeOtherPlugin" / "hdsky_draws_raw.jsonl")
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: data)

    plugin = hdskydice.HdskyDice()
    plugin._config = {}
    assert plugin._search_seed() is None


def test_seed_search_accepts_alternate_filename(monkeypatch, tmp_path):
    seed = _write_seed(tmp_path / "seed" / "draws.jsonl", count=2)
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)
    plugin = hdskydice.HdskyDice()
    plugin._config = {}

    assert plugin._search_seed() == seed


def test_init_imports_seed_from_data_dir(monkeypatch, tmp_path):
    _write_seed(tmp_path / "hdsky_draws_raw.jsonl", count=4)
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False})
    try:
        assert plugin._store.count_draws() == 4
        info = plugin._seed_info()
        assert info["found"] is True
        assert info["path"] == str(tmp_path / "hdsky_draws_raw.jsonl")
        assert info["imported"] == 4
    finally:
        plugin.stop_service()


def test_api_import_seed_reports_missing_and_expected_path(monkeypatch, tmp_path):
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)
    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False})
    try:
        result = plugin.api_import_seed()
        assert result["success"] is False
        assert str(tmp_path / "hdsky_draws_raw.jsonl") in result["message"]
        assert result["data"]["seed"]["expected"].endswith("hdsky_draws_raw.jsonl")

        # 放好文件后不重启也能导入，重复导入按期号合并
        _write_seed(tmp_path / "hdsky_draws_raw.jsonl", count=2)
        first = plugin.api_import_seed()
        assert first["success"] is True
        assert first["data"]["imported"] == 2 and first["data"]["total"] == 2

        again = plugin.api_import_seed()
        assert again["success"] is True
        assert again["data"]["imported"] == 0 and again["data"]["total"] == 2
    finally:
        plugin.stop_service()


def test_api_import_seed_with_explicit_path(monkeypatch, tmp_path):
    seed = _write_seed(tmp_path / "outside" / "custom.jsonl", count=3)
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path / "HdskyDice")
    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False})
    try:
        result = plugin.api_import_seed(path=str(seed))
        assert result["success"] is True
        assert result["data"]["imported"] == 3
        assert plugin._seed_info()["path"] == str(seed)

        missing = plugin.api_import_seed(path=str(tmp_path / "nope.jsonl"))
        assert missing["success"] is False
        assert "不存在" in missing["message"]
    finally:
        plugin.stop_service()


def test_page_shows_seed_path_without_cookie(monkeypatch, tmp_path):
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)
    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": True, "cookie": ""})
    try:
        page = plugin.get_page()
        assert page[1]["component"] == "VCard"
        text = page[1]["content"][1]["content"][0]["text"]
        assert "未导入" in text
        assert str(tmp_path / "hdsky_draws_raw.jsonl") in text
    finally:
        plugin.stop_service()


# ---------------- 站点凭证 ----------------

def _fake_site(**kwargs):
    base = {
        "id": 3,
        "name": "天空",
        "domain": "hdsky.me",
        "url": "https://hdsky.me",
        "cookie": "c_secure=abc; uid=1",
        "ua": "UA-FROM-SITE",
        "proxy": True,
    }
    base.update(kwargs)
    return types.SimpleNamespace(**base)


def _install_site_stub(monkeypatch, sites, proxy=None) -> None:
    """桩掉站点管理与宿主配置，验证凭证解析逻辑。"""
    app_db = types.ModuleType("app.db")
    app_db.__path__ = []  # type: ignore[attr-defined]
    oper = types.ModuleType("app.db.oper")
    oper.__path__ = []  # type: ignore[attr-defined]
    site_module = types.ModuleType("app.db.oper.site")

    class _SiteOper:
        def list_order_by_pri(self):
            return list(sites)

    site_module.SiteOper = _SiteOper
    sdk_config = types.ModuleType("app.sdk.config")
    sdk_config.settings = types.SimpleNamespace(PROXY=proxy)

    monkeypatch.setitem(sys.modules, "app.db", app_db)
    monkeypatch.setitem(sys.modules, "app.db.oper", oper)
    monkeypatch.setitem(sys.modules, "app.db.oper.site", site_module)
    monkeypatch.setitem(sys.modules, "app.sdk.config", sdk_config)


def test_auth_reads_cookie_ua_proxy_from_site(monkeypatch, tmp_path):
    _install_site_stub(monkeypatch, [_fake_site()], proxy={"http": "http://p:7890", "https": "http://p:7890"})
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False})
    try:
        auth = plugin._auth
        assert auth["cookie"] == "c_secure=abc; uid=1"
        assert auth["ua"] == "UA-FROM-SITE"
        assert auth["proxy"] == "http://p:7890"
        assert auth["base_url"] == "https://hdsky.me"
        assert "天空" in auth["source"]
        assert plugin._engine_config["ua"] == "UA-FROM-SITE"
    finally:
        plugin.stop_service()


def test_auth_prefers_selected_site_id(monkeypatch, tmp_path):
    sites = [
        _fake_site(id=1, name="天空", domain="hdsky.me", cookie="first=1"),
        _fake_site(id=9, name="天空备份", domain="hdsky.me", cookie="second=2"),
    ]
    _install_site_stub(monkeypatch, sites)
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False, "site_id": 9})
    try:
        assert plugin._auth["cookie"] == "second=2"
        assert plugin._auth["site_id"] == 9
    finally:
        plugin.stop_service()


def test_auth_falls_back_to_manual_cookie_when_site_has_none(monkeypatch, tmp_path):
    _install_site_stub(monkeypatch, [_fake_site(cookie="")])
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False, "cookie": "manual=1"})
    try:
        assert plugin._auth["cookie"] == "manual=1"
        assert "回退" in plugin._auth["note"]
    finally:
        plugin.stop_service()


def test_auth_uses_manual_when_site_reading_disabled(monkeypatch, tmp_path):
    _install_site_stub(monkeypatch, [_fake_site()])
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    plugin.init_plugin(
        {"enabled": False, "use_site": False, "cookie": "manual=2", "proxy": "http://manual:8080"}
    )
    try:
        assert plugin._auth["cookie"] == "manual=2"
        assert plugin._auth["source"] == "手动配置"
        assert plugin._auth["proxy"] == "http://manual:8080"
        assert plugin._auth["ua"] == ""
    finally:
        plugin.stop_service()


def test_auth_keeps_manual_proxy_when_site_proxy_off(monkeypatch, tmp_path):
    _install_site_stub(monkeypatch, [_fake_site(proxy=False)], proxy={"https": "http://host:7890"})
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False, "proxy": "http://manual:8080"})
    try:
        assert plugin._auth["proxy"] == "http://manual:8080"
    finally:
        plugin.stop_service()


def test_auth_without_site_management_module(monkeypatch, tmp_path):
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)
    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False, "cookie": "manual=3"})
    try:
        assert plugin._auth["cookie"] == "manual=3"
        assert "站点管理" in plugin._auth["note"]
    finally:
        plugin.stop_service()


def test_form_lists_sites_with_hdsky_first(monkeypatch, tmp_path):
    sites = [
        _fake_site(id=1, name="某站", domain="other.example", cookie="x"),
        _fake_site(id=2, name="天空", domain="hdsky.me", cookie="y"),
    ]
    _install_site_stub(monkeypatch, sites)
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    form, defaults = plugin.get_form()
    payload = json.dumps(form, ensure_ascii=False)

    assert '"model": "site_id"' in payload
    assert defaults["use_site"] is True
    items = plugin._site_items()
    assert items[0]["value"] == 2
    assert items[0]["title"].startswith("天空")
    assert {item["value"] for item in items} == {1, 2}


def test_client_uses_site_ua_and_base_url():
    client = HdskyClient(
        cookie="c=1",
        ua="UA-SITE",
        base_url="https://mirror.hdsky.me/",
    )
    try:
        headers = client._headers()
        assert headers["User-Agent"] == "UA-SITE"
        assert headers["Cookie"] == "c=1"
        assert client.list_url == "https://mirror.hdsky.me/forums.php?action=viewforum&forumid=71"
        assert "topicid=42" in client.topic_url(42)
    finally:
        client.close()

    default_client = HdskyClient(cookie="c=1")
    try:
        assert default_client.base_url == "https://hdsky.me"
        assert default_client._headers()["User-Agent"].startswith("Mozilla/5.0")
    finally:
        default_client.close()


def test_refresh_auth_picks_up_new_site_cookie(monkeypatch, tmp_path):
    site = _fake_site(cookie="old=1")
    _install_site_stub(monkeypatch, [site])
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False})
    try:
        assert plugin._auth["cookie"] == "old=1"

        site.cookie = "new=2"
        plugin._refresh_auth()
        assert plugin._auth["cookie"] == "new=2"
        assert plugin._engine_config["cookie"] == "new=2"
    finally:
        plugin.stop_service()


def test_page_round_card_shows_site_source(monkeypatch, tmp_path):
    _install_site_stub(monkeypatch, [_fake_site(proxy=False)])
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)

    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": True})
    try:
        page = plugin.get_page()
        text = page[1]["content"][1]["text"]
        assert "站点管理" in text and "天空" in text
        assert plugin.api_state()["data"]["auth"]["has_cookie"] is True
    finally:
        plugin.stop_service()


def test_all_api_endpoints_return_strict_envelope(monkeypatch, tmp_path):
    """get_page() 的按钮由宿主 PageRender 调用，必须是 success/message/data 三字段。

    多一个字段（比如把 seed 放顶层）少一个字段，宿主都会判为「服务器返回了无效响应」。
    """
    monkeypatch.setattr(sys_modules_plugin_base(), "get_data_path", lambda self: tmp_path)
    plugin = hdskydice.HdskyDice()
    plugin.init_plugin({"enabled": False})
    try:
        calls = {
            "/state": plugin.api_state,
            "/history": plugin.api_history,
            "/refresh": plugin.api_refresh,
            "/check_cookie": plugin.api_check_cookie,
            "/bet": lambda: plugin.api_bet("大", "1000"),
            "/queue_start": plugin.api_queue_start,
            "/queue_stop": plugin.api_queue_stop,
            "/queue_resume": plugin.api_queue_resume,
            "/queue_finish": plugin.api_queue_finish,
            "/import_seed": plugin.api_import_seed,
        }
        for path, call in calls.items():
            payload = call()
            assert isinstance(payload, dict), path
            assert set(payload) == {"success", "message", "data"}, f"{path} 顶层字段是 {set(payload)}"
            assert isinstance(payload["success"], bool), path
            assert isinstance(payload["message"], str), path
            assert isinstance(payload["data"], dict), path

        # 每个注册的路由都要声明 response_model，否则 OpenAPI 里查不到结构
        registered = {route["path"]: route for route in plugin.get_api()}
        assert set(registered) == set(calls)
        for path, route in registered.items():
            assert route.get("response_model") is not None, f"{path} 缺少 response_model"
    finally:
        plugin.stop_service()
