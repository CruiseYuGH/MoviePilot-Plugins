"""蟹黄堡积分站（mr.crabpt.vip）的 API 客户端。

站点前端是 Vue SPA，接口统一挂在 `/prod-api` 下，鉴权用 `Authorization: Bearer <jwt>`，
返回固定为 `{code, msg, data}`，`code != 200` 即业务失败。

这里只做协议层：拼请求、解信封、把 401 转成 AuthError。
业务判断（今天签没签、红包还能不能拆）放在 tasks.py。
"""

from __future__ import annotations

import base64
import json
import threading
import time
from typing import Any, Optional

DEFAULT_BASE_URL = "https://mr.crabpt.vip"
API_PREFIX = "/prod-api"

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class CrabError(Exception):
    """接口调用失败。"""


class AuthError(CrabError):
    """登录态失效，需要重新登录。"""


def _http_module():
    """优先用宿主的 httpx2，取不到（或版本不兼容）时退回 httpx。"""
    try:
        import httpx2  # type: ignore

        if hasattr(httpx2, "Client"):
            return httpx2
    except ImportError:
        pass

    import httpx

    return httpx


def jwt_expires_at(token: str) -> Optional[int]:
    """从 JWT 里取 exp（秒），解不出来返回 None。"""
    parts = str(token or "").split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload + padding)
        data = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 非法 token 一律按过期处理
        return None
    exp = data.get("exp")
    try:
        return int(exp) if exp is not None else None
    except (TypeError, ValueError):
        return None


def token_alive(token: str, leeway: int = 300) -> bool:
    """token 是否仍然可用（提前 leeway 秒算过期）。"""
    if not token:
        return False
    exp = jwt_expires_at(token)
    if exp is None:
        # 解不出 exp 时不武断判死，交给请求结果决定
        return True
    return exp - leeway > int(time.time())


class CrabClient:
    """同步客户端，一个实例对应一个登录态。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 20.0,
        proxy: Optional[str] = None,
        user_agent: str = DEFAULT_UA,
    ) -> None:
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = max(5.0, float(timeout or 20))
        self.proxy = (proxy or "").strip() or None
        self.user_agent = user_agent or DEFAULT_UA
        self.token = ""
        self._lock = threading.Lock()
        self._client = None

    # ---------------- 基础 ----------------

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001 - 关不掉也不影响后续
                    pass
                self._client = None

    def _http(self):
        with self._lock:
            if self._client is None:
                module = _http_module()
                kwargs: dict[str, Any] = {
                    "timeout": self.timeout,
                    "headers": {
                        "User-Agent": self.user_agent,
                        "Accept": "application/json",
                        "Referer": f"{self.base_url}/",
                    },
                }
                if self.proxy:
                    kwargs["proxy"] = self.proxy
                self._client = module.Client(**kwargs)
            return self._client

    def _url(self, path: str) -> str:
        if path.startswith("http"):
            return path
        return f"{self.base_url}{API_PREFIX}/{path.lstrip('/')}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict] = None,
        params: Optional[dict] = None,
        auth: bool = True,
    ) -> Any:
        headers: dict[str, str] = {}
        if auth:
            if not self.token:
                raise AuthError("尚未登录")
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = self._http().request(
                method,
                self._url(path),
                json=json_body,
                params=params,
                headers=headers,
            )
        except Exception as error:  # noqa: BLE001 - 网络异常统一转成 CrabError
            raise CrabError(f"网络错误: {type(error).__name__}: {error}") from error

        status = int(getattr(response, "status_code", 0) or 0)
        text = getattr(response, "text", "") or ""
        if status == 401:
            raise AuthError("登录态已失效（HTTP 401）")
        if status >= 400:
            raise CrabError(f"接口 {path} 返回 HTTP {status}")

        try:
            payload = response.json()
        except Exception as error:  # noqa: BLE001 - 返回不是 JSON 说明被劫持或跳登录页
            raise CrabError(f"接口 {path} 返回非 JSON（可能是站点拦截）：{text[:80]}") from error

        if not isinstance(payload, dict):
            raise CrabError(f"接口 {path} 返回结构异常")
        code = payload.get("code")
        if code is None:
            return payload.get("data", payload)
        if int(code) == 401:
            raise AuthError(str(payload.get("msg") or "登录态已失效"))
        if int(code) != 200:
            raise CrabError(str(payload.get("msg") or f"接口 {path} 返回 code={code}"))
        return payload.get("data")

    # ---------------- 业务 ----------------

    def login(self, account: str, password: str) -> dict:
        """账号密码登录，成功后把 token 记在实例上。"""
        account = str(account or "").strip()
        password = str(password or "")
        if not account or not password:
            raise AuthError("账号或密码为空")
        data = self._request(
            "POST",
            "/auth/login",
            json_body={"account": account, "password": password},
            auth=False,
        )
        if not isinstance(data, dict):
            raise AuthError("登录接口返回结构异常")
        token = str(data.get("token") or "")
        if not token:
            raise AuthError("登录接口没有返回 token")
        self.token = token
        return data

    def me(self) -> dict:
        data = self._request("GET", "/auth/me")
        return data if isinstance(data, dict) else {}

    def checkin_status(self) -> dict:
        data = self._request("GET", "/checkin/status")
        return data if isinstance(data, dict) else {}

    def checkin(self, mode: str = "random") -> dict:
        body: dict[str, Any] = {"mode": mode} if mode else {}
        data = self._request("POST", "/checkin/today", json_body=body)
        return data if isinstance(data, dict) else {}

    def daily_packet(self) -> dict:
        data = self._request("GET", "/red-packets/daily")
        return data if isinstance(data, dict) else {}

    def open_daily_packet(self, day: str) -> dict:
        data = self._request(
            "POST",
            "/red-packets/daily/open",
            params={"day": str(day)},
        )
        return data if isinstance(data, dict) else {}

    def lottery_current(self) -> dict:
        data = self._request("GET", "/lottery/current")
        return data if isinstance(data, dict) else {}

    def lottery_draw(self, lottery_id: int) -> dict:
        data = self._request("POST", "/lottery/draw", json_body={"lotteryId": int(lottery_id)})
        return data if isinstance(data, dict) else {}

    def lottery_records(self, page: int = 1, page_size: int = 20) -> dict:
        data = self._request(
            "GET",
            "/lottery/my-records",
            params={"page": page, "pageSize": page_size, "sortOrder": "desc"},
        )
        return data if isinstance(data, dict) else {}
