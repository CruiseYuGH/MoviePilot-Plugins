"""每日任务编排：签到、每日拼手气红包、积分抽奖。

三步都有跳过条件，跑之前先查状态，避免重复领取或把积分抽干：

1. 签到：`/checkin/status` 说今天签过了就不签
2. 红包：`/red-packets/daily` 说已领过、未开启、或今天发完了就跳过
3. 抽奖：按今日剩余次数、单次消耗、以及「保留积分」算实际能抽几次

token 过期时通过 credentials 回调节器重新登录，业务层不用关心鉴权。
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

from .client import AuthError, CrabClient, CrabError, token_alive

# 两次抽奖之间的间隔，太快容易被判定异常
DRAW_INTERVAL = 0.8


class DailyRunner:
    """把三个每日动作串起来，供定时服务和页面按钮共用。"""

    def __init__(
        self,
        client: CrabClient,
        store: Any,
        credentials: Optional[Callable[[], tuple[str, str]]] = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.client = client
        self.store = store
        self._credentials = credentials
        self._sleep = sleeper

    # ---------------- 鉴权 ----------------

    def relogin(self) -> bool:
        """用配置里的账号密码重新登录并落盘 token。"""
        if self._credentials is None:
            return False
        account, password = self._credentials()
        if not account or not password:
            return False
        data = self.client.login(account, password)
        from .client import jwt_expires_at

        self.store.save_token(self.client.token, account, jwt_expires_at(self.client.token))
        return True

    def ensure_token(self) -> None:
        """没有可用 token 时先登录一次。"""
        if token_alive(self.client.token):
            return
        if not self.relogin():
            raise AuthError("登录态不可用，请先在插件配置里填写账号密码")

    def _call(self, func: Callable[..., Any], *args: Any) -> Any:
        """调用接口；遇到 401 自动重登并重试一次。"""
        self.ensure_token()
        try:
            return func(*args)
        except AuthError:
            if not self.relogin():
                raise
            return func(*args)

    # ---------------- 三个动作 ----------------

    def checkin(self, mode: str = "random") -> dict:
        status = self._call(self.client.checkin_status)
        if status.get("checked"):
            return {
                "ok": True,
                "skipped": True,
                "message": f"今日已签到（连续 {status.get('continuousDays', 0)} 天）",
                "detail": status,
            }

        mode = "fixed" if str(mode) == "fixed" else "random"
        # 站点关掉某一种模式时退回另一种
        if mode == "random" and not status.get("randomEnabled", True):
            mode = "fixed"
        if mode == "fixed" and not status.get("fixedEnabled", True):
            mode = "random"

        data = self._call(self.client.checkin, mode)
        earned = int(data.get("pointsEarned") or 0)
        bonus = data.get("bonus") or {}
        parts = [f"{'随机' if data.get('mode') == 'random' else '固定'}签到 +{earned} 积分"]
        if bonus.get("hit"):
            parts.append(f"连续奖励 +{int(bonus.get('bonusPoints') or 0)}")
        parts.append(f"连续 {data.get('continuousDays', 0)} 天")
        return {"ok": True, "skipped": False, "message": "，".join(parts), "detail": data}

    def packet(self) -> dict:
        data = self._call(self.client.daily_packet)
        if not data.get("enabled"):
            return {"ok": True, "skipped": True, "message": "站点今天没开拼手气红包", "detail": data}
        if int(data.get("amount") or 0) > 0:
            return {
                "ok": True,
                "skipped": True,
                "message": f"今日红包已领过（+{data.get('amount')} 积分）",
                "detail": data,
            }
        if int(data.get("remaining") or 0) <= 0:
            return {"ok": True, "skipped": True, "message": "今日红包已被领完", "detail": data}

        day = str(data.get("day") or "")
        result = self._call(self.client.open_daily_packet, day)
        amount = int(result.get("amount") or 0)
        return {
            "ok": amount > 0,
            "skipped": False,
            "message": f"拆开红包 +{amount} 积分（今日剩余 {result.get('remaining', 0)} 份）"
            if amount
            else "红包没拆出金额，稍后可再看",
            "detail": result,
        }

    def lottery(self, times: int = 10, keep_points: int = 0) -> dict:
        current = self._call(self.client.lottery_current)
        activity = current.get("activity") or {}
        if not activity or not activity.get("enabled"):
            return {"ok": True, "skipped": True, "message": "站点当前没有进行中的抽奖活动", "detail": current}

        lottery_id = int(activity.get("id") or 0)
        cost = int(activity.get("costPoints") or 0)
        remaining = int(current.get("todayRemaining") or 0)
        if remaining <= 0:
            return {"ok": True, "skipped": True, "message": "今日抽奖次数已用完", "detail": current}

        points = 0
        try:
            points = int(self._call(self.client.me).get("points") or 0)
        except CrabError:
            # 查不到积分时不做上限推算，只按次数和剩余积分约束
            points = 0

        plan = max(0, min(int(times), remaining))
        if cost > 0 and points > 0:
            affordable = max(0, (points - max(0, int(keep_points))) // cost)
            plan = min(plan, affordable)
        if plan <= 0:
            return {
                "ok": True,
                "skipped": True,
                "message": f"积分不足，保留 {keep_points} 积分后不够抽一次（当前 {points}）",
                "detail": current,
            }

        tally: dict[str, int] = {}
        reward = 0
        vip_days = 0
        invite = 0
        spent = 0
        draws = 0
        after_points = 0
        for index in range(plan):
            try:
                result = self._call(self.client.lottery_draw, lottery_id)
            except CrabError as error:
                return {
                    "ok": draws > 0,
                    "skipped": False,
                    "message": f"抽到第 {index + 1} 次失败：{error}",
                    "detail": {"draws": draws, "tally": tally, "reward": reward, "spent": spent},
                }

            draws += 1
            spent += int(result.get("costPoints") or cost or 0)
            reward += int(result.get("rewardPoints") or 0)
            vip_days += int(result.get("vipDays") or 0)
            invite += len(result.get("inviteCodes") or [])
            after_points = int(result.get("afterPoints") or 0) or after_points
            name = str(result.get("prizeName") or "未中奖")
            tally[name] = tally.get(name, 0) + 1
            self.store.add_draw(
                {
                    "prize": name,
                    "type": result.get("prizeType"),
                    "cost": int(result.get("costPoints") or cost or 0),
                    "reward": int(result.get("rewardPoints") or 0),
                    "vipDays": int(result.get("vipDays") or 0),
                    "remaining": result.get("todayRemaining"),
                }
            )
            if index + 1 < plan:
                self._sleep(DRAW_INTERVAL)

        summary = "、".join(f"{name}×{count}" for name, count in sorted(tally.items(), key=lambda kv: -kv[1]))
        parts = [f"抽 {draws} 次花 {spent} 积分"]
        parts.append(f"回 {reward} 积分" if reward else "没回积分")
        if vip_days:
            parts.append(f"VIP {vip_days} 天")
        if invite:
            parts.append(f"邀请码 {invite} 个")
        if summary:
            parts.append(summary)
        return {
            "ok": True,
            "skipped": False,
            "message": "，".join(parts),
            "detail": {
                "draws": draws,
                "tally": tally,
                "spent": spent,
                "reward": reward,
                "vip_days": vip_days,
                "invite": invite,
                "after_points": after_points,
            },
        }

    # ---------------- 编排 ----------------

    def run(self, cfg: dict) -> dict:
        """依次跑三项，单步失败不影响后面的步骤。"""
        actions: dict[str, dict] = {}
        messages: list[str] = []

        steps = (
            ("checkin", lambda: self.checkin(str(cfg.get("checkin_mode") or "random"))),
            ("packet", self.packet),
            (
                "lottery",
                lambda: self.lottery(
                    int(cfg.get("draw_times") or 0),
                    int(cfg.get("keep_points") or 0),
                ),
            ),
        )

        ok = True
        for name, func in steps:
            try:
                result = func()
            except AuthError as error:
                result = {"ok": False, "skipped": False, "message": f"登录失效：{error}", "detail": {}}
            except CrabError as error:
                result = {"ok": False, "skipped": False, "message": str(error), "detail": {}}
            except Exception as error:  # noqa: BLE001 - 单个动作崩溃不影响其余
                result = {
                    "ok": False,
                    "skipped": False,
                    "message": f"{type(error).__name__}: {error}",
                    "detail": {},
                }
            actions[name] = result
            ok = ok and bool(result.get("ok"))
            messages.append(f"{LABELS[name]}：{result.get('message')}")
            self.store.log(name, bool(result.get("ok")), str(result.get("message") or ""))

        points = 0
        try:
            points = int(self._call(self.client.me).get("points") or 0)
        except Exception:  # noqa: BLE001 - 查积分失败不影响结果汇总
            points = 0
        if points:
            self.store.update_state(points=points, **{k: v.get("detail") or {} for k, v in actions.items()})

        return {
            "ok": ok,
            "actions": actions,
            "points": points,
            "message": "｜".join(messages),
        }


LABELS = {"checkin": "签到", "packet": "红包", "lottery": "抽奖"}
