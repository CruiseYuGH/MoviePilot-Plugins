"""SkyRelief 单测：魔力解析、资格判定、压空 → 领取 → 核对 的完整流程。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import skyrelief
from skyrelief import SkyRelief
from skyrelief.client import Round, build_body, parse_bonus, parse_list_page, parse_topic_page
from skyrelief.flow import FlowWorker, fmt_time, parse_time
from skyrelief.store import Store

# ---------------- 解析 ----------------

INDEX_HTML = """
<html><body>
<div>欢迎回来, <b>tester</b> [<a href="logout.php?key=1">退出</a>]</div>
<div>魔力值 [<a href="mybonus.php?action=exchange">使用</a>]: 1,234,567.8</div>
<div>邀请 [<a href="invite.php">发送</a>]</div>
</body></html>
"""

MYBONUS_HTML = """
<html><body><table>
<tr><td class="rowhead">魔力值</td><td>88,000</td></tr>
</table></body></html>
"""

LOGIN_HTML = """
<html><body><form action="login.php"><input name="username"></form></body></html>
"""

LIST_HTML = """
<table>
  <tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=50003">本轮开奖时间: 2026-12-10 19:00:00</a></td></tr>
  <tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=50002">本轮开奖时间: 2026-12-10 18:30:00 【 大 6,3,2 】</a></td></tr>
  <tr><td><a href="forums.php?action=viewtopic&forumid=71&topicid=50001">随便聊聊</a></td></tr>
</table>
"""

TOPIC_HTML = """
<html><head><title>查看主题 "本轮开奖时间: 2026-12-10 18:30:00"</title></head>
<body><div>本轮开奖: 6,3,2 大</div></body></html>
"""


def test_parse_bonus_from_index_page():
    assert parse_bonus(INDEX_HTML) == 1234567.8


def test_parse_bonus_from_mybonus_page():
    assert parse_bonus(MYBONUS_HTML) == 88000.0


def test_parse_bonus_returns_none_on_login_page():
    """登录页上有一堆数字，绝不能当成魔力，否则会误判资格。"""
    assert parse_bonus(LOGIN_HTML) is None


def test_parse_time_accepts_label_prefixed_text():
    """规则 4：允许直接粘贴「上次申请时间 2026-12-08 10:48:24」整段。"""
    parsed = parse_time("上次申请时间\t2026-12-08 10:48:24")
    assert parsed is not None
    assert fmt_time(parsed) == "2026-12-08 10:48:24"


def test_build_body_supports_w_suffix():
    assert build_body("豹子", "10w") == "豹子 100000"
    assert build_body("豹子", 100000) == "豹子 100000"


def test_parse_list_page_and_open_round_pick():
    rounds = parse_list_page(LIST_HTML)
    assert [item.topicid for item in rounds] == [50003, 50002]
    assert rounds[0].has_result is False
    assert rounds[1].kind == "大"


def test_parse_topic_page_reads_body_result():
    round_ = parse_topic_page(TOPIC_HTML, 50002)
    assert round_.has_result is True
    assert round_.dice == (6, 3, 2)
    assert round_.kind == "大"


# ---------------- 流程桩 ----------------

class Clock:
    def __init__(self) -> None:
        self.value = 1_000_000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float = 1000.0) -> None:
        self.value += seconds


class FakeClient:
    """只提供流程用到的那几个方法，下注/回帖都记账不发出。"""

    def __init__(self, bonus: float, rounds: list[Round] | None = None) -> None:
        self.bonus = bonus
        self.rounds = rounds or []
        self.replies: list[tuple[int, str]] = []
        self.reply_ok = True
        self.closed = False

    def fetch_bonus(self) -> float:
        return self.bonus

    def fetch_open_round(self):
        for item in self.rounds:
            if not item.has_result:
                return item
        return None

    def fetch_round(self, topicid: int):
        for item in self.rounds:
            if item.topicid == topicid:
                return item
        raise AssertionError(f"没有轮次 {topicid}")

    def reply(self, topicid: int, body: str) -> dict:
        self.replies.append((topicid, body))
        return {"ok": self.reply_ok, "message": "已提交", "status": 302}

    def check_login(self) -> dict:
        return {"ok": True, "message": "Cookie 有效", "bonus": self.bonus}

    def close(self) -> None:
        self.closed = True

    # 测试辅助：模拟这一轮开奖
    def settle(self, topicid: int, kind: str, dice: tuple[int, int, int]) -> None:
        for item in self.rounds:
            if item.topicid == topicid:
                item.kind = kind
                item.dice = dice
                return
        raise AssertionError(f"没有轮次 {topicid}")


def make_config(**overrides) -> dict:
    config = {
        **skyrelief.CONFIG_DEFAULTS,
        "enabled": True,
        "notify": False,
        "live_trading": True,
        "auto_bet": True,
        "auto_claim": True,
        "claim_interval_days": 7,
        "broke_threshold": 1000,
        "bet_amount": 100000,
        "max_rounds": 20,
        "poll_seconds": 10,
        "claim_topic_id": 49625,
        "claim_body": "天空天空我爱你，有如老鼠爱大米",
        "verify_delay": 60,
        "verify_gain": 100000,
        "verify_retries": 3,
        "last_claim_time": fmt_time(datetime.now() - timedelta(days=8)),
    }
    config.update(overrides)
    return config


def open_round(topicid: int = 50001) -> Round:
    return Round(
        topicid=topicid,
        title=f"本轮开奖时间: {fmt_time(datetime.now() + timedelta(hours=1))}",
        draw_time=datetime.now() + timedelta(hours=1),
    )


@pytest.fixture()
def harness(tmp_path):
    store = Store(str(tmp_path))
    clock = Clock()
    holder: dict = {}

    def factory(config):
        return holder["client"]

    def build(client: FakeClient, **overrides):
        holder["client"] = client
        config = make_config(**overrides)
        worker = FlowWorker(store, lambda: config, client_factory=factory, clock=clock)
        return worker, config

    return store, clock, build


# ---------------- 流程 ----------------

def test_not_due_interval_does_nothing(harness):
    store, clock, build = harness
    client = FakeClient(500, [open_round()])
    worker, _ = build(client, last_claim_time=fmt_time(datetime.now() - timedelta(days=3)))

    worker.start_flow("test")
    worker.tick()

    state = store.state()
    assert state["phase"] == "done"
    assert state["reason"] == "not_due"
    assert state["running"] is False
    assert client.replies == []


def test_burn_then_claim_then_verified(harness):
    """规则 1→2→3→5 的完整链路：下注压空、回帖领取、一分钟核对到账。"""
    store, clock, build = harness
    client = FakeClient(250_000, [open_round(50001)])
    worker, _ = build(client)

    worker.start_flow("test")
    worker.tick()  # checking → betting
    assert store.state()["phase"] == "betting"

    worker.tick()  # betting → waiting_result，押 10w
    assert client.replies == [(50001, "豹子 100000")]
    state = store.state()
    assert state["phase"] == "waiting_result"
    assert state["bet"]["amount"] == 100000

    client.settle(50001, "大", (6, 3, 2))
    client.bonus = 500  # 输光后只剩零头，低于阈值
    clock.advance()
    worker.tick()  # waiting → claiming
    assert store.state()["phase"] == "claiming"

    worker.tick()  # claiming → verifying，回帖领取
    assert client.replies[-1] == (49625, "天空天空我爱你，有如老鼠爱大米")
    state = store.state()
    assert state["phase"] == "verifying"
    assert state["verify"]["base"] == 500

    client.bonus = 100_500  # 发放 10w
    clock.advance(120)
    worker.tick()

    state = store.state()
    assert state["phase"] == "done"
    assert state["reason"] == "claimed"
    assert state["running"] is False
    assert state["last_claim"]
    assert store.bets(5)[0]["amount"] == 100000


def test_winning_leopard_stops_betting(harness):
    store, clock, build = harness
    client = FakeClient(250_000, [open_round(50001)])
    worker, _ = build(client)
    worker.start_flow("test")
    worker.tick()
    worker.tick()

    client.settle(50001, "豹子", (6, 6, 6))
    clock.advance()
    worker.tick()

    state = store.state()
    assert state["phase"] == "done"
    assert state["reason"] == "win"
    # 命中后不再下注、也不去领救济金
    assert len(client.replies) == 1


def test_await_confirm_when_auto_claim_off(harness):
    store, clock, build = harness
    client = FakeClient(500, [open_round()])
    worker, _ = build(client, auto_claim=False)

    worker.start_flow("test")
    worker.tick()

    state = store.state()
    assert state["phase"] == "await_confirm"
    assert client.replies == []

    worker.confirm_claim()
    assert store.state()["phase"] == "claiming"
    worker.tick()
    assert client.replies[-1][0] == 49625


def test_dry_run_never_posts_claim(harness):
    store, clock, build = harness
    client = FakeClient(250_000, [open_round()])
    worker, _ = build(client, live_trading=False)

    worker.start_flow("test")
    worker.tick()   # checking → betting
    worker.tick()   # betting → 模拟下注
    assert store.bets(5)[0]["mode"] == "dry_run"

    client.settle(50001, "小", (1, 2, 3))
    client.bonus = 500
    clock.advance()
    worker.tick()   # waiting → claiming
    worker.tick()   # claiming：模拟模式不回帖

    state = store.state()
    assert state["phase"] == "done"
    assert state["reason"] == "dry_run"
    assert client.replies == []


def test_bet_uses_remaining_balance_when_below_one_bet(harness):
    store, clock, build = harness
    client = FakeClient(5_000, [open_round()])
    worker, _ = build(client)
    worker.start_flow("test")
    worker.tick()
    worker.tick()
    assert client.replies == [(50001, "豹子 5000")]


def test_verify_retries_then_mark_unverified(harness):
    store, clock, build = harness
    client = FakeClient(500, [open_round()])
    worker, _ = build(client, verify_retries=2)
    worker.start_flow("test")
    worker.tick()
    worker.tick()  # 直接进 claiming（魔力已低于阈值）
    worker.tick()  # claiming → verifying

    for _ in range(3):
        clock.advance(120)
        worker.tick()

    state = store.state()
    assert state["phase"] == "unverified"
    assert state["verify"]["result"] == "not_seen"


# ---------------- 插件外壳 ----------------

def test_plugin_metadata_and_defaults():
    assert SkyRelief.plugin_name == "HDSky 救济金"
    assert SkyRelief.plugin_version == "1.0.0"
    assert SkyRelief.plugin_config_prefix == "skyrelief_"
    # 默认必须是模拟模式，且自动回帖关闭
    assert skyrelief.CONFIG_DEFAULTS["live_trading"] is False
    assert skyrelief.CONFIG_DEFAULTS["auto_claim"] is False
    assert skyrelief.CONFIG_DEFAULTS["claim_topic_id"] == 49625


def test_all_api_endpoints_return_strict_envelope(monkeypatch, tmp_path):
    """详情页按钮由宿主 PageRender 调用，必须严格三段式：success / message / data。"""
    base = sys.modules["app.sdk.plugin"]._PluginBase
    monkeypatch.setattr(base, "get_data_path", lambda self: tmp_path)

    plugin = SkyRelief()
    plugin.init_plugin({"enabled": True, "use_site": False, "cookie": "sid=1"})

    fake = FakeClient(250_000, [open_round(50001)])
    plugin._worker._client_factory = lambda config: fake
    plugin._worker.close_client()

    calls = {
        "/status": plugin.api_status,
        "/stop": plugin.api_stop,
        "/claim": plugin.api_claim,
        "/resume": plugin.api_resume,
        "/resume": plugin.api_resume,
        "/bet": lambda: plugin.api_bet("10w"),
        "/check": plugin.api_check,
        "/refresh": plugin.api_refresh,
        "/check_cookie": plugin.api_check_cookie,
        "/start": plugin.api_start,
    }
    for path, call in calls.items():
        payload = call()
        assert set(payload) == {"success", "message", "data"}, f"{path} 顶层字段 {set(payload)}"
        assert isinstance(payload["success"], bool), path
        assert isinstance(payload["message"], str), path
        assert isinstance(payload["data"], dict), path

    registered = {route["path"] for route in plugin.get_api()}
    assert registered == set(calls)
    for route in plugin.get_api():
        assert route["response_model"] is not None, route["path"]
        assert route["auth"] == "bear"

    plugin.stop_service()


def test_check_reports_next_action(monkeypatch, tmp_path):
    base = sys.modules["app.sdk.plugin"]._PluginBase
    monkeypatch.setattr(base, "get_data_path", lambda self: tmp_path)

    plugin = SkyRelief()
    plugin.init_plugin({
        "enabled": True, "use_site": False, "cookie": "sid=1",
        "last_claim_time": fmt_time(datetime.now() - timedelta(days=8)),
        "broke_threshold": 1000,
    })
    fake = FakeClient(800, [open_round()])
    plugin._worker._client_factory = lambda config: fake
    plugin._worker.close_client()

    payload = plugin.api_check()
    assert payload["success"] is True
    assert payload["data"]["due"] is True
    assert payload["data"]["broke"] is True
    assert payload["data"]["next_action"] == "claim"

    fake.bonus = 250_000
    payload = plugin.api_check()
    assert payload["data"]["next_action"] == "burn"

    plugin._config["last_claim_time"] = fmt_time(datetime.now() - timedelta(days=2))
    payload = plugin.api_check()
    assert payload["data"]["due"] is False
    assert payload["data"]["next_action"] == "wait"

    plugin.stop_service()


def test_page_and_dashboard_require_cookie(monkeypatch, tmp_path):
    base = sys.modules["app.sdk.plugin"]._PluginBase
    monkeypatch.setattr(base, "get_data_path", lambda self: tmp_path)

    plugin = SkyRelief()
    plugin.init_plugin({"enabled": True, "use_site": False})

    assert plugin.get_dashboard_meta() == [{"key": "skyrelief", "name": "HDSky 救济金"}]
    dashboard = plugin.get_dashboard("skyrelief")
    assert dashboard is not None
    assert dashboard[2][0]["component"] == "VAlert"  # 没 Cookie 时给提示，不白屏

    page = plugin.get_page()
    assert isinstance(page, list) and page
    assert page[0]["component"] == "VAlert"
    plugin.stop_service()
