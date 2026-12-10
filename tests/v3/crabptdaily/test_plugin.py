"""crabptdaily 单测：协议层信封、三项任务的跳过条件、401 自愈、API 响应合同。"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

import crabptdaily
from crabptdaily import client as crab_client
from crabptdaily.store import Store
from crabptdaily.tasks import DailyRunner


# ---------------- 工具 ----------------


def make_jwt(exp_offset: int = 3600) -> str:
    import time

    payload = base64.urlsafe_b64encode(
        json.dumps({"user_id": 105, "exp": int(time.time()) + exp_offset}).encode()
    ).decode().rstrip("=")
    return f"header.{payload}.signature"


def plugin_base():
    return crab_client._http_module  # 占位，避免未使用告警


def make_plugin(monkeypatch, tmp_path: Path, config: dict | None = None):
    from app.sdk.plugin import _PluginBase

    monkeypatch.setattr(_PluginBase, "get_data_path", lambda self: tmp_path, raising=False)
    plugin = crabptdaily.CrabPTDaily()
    base = dict(crabptdaily.CONFIG_DEFAULTS)
    base.update({"enabled": True, "account": "cruiseyu", "password": "secret"})
    if config:
        base.update(config)
    plugin.init_plugin(base)
    return plugin


class FakeClient:
    """替身客户端：只实现任务层用到的方法，记录调用次数。"""

    def __init__(self) -> None:
        self.token = make_jwt()
        self.calls: list[tuple[str, tuple]] = []
        self.checkin_checked = False
        self.checkin_mode_result = "random"
        self.checkin_points = 15
        self.random_enabled = True
        self.fixed_enabled = True
        self.packet = {"enabled": True, "day": "2026-12-10", "remaining": 60, "amount": 0}
        self.packet_win = 11
        self.lottery = {
            "activity": {"id": 1, "costPoints": 10, "dailyLimit": 10, "enabled": True},
            "todayRemaining": 10,
            "todayUsed": 0,
        }
        self.points = 100
        self.prizes = ["10积分", "50积分", "10积分"]
        self.draw_error: Exception | None = None

    def _log(self, name: str, *args) -> None:
        self.calls.append((name, args))

    def close(self) -> None:
        pass

    # 鉴权
    def login(self, account: str, password: str) -> dict:
        self._log("login", account, password)
        self.token = make_jwt()
        return {"token": self.token, "user": {"username": account, "points": self.points}}

    def me(self) -> dict:
        self._log("me")
        return {"points": self.points, "username": "cruiseyu"}

    # 签到
    def checkin_status(self) -> dict:
        self._log("checkin_status")
        return {
            "checked": self.checkin_checked,
            "continuousDays": 4,
            "randomEnabled": self.random_enabled,
            "fixedEnabled": self.fixed_enabled,
            "randomMinPoints": 10,
            "randomMaxPoints": 30,
        }

    def checkin(self, mode: str = "random") -> dict:
        self._log("checkin", mode)
        self.checkin_checked = True
        return {
            "mode": mode,
            "pointsEarned": self.checkin_points,
            "continuousDays": 5,
            "bonus": {"hit": False},
        }

    # 红包
    def daily_packet(self) -> dict:
        self._log("daily_packet")
        return dict(self.packet)

    def open_daily_packet(self, day: str) -> dict:
        self._log("open_daily_packet", day)
        updated = dict(self.packet)
        updated.update({"amount": self.packet_win, "remaining": int(self.packet.get("remaining") or 1) - 1})
        self.packet = updated
        return updated

    # 抽奖
    def lottery_current(self) -> dict:
        self._log("lottery_current")
        return dict(self.lottery)

    def lottery_draw(self, lottery_id: int) -> dict:
        self._log("lottery_draw", lottery_id)
        if self.draw_error is not None:
            raise self.draw_error
        name = self.prizes.pop(0) if self.prizes else "10积分"
        remaining = int(self.lottery.get("todayRemaining") or 0) - 1
        self.lottery["todayRemaining"] = remaining
        self.lottery["todayUsed"] = int(self.lottery.get("todayUsed") or 0) + 1
        return {
            "prizeName": name,
            "prizeType": "points",
            "costPoints": 10,
            "rewardPoints": 50 if name.startswith("50") else 10,
            "vipDays": 0,
            "todayRemaining": remaining,
            "afterPoints": self.points,
        }


def make_runner(tmp_path: Path, fake: FakeClient | None = None, credentials=None) -> tuple[DailyRunner, FakeClient]:
    fake = fake or FakeClient()
    store = Store(tmp_path)
    runner = DailyRunner(fake, store, credentials=credentials, sleeper=lambda _s: None)
    return runner, fake


# ---------------- 元信息 ----------------


def test_plugin_metadata_and_methods():
    plugin = crabptdaily.CrabPTDaily()
    assert plugin.plugin_version == "1.0.0"
    assert plugin.plugin_config_prefix == "crabptdaily_"
    for name in ("init_plugin", "get_state", "get_api", "get_form", "get_page", "stop_service"):
        assert hasattr(plugin, name)
    assert hasattr(plugin, "get_service")
    assert hasattr(plugin, "get_dashboard")
    assert hasattr(plugin, "get_dashboard_meta")


# ---------------- JWT ----------------


def test_jwt_expiry_parsing():
    alive = make_jwt(3600)
    expired = make_jwt(-3600)
    assert crab_client.token_alive(alive) is True
    assert crab_client.token_alive(expired) is False
    assert crab_client.token_alive("") is False
    assert crab_client.jwt_expires_at(alive) is not None
    assert crab_client.jwt_expires_at("garbage") is None
    # 解不出 exp 的 token 不武断判死
    assert crab_client.token_alive("a.b.c") is True


# ---------------- 协议层 ----------------


class FakeResponse:
    def __init__(self, payload, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else str(payload)

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeHttp:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.requests: list[dict] = []

    def request(self, method, url, json=None, params=None, headers=None):
        self.requests.append(
            {"method": method, "url": url, "json": json, "params": params, "headers": headers or {}}
        )
        return self.response

    def close(self) -> None:
        pass


def build_client(monkeypatch, response: FakeResponse) -> tuple[crab_client.CrabClient, FakeHttp]:
    client = crab_client.CrabClient(base_url="https://example.invalid")
    http = FakeHttp(response)
    monkeypatch.setattr(client, "_http", lambda: http)
    client.token = make_jwt()
    return client, http


def test_client_unwraps_envelope(monkeypatch):
    client, http = build_client(monkeypatch, FakeResponse({"code": 200, "msg": "成功", "data": {"points": 9}}))
    assert client.me()["points"] == 9
    assert http.requests[0]["url"] == "https://example.invalid/prod-api/auth/me"
    assert http.requests[0]["headers"]["Authorization"].startswith("Bearer ")


def test_client_raises_on_business_error(monkeypatch):
    client, _ = build_client(monkeypatch, FakeResponse({"code": 500, "msg": "活动已结束", "data": None}))
    with pytest.raises(crab_client.CrabError, match="活动已结束"):
        client.lottery_current()


def test_client_401_becomes_auth_error(monkeypatch):
    client, _ = build_client(monkeypatch, FakeResponse({"code": 200, "data": {}}, status_code=401))
    with pytest.raises(crab_client.AuthError):
        client.me()


def test_client_non_json_becomes_crab_error(monkeypatch):
    client, _ = build_client(monkeypatch, FakeResponse(ValueError("not json")))
    with pytest.raises(crab_client.CrabError, match="非 JSON"):
        client.me()


def test_client_login_sets_token(monkeypatch):
    response = FakeResponse({"code": 200, "data": {"token": make_jwt(), "user": {"points": 1}}})
    client, http = build_client(monkeypatch, response)
    data = client.login("cruiseyu", "secret")
    assert data["token"] == client.token
    assert http.requests[0]["json"] == {"account": "cruiseyu", "password": "secret"}


# ---------------- 签到 ----------------


def test_checkin_skips_when_already_checked(tmp_path):
    runner, fake = make_runner(tmp_path)
    fake.checkin_checked = True
    result = runner.checkin("random")
    assert result["ok"] is True and result["skipped"] is True
    assert "已签到" in result["message"]
    assert not any(call[0] == "checkin" for call in fake.calls)


def test_checkin_falls_back_to_fixed_when_random_disabled(tmp_path):
    runner, fake = make_runner(tmp_path)
    fake.random_enabled = False
    result = runner.checkin("random")
    assert result["ok"] is True
    assert result["detail"]["mode"] == "fixed"
    assert "固定签到" in result["message"]


def test_checkin_reports_points(tmp_path):
    runner, fake = make_runner(tmp_path)
    result = runner.checkin("random")
    assert result["ok"] is True
    assert "15" in result["message"]
    assert "连续 5 天" in result["message"]


# ---------------- 红包 ----------------


def test_packet_skips_when_claimed(tmp_path):
    runner, fake = make_runner(tmp_path)
    fake.packet = {"enabled": True, "day": "2026-12-10", "remaining": 40, "amount": 12}
    result = runner.packet()
    assert result["skipped"] is True
    assert not any(call[0] == "open_daily_packet" for call in fake.calls)


def test_packet_skips_when_disabled_or_empty(tmp_path):
    runner, fake = make_runner(tmp_path)
    fake.packet = {"enabled": False, "day": "2026-12-10", "remaining": 10, "amount": 0}
    assert runner.packet()["skipped"] is True

    fake.packet = {"enabled": True, "day": "2026-12-10", "remaining": 0, "amount": 0}
    result = runner.packet()
    assert result["skipped"] is True
    assert "领完" in result["message"]


def test_packet_opens_with_day(tmp_path):
    runner, fake = make_runner(tmp_path)
    result = runner.packet()
    assert result["ok"] is True
    assert "11" in result["message"]
    assert ("open_daily_packet", ("2026-12-10",)) in fake.calls


# ---------------- 抽奖 ----------------


def test_lottery_caps_by_remaining_and_points(tmp_path):
    runner, fake = make_runner(tmp_path)
    fake.lottery["todayRemaining"] = 3
    fake.points = 1000
    result = runner.lottery(10, 0)
    assert result["detail"]["draws"] == 3
    assert result["detail"]["tally"] == {"10积分": 2, "50积分": 1}
    assert result["detail"]["spent"] == 30


def test_lottery_respects_keep_points(tmp_path):
    runner, fake = make_runner(tmp_path)
    fake.points = 35  # 35 - 20(保留) = 15 → 只够抽 1 次
    result = runner.lottery(10, 20)
    assert result["detail"]["draws"] == 1


def test_lottery_skips_when_no_remaining(tmp_path):
    runner, fake = make_runner(tmp_path)
    fake.lottery["todayRemaining"] = 0
    result = runner.lottery(10, 0)
    assert result["skipped"] is True
    assert "次数已用完" in result["message"]


def test_lottery_records_to_store(tmp_path):
    runner, fake = make_runner(tmp_path)
    runner.lottery(2, 0)
    draws = Store(tmp_path).draws(10)
    assert len(draws) == 2
    assert {row["prize"] for row in draws} == {"10积分", "50积分"}


def test_lottery_partial_failure_keeps_earlier_draws(tmp_path):
    runner, fake = make_runner(tmp_path)
    fake.prizes = ["10积分"]
    calls = {"n": 0}

    def flaky(lottery_id):
        calls["n"] += 1
        if calls["n"] == 2:
            raise crab_client.CrabError("站点限流")
        return {
            "prizeName": "10积分",
            "prizeType": "points",
            "costPoints": 10,
            "rewardPoints": 10,
            "todayRemaining": 8,
        }

    fake.lottery_draw = flaky
    result = runner.lottery(5, 0)
    assert result["ok"] is True
    assert result["detail"]["draws"] == 1
    assert "第 2 次失败" in result["message"]


# ---------------- 401 自愈 ----------------


def test_token_expired_triggers_relogin(tmp_path):
    runner, fake = make_runner(tmp_path, credentials=lambda: ("cruiseyu", "secret"))
    fake.token = make_jwt(-10000)  # 已过期
    result = runner.checkin("random")
    assert result["ok"] is True
    assert ("login", ("cruiseyu", "secret")) in fake.calls
    assert Store(tmp_path).load_token()["token"] == fake.token


def test_missing_credentials_raises(tmp_path):
    runner, fake = make_runner(tmp_path, credentials=lambda: ("", ""))
    fake.token = ""
    with pytest.raises(crab_client.AuthError):
        runner.checkin("random")


# ---------------- 编排 ----------------


def test_run_continues_when_one_step_fails(tmp_path):
    runner, fake = make_runner(tmp_path, credentials=lambda: ("cruiseyu", "secret"))
    fake.draw_error = crab_client.CrabError("活动已结束")
    result = runner.run({"checkin_mode": "random", "draw_times": 3, "keep_points": 0})
    assert result["actions"]["checkin"]["ok"] is True
    assert result["actions"]["packet"]["ok"] is True
    assert result["actions"]["lottery"]["ok"] is False
    assert result["ok"] is False
    assert result["points"] == 100


# ---------------- store ----------------


def test_store_resets_state_across_days(tmp_path):
    store = Store(tmp_path)
    store._write_json("state.json", {"date": "2000-01-01", "points": 88, "checkin": {"x": 1}})
    state = store.state()
    assert state["points"] == 88
    assert state["checkin"] == {}


def test_store_logs_and_reads_runs(tmp_path):
    store = Store(tmp_path)
    store.log("checkin", True, "签到 +15")
    store.log("lottery", False, "失败")
    runs = store.runs(5)
    assert runs[0]["action"] == "lottery"
    assert runs[1]["ok"] is True


# ---------------- 插件层：API 与页面 ----------------


def test_api_endpoints_return_strict_envelope(monkeypatch, tmp_path):
    plugin = make_plugin(monkeypatch, tmp_path, {"draw_times": 1})
    fake = FakeClient()
    plugin._client = fake
    plugin._runner = DailyRunner(fake, plugin._store, credentials=plugin._credentials, sleeper=lambda _s: None)
    try:
        calls = {
            "/state": plugin.api_state,
            "/refresh": plugin.api_refresh,
            "/run": plugin.api_run,
            "/checkin": plugin.api_checkin,
            "/packet": plugin.api_packet,
            "/lottery": plugin.api_lottery,
            "/login": plugin.api_login,
        }
        for path, call in calls.items():
            payload = call()
            assert set(payload) == {"success", "message", "data"}, path
            assert isinstance(payload["success"], bool)
            assert isinstance(payload["message"], str)
            assert isinstance(payload["data"], dict)

        registered = {route["path"]: route for route in plugin.get_api()}
        assert set(registered) == set(calls)
        for path, route in registered.items():
            assert route.get("response_model") is not None, path
    finally:
        plugin.stop_service()


def test_api_run_executes_all_three(monkeypatch, tmp_path):
    plugin = make_plugin(monkeypatch, tmp_path, {"draw_times": 2})
    fake = FakeClient()
    plugin._client = fake
    plugin._runner = DailyRunner(fake, plugin._store, credentials=plugin._credentials, sleeper=lambda _s: None)
    try:
        payload = plugin.api_run()
        assert payload["success"] is True
        assert "签到" in payload["message"] and "红包" in payload["message"] and "抽奖" in payload["message"]
        state = payload["data"]["state"]
        assert state["checkin"]["checked"] is True
        assert state["packet"]["amount"] == 11
        assert state["lottery"]["draws"] == 2
    finally:
        plugin.stop_service()


def test_page_and_dashboard_serializable(monkeypatch, tmp_path):
    plugin = make_plugin(monkeypatch, tmp_path)
    fake = FakeClient()
    plugin._client = fake
    plugin._runner = DailyRunner(fake, plugin._store, credentials=plugin._credentials, sleeper=lambda _s: None)
    try:
        plugin.api_run()
        page = plugin.get_page()
        dash = plugin.get_dashboard("crabptdaily")
        form, defaults = plugin.get_form()
        for name, obj in (("page", page), ("dashboard", dash[2]), ("form", form), ("defaults", defaults)):
            assert json.dumps(obj, ensure_ascii=False)
        assert plugin.get_dashboard_meta()[0]["key"] == "crabptdaily"
        assert any(block.get("component") == "VAlert" for block in page) is False
    finally:
        plugin.stop_service()


def test_page_warns_without_credentials(monkeypatch, tmp_path):
    plugin = make_plugin(monkeypatch, tmp_path, {"account": "", "password": ""})
    try:
        page = plugin.get_page()
        assert page[0]["component"] == "VAlert"
        assert "账号" in page[0]["props"]["text"]
    finally:
        plugin.stop_service()


def test_service_registered_only_when_ready(monkeypatch, tmp_path):
    ready = make_plugin(monkeypatch, tmp_path)
    try:
        services = ready.get_service()
        assert services and services[0]["id"] == "CrabPTDaily"
    finally:
        ready.stop_service()

    plain = make_plugin(monkeypatch, tmp_path, {"account": ""})
    try:
        assert plain.get_service() == []
    finally:
        plain.stop_service()


def test_service_skips_bad_cron(monkeypatch, tmp_path):
    plugin = make_plugin(monkeypatch, tmp_path, {"run_cron": "每天一次"})
    try:
        assert plugin.get_service() == []
    finally:
        plugin.stop_service()


def test_plugin_disabled_page_prompt(monkeypatch, tmp_path):
    plugin = make_plugin(monkeypatch, tmp_path, {"enabled": False})
    try:
        page = plugin.get_page()
        assert page[0]["component"] == "VAlert"
        assert plugin.get_state() is False
        assert plugin.get_service() == []
    finally:
        plugin.stop_service()
