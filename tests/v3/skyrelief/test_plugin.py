"""SkyRelief 单测：魔力解析、资格判定、压空 → 领取 → 核对 的完整流程。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import skyrelief
from skyrelief import SkyRelief
from skyrelief.client import HdskyError, Round, build_body, parse_bonus, parse_list_page, parse_topic_page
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
        self.bonus_reads = 0
        self.error: Exception | None = None

    def fetch_bonus(self) -> float:
        self.bonus_reads += 1
        if self.error is not None:
            raise self.error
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
        # 流程用例默认关掉到点自启，免得空闲 tick 把流程又拉起来
        "auto_schedule": False,
        "auto_retry_minutes": 30,
        "auto_retry_max": 3,
        "cookie": "sid=test",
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

    def build(client: FakeClient, on_claimed=None, **overrides):
        holder["client"] = client
        config = make_config(**overrides)
        worker = FlowWorker(store, lambda: config, client_factory=factory, clock=clock,
                            on_claimed=on_claimed)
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


# ---------------- 步骤 7：到账后用救济金继续押 ----------------


def test_after_claim_keeps_burning_until_broke(harness):
    """到账后继续押：救济金也押完 → 结束并等下周。"""
    store, clock, build = harness
    client = FakeClient(500, [open_round(50001)])
    worker, _ = build(client, burn_after_claim=True)

    worker.start_flow("test")
    worker.tick()  # 魔力已 ≤ 阈值 → claiming
    assert store.state()["phase"] == "claiming"

    worker.tick()  # 回帖领取 → verifying
    assert client.replies[-1][0] == 49625

    client.bonus = 100_500  # 救济金到账 10w
    clock.advance(120)
    worker.tick()

    state = store.state()
    assert state["phase"] == "betting"     # 不是 done，而是接着押
    assert state["stage"] == "burn"
    assert state["running"] is True
    assert worker.snapshot()["phase_text"].startswith("到账后压空")

    before = len(client.replies)
    worker.tick()  # 用救济金押一注
    assert len(client.replies) == before + 1
    assert client.replies[-1] == (50001, "豹子 100000")

    client.settle(50001, "小", (1, 2, 3))
    client.bonus = 500
    clock.advance()
    worker.tick()

    state = store.state()
    assert state["phase"] == "done"
    assert state["reason"] == "burned"
    assert state["running"] is False
    assert "等下周" in state["message"]


def test_after_claim_hit_leopard_stops(harness):
    """救济金押注中了豹子 → 立刻停，不再押、也不会重复领取。"""
    store, clock, build = harness
    client = FakeClient(500, [open_round(50001)])
    worker, _ = build(client, burn_after_claim=True)

    worker.start_flow("test")
    worker.tick()
    worker.tick()
    client.bonus = 100_500
    clock.advance(120)
    worker.tick()  # 到账 → 继续押
    worker.tick()  # 押一注

    client.settle(50001, "豹子", (6, 6, 6))
    clock.advance()
    worker.tick()

    state = store.state()
    assert state["phase"] == "done"
    assert state["reason"] == "win"
    assert state["running"] is False
    assert "救济金押注" in state["message"]
    # 只回了一次领取帖
    assert [item[0] for item in client.replies].count(49625) == 1


def test_after_claim_burn_off_ends_at_claim(harness):
    """开关关掉时维持原行为：到账即结束，不拿救济金再押。"""
    store, clock, build = harness
    client = FakeClient(500, [open_round(50001)])
    worker, _ = build(client, burn_after_claim=False)

    worker.start_flow("test")
    worker.tick()
    worker.tick()
    client.bonus = 100_500
    clock.advance(120)
    worker.tick()

    state = store.state()
    assert state["phase"] == "done"
    assert state["reason"] == "claimed"
    # 到账后没有多余的下注
    assert [item[0] for item in client.replies].count(50001) == 0


def test_after_claim_burn_requires_auto_bet(harness):
    """到账后压空开关开着，但自动下注关着 → 收尾说明清楚，不乱押。"""
    store, clock, build = harness
    client = FakeClient(500, [open_round(50001)])
    worker, _ = build(client, burn_after_claim=True, auto_bet=False)

    worker.start_flow("test")
    worker.tick()
    worker.tick()
    client.bonus = 100_500
    clock.advance(120)
    worker.tick()

    state = store.state()
    assert state["phase"] == "done"
    assert state["reason"] == "claimed"
    assert "自动下注关闭" in state["message"]
    assert [item[0] for item in client.replies].count(50001) == 0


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


# ---------------- 到点自动开跑 ----------------

def test_auto_waits_until_due_point(harness):
    """上次 12-08 10:48:24 + 7 天 = 12-15 10:48:24；没到点一次站点都不读。"""
    store, clock, build = harness
    client = FakeClient(250_000, [open_round()])
    # 到期点还差两小时：等价于「离 12-15 10:48:24 还早」
    worker, _ = build(client, auto_schedule=True,
                      last_claim_time=fmt_time(datetime.now() - timedelta(days=7) + timedelta(hours=2)))

    assert worker.maybe_auto_start() is None
    worker.tick()

    state = store.state()
    assert state["phase"] == "idle"
    assert state["running"] is False
    assert client.bonus_reads == 0
    assert store.events(10) == []


def test_auto_starts_right_after_due_point(harness):
    """过了 12-15 10:48:24 就立刻启动，并把这一窗口记成已消费。"""
    store, clock, build = harness
    client = FakeClient(250_000, [open_round()])
    worker, _ = build(client, auto_schedule=True,
                      last_claim_time=fmt_time(datetime.now() - timedelta(days=7, minutes=1)))

    started = worker.maybe_auto_start()
    assert started is not None
    state = store.state()
    assert state["phase"] == "checking"
    assert state["running"] is True
    assert state["reason"] == "定时到点"
    assert state["auto_due"] == fmt_time(datetime.now() - timedelta(days=7, minutes=1)
                                         + timedelta(days=7))
    assert any("到点检测" in row["message"] for row in store.events(5))


def test_auto_needs_baseline_time(harness):
    """没有「上次领取时间」就不猜，只提示一次，不空转。"""
    store, clock, build = harness
    client = FakeClient(250_000, [open_round()])
    worker, _ = build(client, auto_schedule=True, last_claim_time="")

    assert worker.maybe_auto_start() is None
    worker.maybe_auto_start()
    assert store.state()["phase"] == "idle"
    assert client.bonus_reads == 0
    logs = [row["message"] for row in store.events(10)]
    assert sum("无法推算下次检测点" in text for text in logs) == 1


def test_manual_stop_does_not_restart_same_window(harness):
    """手动停止后不会在同一个到期点被自动拉起来。"""
    store, clock, build = harness
    client = FakeClient(250_000, [open_round()])
    worker, _ = build(client, auto_schedule=True,
                      last_claim_time=fmt_time(datetime.now() - timedelta(days=7, minutes=1)))

    assert worker.maybe_auto_start() is not None
    worker.stop("手动停止")

    assert worker.maybe_auto_start() is None
    assert store.state()["phase"] == "done"
    assert store.state()["running"] is False


def test_failure_retries_then_hits_cap(harness):
    """失败按退避重试；重试次数用完就停，别无限重连。"""
    store, clock, build = harness
    client = FakeClient(250_000, [open_round()])
    client.error = HdskyError("模拟读取失败")
    worker, _ = build(client, auto_schedule=True, auto_retry_minutes=0, auto_retry_max=2,
                      last_claim_time=fmt_time(datetime.now() - timedelta(days=7, minutes=1)))

    assert worker.maybe_auto_start() is not None
    worker.tick()                      # checking → 读魔力失败
    assert store.state()["phase"] == "error"
    assert store.state()["auto_retries"] == 1

    assert worker.maybe_auto_start() is not None   # 0 分钟间隔 → 立刻重试
    worker.tick()
    assert store.state()["auto_retries"] == 2
    assert worker.maybe_auto_start() is None       # 已达上限
    assert store.state()["phase"] == "error"


def test_failure_waits_for_retry_backoff(harness):
    store, clock, build = harness
    client = FakeClient(250_000, [open_round()])
    client.error = HdskyError("模拟读取失败")
    worker, _ = build(client, auto_schedule=True, auto_retry_minutes=30,
                      last_claim_time=fmt_time(datetime.now() - timedelta(days=7, minutes=1)))

    worker.maybe_auto_start()
    worker.tick()
    state = store.state()
    assert state["phase"] == "error"
    assert parse_time(state["auto_retry_at"]) is not None
    assert worker.maybe_auto_start() is None
    assert worker.snapshot()["next_check_at"] == state["auto_retry_at"]


def test_next_due_moves_a_week_after_claim(harness):
    """领取成功后，下一次检测点自动顺延 7 天同一时刻。"""
    store, clock, build = harness
    client = FakeClient(500, [open_round()])
    worker, _ = build(client, auto_schedule=True,
                      last_claim_time=fmt_time(datetime.now() - timedelta(days=7, minutes=1)))

    worker.maybe_auto_start()
    worker.tick()   # checking → 魔力已低于阈值 → claiming
    worker.tick()   # claiming → verifying
    assert store.state()["phase"] == "verifying"

    client.bonus = 100_500
    clock.advance(120)
    worker.tick()
    state = store.state()
    assert state["reason"] == "claimed"

    snapshot = worker.snapshot()
    next_due = parse_time(snapshot["due_at"])
    assert next_due is not None
    assert timedelta(days=6) < next_due - datetime.now() <= timedelta(days=7, minutes=2)
    assert worker.maybe_auto_start() is None




def test_claim_success_rewrites_last_claim_time(harness):
    """规则补充：确认到账后，上次领取时间要改成当前时间，下次可领顺延 7 天。"""
    store, clock, build = harness
    client = FakeClient(500, [open_round()])
    recorded: list[str] = []
    worker, _ = build(client, on_claimed=recorded.append,
                      last_claim_time=fmt_time(datetime.now() - timedelta(days=7, minutes=1)))

    worker.start_flow("test")
    worker.tick()   # checking → claiming（魔力已低于阈值）
    worker.tick()   # claiming → verifying
    client.bonus = 100_500
    clock.advance(120)
    before = datetime.now()
    worker.tick()

    state = store.state()
    assert state["reason"] == "claimed"
    assert recorded == [state["last_claim"]]
    claimed_at = parse_time(state["last_claim"])
    assert claimed_at is not None
    assert abs((claimed_at - before).total_seconds()) < 5

    snapshot = worker.snapshot()
    assert snapshot["last_claim"] == state["last_claim"]
    next_due = parse_time(snapshot["due_at"])
    assert next_due is not None
    assert timedelta(days=6, hours=23) < next_due - claimed_at <= timedelta(days=7)
    assert worker.maybe_auto_start() is None


def test_plugin_writes_back_last_claim_time(monkeypatch, tmp_path):
    """到账后把新时间写回配置：表单、状态、下次可领三者一致。"""
    base = sys.modules["app.sdk.plugin"]._PluginBase
    monkeypatch.setattr(base, "get_data_path", lambda self: tmp_path)
    monkeypatch.setattr(skyrelief.FlowWorker, "start", lambda self: None)

    plugin = SkyRelief()
    old = fmt_time(datetime.now() - timedelta(days=7, minutes=1))
    plugin.init_plugin({
        "enabled": True, "use_site": False, "cookie": "sid=1", "auto_schedule": False,
        "live_trading": True, "auto_claim": True, "last_claim_time": old,
    })
    fake = FakeClient(500, [open_round()])
    plugin._worker._client_factory = lambda config: fake
    plugin._worker.close_client()

    plugin.api_start()
    plugin._worker.tick()   # checking → claiming
    plugin._worker.tick()   # claiming → verifying
    fake.bonus = 100_500
    plugin._worker._wait_until = 0
    plugin._worker.tick()

    stamp = plugin._store.state()["last_claim"]
    assert stamp and stamp != old
    assert plugin._config["last_claim_time"] == stamp
    assert getattr(plugin, "saved_config", {}).get("last_claim_time") == stamp

    form, model = plugin.get_form()
    assert model["last_claim_time"] == stamp

    payload = plugin.api_status()
    assert payload["data"]["last_claim"] == stamp
    plugin.stop_service()


def test_plugin_metadata_and_defaults():
    assert SkyRelief.plugin_name == "HDSky 救济金"
    assert SkyRelief.plugin_version == "1.2.0"
    assert SkyRelief.plugin_config_prefix == "skyrelief_"
    # 默认必须是模拟模式，且自动回帖关闭
    assert skyrelief.CONFIG_DEFAULTS["live_trading"] is False
    assert skyrelief.CONFIG_DEFAULTS["auto_claim"] is False
    assert skyrelief.CONFIG_DEFAULTS["claim_topic_id"] == 49625
    # 步骤 7 会拿真金白银再赌一把，默认关闭
    assert skyrelief.CONFIG_DEFAULTS["burn_after_claim"] is False
    # 默认到点自动开跑，cron 只是兜底巡检
    assert skyrelief.CONFIG_DEFAULTS["auto_schedule"] is True
    assert skyrelief.CONFIG_DEFAULTS["cron"] == "*/5 * * * *"


def test_all_api_endpoints_return_strict_envelope(monkeypatch, tmp_path):
    """详情页按钮由宿主 PageRender 调用，必须严格三段式：success / message / data。"""
    base = sys.modules["app.sdk.plugin"]._PluginBase
    monkeypatch.setattr(base, "get_data_path", lambda self: tmp_path)

    plugin = SkyRelief()
    plugin.init_plugin({"enabled": True, "use_site": False, "cookie": "sid=1", "auto_schedule": False})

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
        "enabled": True, "use_site": False, "cookie": "sid=1", "auto_schedule": False,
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
    plugin.init_plugin({"enabled": True, "use_site": False, "auto_schedule": False})

    assert plugin.get_dashboard_meta() == [{"key": "skyrelief", "name": "HDSky 救济金"}]
    dashboard = plugin.get_dashboard("skyrelief")
    assert dashboard is not None
    assert dashboard[2][0]["component"] == "VAlert"  # 没 Cookie 时给提示，不白屏

    page = plugin.get_page()
    assert isinstance(page, list) and page
    assert page[0]["component"] == "VAlert"
    plugin.stop_service()


def test_cron_is_only_a_fallback_and_waits_for_due(monkeypatch, tmp_path):
    """兜底巡检未到点也不能读站点；到点才启动，且只启动一次。"""
    base = sys.modules["app.sdk.plugin"]._PluginBase
    monkeypatch.setattr(base, "get_data_path", lambda self: tmp_path)
    # 关掉后台线程，只验证 cron 这一条路径
    monkeypatch.setattr(skyrelief.FlowWorker, "start", lambda self: None)

    plugin = SkyRelief()
    plugin.init_plugin({
        "enabled": True, "use_site": False, "cookie": "sid=1", "auto_schedule": True,
        "last_claim_time": fmt_time(datetime.now() - timedelta(days=6, hours=23)),
    })
    fake = FakeClient(250_000, [open_round()])
    plugin._worker._client_factory = lambda config: fake

    plugin._cron_run()
    assert plugin._store.state()["phase"] == "idle"
    assert fake.bonus_reads == 0

    plugin._config["last_claim_time"] = fmt_time(datetime.now() - timedelta(days=7, minutes=1))
    plugin._cron_run()
    state = plugin._store.state()
    assert state["phase"] == "checking"
    assert state["reason"] == "定时巡检"

    # 已消费该窗口，再巡检不会重复启动
    plugin._cron_run()
    assert plugin._store.state()["reason"] == "定时巡检"
    assert plugin._store.state()["phase"] == "checking"
    plugin.stop_service()
