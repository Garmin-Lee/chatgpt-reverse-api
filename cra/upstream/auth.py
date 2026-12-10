"""令牌续期和 OAuth 登录。

access token 一般十天左右过期，续期有两条路：
  - refresh token：POST https://auth.openai.com/oauth/token（grant_type=refresh_token）
  - 网页版的 session token（cookie __Secure-next-auth.session-token）：GET https://chatgpt.com/api/auth/session

OAuth 登录（PKCE 授权码）：后台生成授权链接，用户在自己的浏览器里登录，
登录后浏览器跳到回调地址，把地址栏里的整段地址贴回来，后台用 code 换令牌。
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from curl_cffi.requests import AsyncSession, RequestsError

from ..protocol.credentials import CODEX_CLIENT_ID, PLATFORM_CLIENT_ID
from .errors import UpstreamError
from .profile import BrowserProfile

AUTH_BASE = "https://auth.openai.com"
SESSION_URL = "https://chatgpt.com/api/auth/session"
SESSION_COOKIE = "__Secure-next-auth.session-token"
FLOW_TTL = 900
_TERMINAL = ("invalid_grant", "invalid_refresh_token", "refresh_token_invalidated", "refresh_token_expired", "session has ended")


@dataclass
class OAuthClient:
    key: str
    label: str
    client_id: str
    authorize_url: str
    token_url: str
    redirect_uri: str
    extra: dict[str, str] = field(default_factory=dict)
    json_exchange: bool = False


OAUTH_CLIENTS = {
    "platform": OAuthClient(
        key="platform",
        label="OpenAI 平台登录",
        client_id=PLATFORM_CLIENT_ID,
        authorize_url=AUTH_BASE + "/api/accounts/authorize",
        token_url=AUTH_BASE + "/api/accounts/oauth/token",
        redirect_uri="https://platform.openai.com/auth/callback",
        extra={
            "audience": "https://api.openai.com/v1",
            "screen_hint": "login_or_signup",
            "max_age": "0",
            "auth0Client": "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9",
        },
        json_exchange=True,
    ),
    "codex": OAuthClient(
        key="codex",
        label="Codex 登录",
        client_id=CODEX_CLIENT_ID,
        authorize_url=AUTH_BASE + "/oauth/authorize",
        token_url=AUTH_BASE + "/oauth/token",
        redirect_uri="http://localhost:1455/auth/callback",
        extra={"id_token_add_organizations": "true", "codex_cli_simplified_flow": "true"},
    ),
}


class TokenRefreshError(UpstreamError):
    def __init__(self, message: str, *, terminal: bool) -> None:
        super().__init__("unauthorized", message)
        self.terminal = terminal


def _session(profile: BrowserProfile, proxy: str) -> AsyncSession:
    return AsyncSession(impersonate=profile.impersonate, proxy=proxy or None, timeout=60, verify=True)


def _error_text(resp: Any) -> str:
    try:
        data = resp.json()
    except ValueError:
        return str(resp.text or "")[:300]
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or "")[:300]
        return str(data.get("error_description") or err or data.get("detail") or "")[:300]
    return str(data)[:300]


async def refresh_access_token(refresh_token: str, client_id: str, *, profile: BrowserProfile, proxy: str = "") -> dict[str, str]:
    async with _session(profile, proxy) as session:
        try:
            resp = await session.post(AUTH_BASE + "/oauth/token", timeout=60, headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": profile.user_agent,
            }, data=urlencode({"grant_type": "refresh_token", "refresh_token": refresh_token,
                               "client_id": client_id or PLATFORM_CLIENT_ID}))
        except RequestsError as exc:
            raise UpstreamError("network", "续期连接失败（" + str(exc)[:200] + "）") from exc
    if resp.status_code != 200:
        text = _error_text(resp)
        terminal = resp.status_code in (400, 401) and any(k in text.lower() or k in str(resp.text).lower() for k in _TERMINAL)
        raise TokenRefreshError("refresh token 续期失败（HTTP %d）：%s" % (resp.status_code, text), terminal=terminal)
    data = resp.json()
    access = str(data.get("access_token") or "")
    if not access:
        raise TokenRefreshError("续期没有返回 access token", terminal=False)
    return {
        "access_token": access,
        "refresh_token": str(data.get("refresh_token") or refresh_token),
        "id_token": str(data.get("id_token") or ""),
    }


async def refresh_from_session(session_token: str, *, profile: BrowserProfile, proxy: str = "") -> dict[str, str]:
    async with _session(profile, proxy) as session:
        session.cookies.set(SESSION_COOKIE, session_token, domain=".chatgpt.com", secure=True)
        try:
            resp = await session.get(SESSION_URL, timeout=60, headers={
                "Accept": "application/json",
                "User-Agent": profile.user_agent,
                "Referer": "https://chatgpt.com/",
                **profile.client_hints(),
            })
        except RequestsError as exc:
            raise UpstreamError("network", "续期连接失败（" + str(exc)[:200] + "）") from exc
        rotated = ""
        try:
            rotated = str(session.cookies.get(SESSION_COOKIE, domain=".chatgpt.com") or "")
        except Exception:
            rotated = ""
    if resp.status_code != 200:
        raise TokenRefreshError("session token 续期失败（HTTP %d）" % resp.status_code, terminal=False)
    try:
        data = resp.json()
    except ValueError:
        raise TokenRefreshError("session 接口返回的不是 JSON（可能被 Cloudflare 拦截）", terminal=False)
    access = str((data or {}).get("accessToken") or "")
    if not access:
        raise TokenRefreshError("session token 已失效（没有返回 accessToken）", terminal=True)
    return {"access_token": access, "session_token": rotated or str(data.get("sessionToken") or "") or session_token}


@dataclass
class _Flow:
    client: OAuthClient
    verifier: str
    state: str
    created: float


class OAuthFlows:
    """进行中的 OAuth 登录（内存里，15 分钟有效）。"""

    def __init__(self) -> None:
        self._flows: dict[str, _Flow] = {}

    def start(self, client_key: str = "platform", email_hint: str = "") -> dict[str, Any]:
        client = OAUTH_CLIENTS.get(client_key)
        if client is None:
            raise ValueError("不认识的登录方式：" + client_key)
        self._prune()
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        flow_id = secrets.token_urlsafe(12)
        state = flow_id + "." + secrets.token_urlsafe(12)
        params = {
            "response_type": "code",
            "client_id": client.client_id,
            "redirect_uri": client.redirect_uri,
            "scope": "openid profile email offline_access",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            **client.extra,
        }
        if client.key == "platform":
            params.update({"issuer": AUTH_BASE, "nonce": secrets.token_urlsafe(24), "device_id": str(uuid.uuid4()),
                           "response_mode": "query"})
        if email_hint:
            params["login_hint"] = email_hint
        self._flows[flow_id] = _Flow(client=client, verifier=verifier, state=state, created=time.time())
        return {"flow": flow_id, "url": client.authorize_url + "?" + urlencode(params), "redirect_uri": client.redirect_uri,
                "expires_in": FLOW_TTL}

    async def finish(self, flow_id: str, callback: str, *, profile: BrowserProfile, proxy: str = "") -> dict[str, str]:
        self._prune()
        code, state = _code_from(callback)
        if state and "." in state:
            flow_id = state.split(".", 1)[0]
        flow = self._flows.get(flow_id)
        if flow is None:
            raise ValueError("这次登录已经过期，请重新生成授权链接")
        if state and state != flow.state:
            raise ValueError("state 对不上：贴的是另一次登录的地址")
        if not code:
            raise ValueError("地址里没有 code")
        client = flow.client
        body = {"grant_type": "authorization_code", "client_id": client.client_id, "code": code,
                "code_verifier": flow.verifier, "redirect_uri": client.redirect_uri}
        headers = {"Accept": "application/json", "User-Agent": profile.user_agent, "Origin": AUTH_BASE}
        async with _session(profile, proxy) as session:
            try:
                if client.json_exchange:
                    resp = await session.post(client.token_url, json=body, timeout=60,
                                              headers={**headers, "Content-Type": "application/json"})
                else:
                    resp = await session.post(client.token_url, data=urlencode(body), timeout=60,
                                              headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
            except RequestsError as exc:
                raise UpstreamError("network", "换令牌连接失败（" + str(exc)[:200] + "）") from exc
        if resp.status_code != 200:
            raise ValueError("OpenAI 拒绝换令牌（HTTP %d）：%s" % (resp.status_code, _error_text(resp)))
        data = resp.json()
        if not data.get("access_token"):
            raise ValueError("OpenAI 没有返回 access token")
        self._flows.pop(flow_id, None)
        return {
            "access_token": str(data["access_token"]),
            "refresh_token": str(data.get("refresh_token") or ""),
            "id_token": str(data.get("id_token") or ""),
            "client_id": client.client_id,
        }

    def _prune(self) -> None:
        now = time.time()
        for key in [k for k, f in self._flows.items() if now - f.created > FLOW_TTL]:
            self._flows.pop(key, None)
        while len(self._flows) > 50:
            oldest = min(self._flows, key=lambda k: self._flows[k].created)
            self._flows.pop(oldest, None)


def _code_from(callback: str) -> tuple[str, str]:
    raw = str(callback or "").strip()
    if raw.startswith(("http://", "https://")):
        query = parse_qs(urlparse(raw).query)
        if query.get("error"):
            raise ValueError("登录没有成功：" + str((query.get("error_description") or query["error"])[0]))
        return str((query.get("code") or [""])[0]), str((query.get("state") or [""])[0])
    return raw, ""
