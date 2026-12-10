"""救济金流程状态机。

一条完整流程（都在后台线程里跑，状态写在 store）：

    checking   读魔力 + 判断是否满间隔
    betting    在未开奖的轮次里下 `豹子 10w`（余额不足一注时按余额下）
    waiting_result  等这一轮开奖：中豹子就停，没中就继续下一轮
    claiming   魔力压到阈值以下后，回帖领救济金
    verifying  等 60 秒读 index.php，确认到账（增量 ≥ 10w）
    done / unverified / error

流程不依赖宿主调度精度，线程自己的节奏由 `poll_seconds` / `verify_delay` 控制，
cron 只负责「什么时候把流程拉起来」。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from .client import TIME_FMT, HdskyClient, build_body
from .store import Store, now_text

PHASE_TEXT = {
    "idle": "空闲",
    "checking": "检查资格",
    "betting": "准备下注",
    "waiting_result": "等待开奖",
    "await_bet": "等待手动下注",
    "await_confirm": "等待确认领取",
    "claiming": "提交领取",
    "verifying": "核对发放",
    "done": "已完成",
    "unverified": "未确认发放",
    "error": "出错",
}

# 开奖时间过了这么久还没结果，就在日志里提醒一次
RESULT_GRACE_SECONDS = 180


def fmt_time(value: datetime) -> str:
    """datetime → `2026-12-08 10:48:24`，状态里所有时间都用这个格式。"""
    return value.strftime(TIME_FMT)


def parse_time(value: Any) -> Optional[datetime]:
    """接受 `2026-12-08 10:48:24`，也接受前面带「上次申请时间」这类标签的整段文本。"""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in (TIME_FMT, "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    # 从整段文本里抠出第一个日期时间
    import re

    match = re.search(r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)", text)
    if not match:
        return None
    return parse_time(match.group(1))


class FlowWorker(threading.Thread):
    """一个线程跑完整流程，每次 tick 只走一步。"""

    def __init__(
        self,
        store: Store,
        config_provider: Callable[[], dict[str, Any]],
        notifier: Optional[Callable[[str, str], None]] = None,
        client_factory: Optional[Callable[[dict[str, Any]], HdskyClient]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(name="SkyReliefFlow", daemon=True)
        self._store = store
        self._config_provider = config_provider
        self._notify = notifier or (lambda title, text: None)
        self._client_factory = client_factory or (
            lambda config: HdskyClient(
                cookie=str(config.get("cookie") or ""),
                proxy=str(config.get("proxy") or ""),
                ua=str(config.get("ua") or ""),
                base_url=str(config.get("base_url") or ""),
            )
        )
        self._clock = clock
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._wait_until = 0.0
        self._client: Optional[HdskyClient] = None
        self._client_key: Optional[tuple] = None
        self._waiting_logged = ""

    # ---------------- 线程循环 ----------------

    def run(self) -> None:  # pragma: no cover - 线程入口
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as error:  # noqa: BLE001 - 任何异常都转成流程失败
                self._fail(f"{type(error).__name__}: {error}")
            self._stop_event.wait(2.0)

    def stop_worker(self) -> None:
        self._stop_event.set()
        self.close_client()

    def tick(self) -> None:
        state = self._store.state()
        if not state.get("running"):
            return
        now = self._clock()
        if now < self._wait_until:
            return

        phase = state.get("phase")
        if phase == "checking":
            self._step_check(state)
        elif phase == "betting":
            self._step_bet(state)
        elif phase == "waiting_result":
            self._step_wait(state)
        elif phase == "claiming":
            self._step_claim(state)
        elif phase == "verifying":
            self._step_verify(state)
        # await_bet / await_confirm 等人工，done / error 已经结束

    # ---------------- 对外操作 ----------------

    def start_flow(self, reason: str = "手动") -> dict[str, Any]:
        with self._lock:
            state = self._store.reset_state(running=True, phase="checking", message="开始检查资格")
            state = self._store.update_state(reason=reason, error="")
            self._wait_until = 0.0
            self._waiting_logged = ""
        self._store.log("info", f"[{reason}] 流程启动")
        return state

    def stop(self, reason: str = "手动停止") -> dict[str, Any]:
        with self._lock:
            state = self._store.update_state(running=False, phase="done", message=reason,
                                             finished_at=now_text())
            self._wait_until = 0.0
        self._store.log("warning", f"流程停止：{reason}")
        self.close_client()
        return state

    def confirm_claim(self) -> dict[str, Any]:
        """「等待确认领取」时，人工点一下就把领取这一步放行。"""
        state = self._store.state()
        if state.get("phase") != "await_confirm":
            return state
        self._store.log("info", "已人工确认领取")
        self._wait_until = 0.0
        return self._store.update_state(phase="claiming", running=True, message="准备回帖领取")

    def confirm_bet(self) -> dict[str, Any]:
        """「等待手动下注」时，人工点一下继续自动烧魔力。"""
        state = self._store.state()
        if state.get("phase") != "await_bet":
            return state
        self._store.log("info", "已人工确认继续下注")
        self._wait_until = 0.0
        return self._store.update_state(phase="betting", running=True, message="准备下注")

    def snapshot(self) -> dict[str, Any]:
        state = self._store.state()
        config = self._config()
        last_claim = self._effective_last_claim(config, state)
        due_at = self._due_at(last_claim, config)
        timeout_at = self._verify_next_at(state)
        return {
            **state,
            "phase_text": PHASE_TEXT.get(str(state.get("phase") or "idle"), "空闲"),
            "last_claim": last_claim.strftime(TIME_FMT) if last_claim else "",
            "due_at": due_at.strftime(TIME_FMT) if due_at else "",
            "due_passed": bool(due_at and datetime.now() >= due_at),
            "verify_at": timeout_at or "",
            "threshold": int(config.get("broke_threshold") or 1000),
            "bet_amount": int(config.get("bet_amount") or 100000),
            "auto_bet": bool(config.get("auto_bet")),
            "auto_claim": bool(config.get("auto_claim")),
            "live": bool(config.get("live_trading")),
        }

    def close_client(self) -> None:
        client, self._client = self._client, None
        self._client_key = None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响流程
                pass

    # ---------------- 步骤 ----------------

    def _step_check(self, state: dict[str, Any]) -> None:
        config = self._config()
        client = self.client_for(config)
        bonus = client.fetch_bonus()

        last_claim = self._effective_last_claim(config, state)
        due_at = self._due_at(last_claim, config)
        self._store.update_state(
            bonus=bonus,
            bonus_at=now_text(),
            last_claim=last_claim.strftime(TIME_FMT) if last_claim else "",
            due_at=due_at.strftime(TIME_FMT) if due_at else "",
        )
        self._store.log(
            "info",
            f"当前魔力 {int(bonus):,}，上次领取 {last_claim.strftime(TIME_FMT) if last_claim else '未记录'}，"
            f"下次可领 {due_at.strftime(TIME_FMT) if due_at else '现在'}",
        )

        if due_at is not None and datetime.now() < due_at:
            self._finish("done", "not_due", f"距上次领取不足 {config.get('claim_interval_days')} 天，"
                                            f"下次可领 {due_at.strftime(TIME_FMT)}", notify=False)
            return

        threshold = int(config.get("broke_threshold") or 0)
        if bonus <= threshold:
            self._enter_claim(state, bonus, "魔力已低于阈值，直接领取")
            return

        if not bool(config.get("auto_bet")):
            self._store.update_state(
                phase="await_bet", running=True,
                message=f"魔力 {int(bonus):,}，需要下注把它压到 {threshold} 以下",
            )
            self._notify("救济金 · 等待下注",
                         f"当前魔力 {int(bonus):,}，已满领取间隔。\n"
                         f"自动下注开关未打开，请在插件详情页确认后再下注。")
            return

        self._store.update_state(phase="betting", running=True,
                                 message=f"魔力 {int(bonus):,}，开始压豹子")

    def _step_bet(self, state: dict[str, Any]) -> None:
        config = self._config()
        client = self.client_for(config)
        bonus = client.fetch_bonus()
        self._store.update_state(bonus=bonus, bonus_at=now_text())

        threshold = int(config.get("broke_threshold") or 0)
        if bonus <= threshold:
            self._enter_claim(state, bonus, "魔力已低于阈值，不押了")
            return

        round_ = client.fetch_open_round()
        if round_ is None:
            if self._waiting_logged != "no_round":
                self._store.log("info", "还没有可下注的轮次，等下一轮开出来")
                self._waiting_logged = "no_round"
            self._wait_until = self._clock() + max(10, int(config.get("poll_seconds") or 30))
            return
        self._waiting_logged = ""

        # 本轮已经下过（比如插件重载后重跑），别重复押
        current = state.get("bet") or {}
        if int(current.get("topicid") or 0) == round_.topicid:
            self._store.update_state(phase="waiting_result", running=True,
                                     message=f"#{round_.topicid} 本轮已下注，等待开奖")
            self._wait_until = self._clock() + max(10, int(config.get("poll_seconds") or 30))
            return

        amount = int(min(int(config.get("bet_amount") or 100000), int(bonus)))
        body = build_body("豹子", amount)
        live = bool(config.get("live_trading"))

        if live:
            result = client.reply(round_.topicid, body)
        else:
            result = {"ok": True, "message": "模拟模式未提交", "status": "dry_run"}

        self._store.add_bet({
            "topicid": round_.topicid,
            "option": "豹子",
            "amount": amount,
            "body": body,
            "mode": "live" if live else "dry_run",
            "ok": bool(result.get("ok")),
            "message": str(result.get("message") or "")[:300],
            "draw_time": round_.draw_time_text or "",
        })

        if not result.get("ok"):
            self._fail(f"下注失败：{result.get('message')}（本轮 #{round_.topicid}）")
            return

        self._store.update_state(
            phase="waiting_result",
            running=True,
            bet={"topicid": round_.topicid, "amount": amount, "option": "豹子",
                 "body": body, "at": now_text(), "mode": "live" if live else "dry_run"},
            rounds=int(state.get("rounds") or 0) + 1,
            message=f"已下 {body}（#{round_.topicid}），等待开奖",
        )
        self._store.log("info", f"下注 {body} #{round_.topicid} → {result.get('message')}", round_.topicid)
        self._wait_until = self._clock() + max(10, int(config.get("poll_seconds") or 30))

    def _step_wait(self, state: dict[str, Any]) -> None:
        config = self._config()
        client = self.client_for(config)
        bet = state.get("bet") or {}
        topicid = int(bet.get("topicid") or 0)
        if not topicid:
            self._fail("状态里没有当前下注的轮次，无法等待开奖")
            return

        round_ = client.fetch_round(topicid)
        if not round_.has_result:
            if round_.draw_time and self._clock() > round_.draw_time.timestamp() + RESULT_GRACE_SECONDS:
                if self._waiting_logged != f"late-{topicid}":
                    self._store.log("warning", f"#{topicid} 过了开奖时间仍未出结果，继续等", topicid)
                    self._waiting_logged = f"late-{topicid}"
            # 半小时还没结果基本是页面结构变了或轮次被删，别无限等
            if round_.draw_time and self._clock() > round_.draw_time.timestamp() + 1800:
                self._fail(f"#{topicid} 开奖结果超过 30 分钟仍未出现，先停下来人工看一眼")
                return
            self._wait_until = self._clock() + max(10, int(config.get("poll_seconds") or 30))
            return

        self._waiting_logged = ""
        if round_.kind == "豹子":
            self._finish(
                "done", "win",
                f"#{topicid} 开豹子，命中并停止下注（第 {int(state.get('rounds') or 0)} 轮）",
                notify=True,
            )
            return

        bonus = client.fetch_bonus()
        threshold = int(config.get("broke_threshold") or 0)
        self._store.update_state(bonus=bonus, bonus_at=now_text())
        self._store.log(
            "info",
            f"#{topicid} 开 {round_.kind}，没中；当前魔力 {int(bonus):,}",
            topicid,
        )

        if bonus <= threshold:
            self._enter_claim(state, bonus, "魔力已压到阈值以下，准备领取")
            return

        if int(state.get("rounds") or 0) >= int(config.get("max_rounds") or 20):
            self._finish("done", "max_rounds",
                         f"已下注 {state.get('rounds')} 轮仍未压空，按上限停止（魔力 {int(bonus):,}）",
                         notify=True)
            return

        if not bool(config.get("auto_bet")):
            self._store.update_state(phase="await_bet", running=True,
                                     message=f"魔力仍有 {int(bonus):,}，等待手动确认继续")
            self._notify("救济金 · 等待继续下注",
                         f"本轮没中，魔力仍有 {int(bonus):,}。自动下注开关已关，请手动确认。")
            return

        self._store.update_state(phase="betting", running=True, message="继续压豹子")
        self._wait_until = 0.0

    def _step_claim(self, state: dict[str, Any]) -> None:
        config = self._config()
        client = self.client_for(config)
        topicid = int(config.get("claim_topic_id") or 0)
        body = str(config.get("claim_body") or "").strip()
        if not topicid or not body:
            self._fail("领取主题或回帖内容没配置")
            return

        if not bool(config.get("live_trading")):
            self._store.log("info", f"[模拟] 本应在 #{topicid} 回帖：{body}")
            self._finish("done", "dry_run", "模拟完成：未回帖领取（打开实盘后才会真的回帖）", notify=False)
            return

        bonus = client.fetch_bonus()
        result = client.reply(topicid, body)
        if not result.get("ok"):
            self._fail(f"回帖领取失败：{result.get('message')}（主题 #{topicid}）")
            return

        self._store.update_state(
            phase="verifying",
            running=True,
            claim_at=now_text(),
            claim_topic=str(topicid),
            verify={"base": bonus, "checks": 0, "gained": 0,
                    "next_at": fmt_time(datetime.now() + timedelta(
                        seconds=max(10, int(config.get("verify_delay") or 60))))},
            message=f"已回帖领取（#{topicid}），等待发放",
        )
        self._store.log("info", f"领取回帖成功 #{topicid}，基线魔力 {int(bonus):,}", topicid)
        self._wait_until = self._clock() + max(10, int(config.get("verify_delay") or 60))

    def _step_verify(self, state: dict[str, Any]) -> None:
        config = self._config()
        client = self.client_for(config)
        verify = state.get("verify") or {}
        base = float(verify.get("base") or 0)
        bonus = client.fetch_bonus()
        gained = bonus - base
        checks = int(verify.get("checks") or 0) + 1
        need = float(config.get("verify_gain") or 100000)

        self._store.update_state(bonus=bonus, bonus_at=now_text())
        if gained >= need:
            stamp = now_text()
            self._store.update_state(
                phase="done", running=False, finished_at=stamp,
                last_claim=stamp,
                verify={**verify, "checks": checks, "gained": gained, "result": "granted"},
                message=f"救济金已到账：魔力 +{int(gained):,}",
            )
            self._store.log("info", f"核对发放：魔力 {int(base):,} → {int(bonus):,}（+{int(gained):,}）")
            self._finish("done", "claimed",
                         f"救济金已到账，魔力 +{int(gained):,}，下次可领 "
                         f"{(datetime.now() + timedelta(days=int(config.get('claim_interval_days') or 7))).strftime(TIME_FMT)}",
                         notify=True)
            return

        retries = max(1, int(config.get("verify_retries") or 3))
        if checks >= retries:
            self._store.update_state(
                phase="unverified", running=False, finished_at=now_text(),
                verify={**verify, "checks": checks, "gained": gained, "result": "not_seen"},
                message=f"回帖后没看到魔力增加（基线 {int(base):,}，当前 {int(bonus):,}）",
            )
            self._store.log("warning", f"核对发放失败：{checks} 次都没看到 ≥{int(need):,} 的增量，"
                                       f"当前 {int(bonus):,}")
            self._finish("unverified", "not_granted",
                         f"已回帖但未检测到发放（{checks} 次核对）。当前魔力 {int(bonus):,}，请到站点确认是否已受理。",
                         notify=True)
            return

        delay = max(10, int(config.get("verify_delay") or 60))
        self._store.update_state(
            verify={**verify, "checks": checks, "gained": gained,
                    "next_at": fmt_time(datetime.now() + timedelta(seconds=delay))},
            message=f"第 {checks}/{retries} 次核对：魔力 {int(bonus):,}（+{int(gained):,}），{delay}s 后再查",
        )
        self._store.log("info", f"第 {checks}/{retries} 次核对：+{int(gained):,}，未到 {int(need):,}")
        self._wait_until = self._clock() + delay

    # ---------------- 内部工具 ----------------

    def _enter_claim(self, state: dict[str, Any], bonus: float, message: str) -> None:
        config = self._config()
        if bool(config.get("auto_claim")):
            self._store.update_state(phase="claiming", running=True, message=message)
            self._wait_until = 0.0
            return
        self._store.update_state(
            phase="await_confirm", running=True,
            message=f"{message}（魔力 {int(bonus):,}），自动领取未打开，等待确认",
        )
        self._store.log("warning", "魔力已空，自动领取开关关闭，等待人工确认")
        self._notify("救济金 · 等待确认领取",
                     f"魔力已压到 {int(bonus):,}，满足领取条件。\n"
                     f"自动领取开关未打开，请到插件详情页点「确认领取」。")

    def _finish(self, phase: str, reason: str, message: str, notify: bool = True) -> None:
        self._store.update_state(
            phase=phase, running=False, finished_at=now_text(), reason=reason, message=message
        )
        self._store.log("info" if phase == "done" else "warning", message)
        self.close_client()
        if notify:
            self._notify(f"救济金 · {PHASE_TEXT.get(phase, phase)}", message)

    def _fail(self, message: str) -> None:
        # 用户已经手动停止/流程已结束时，别再拿异常把状态改回 error
        if not self._store.state().get("running"):
            self._store.log("warning", f"流程已结束，忽略异常：{message}")
            self.close_client()
            return
        self._store.update_state(
            phase="error", running=False, finished_at=now_text(), error=str(message)[:400],
            message=str(message)[:400],
        )
        self._store.log("error", f"流程失败：{message}")
        self.close_client()
        self._notify("救济金 · 流程失败", str(message))

    def _config(self) -> dict[str, Any]:
        try:
            return dict(self._config_provider() or {})
        except Exception:  # noqa: BLE001 - 配置拿不到时按默认值走，避免线程直接崩
            return {}

    def _effective_last_claim(self, config: dict[str, Any], state: dict[str, Any]) -> Optional[datetime]:
        """表单里填的和流程里记的，取更晚的那个。"""
        candidates = [parse_time(config.get("last_claim_time")), parse_time(state.get("last_claim"))]
        stamps = [item for item in candidates if item is not None]
        return max(stamps) if stamps else None

    @staticmethod
    def _due_at(last_claim: Optional[datetime], config: dict[str, Any]) -> Optional[datetime]:
        if last_claim is None:
            return None
        days = max(1, int(config.get("claim_interval_days") or 7))
        return last_claim + timedelta(days=days)

    @staticmethod
    def _verify_next_at(state: dict[str, Any]) -> str:
        verify = state.get("verify") or {}
        return str(verify.get("next_at") or "")

    def client_for(self, config: Optional[dict[str, Any]] = None) -> HdskyClient:
        config = config or self._config()
        key = (
            str(config.get("cookie") or ""),
            str(config.get("proxy") or ""),
            str(config.get("ua") or ""),
            str(config.get("base_url") or ""),
        )
        with self._lock:
            if self._client is not None and self._client_key == key:
                return self._client
            self.close_client()
            self._client = self._client_factory(config)
            self._client_key = key
            return self._client
