"""账号池：挑账号、管令牌续期、管每个账号的浏览器会话和出口代理。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable

from .config import Settings
from .protocol import models as catalogs
from .protocol.credentials import token_facts
from .store import Store, now
from .upstream.auth import TokenRefreshError, refresh_access_token, refresh_from_session
from .upstream.client import ChatGPTClient
from .upstream.errors import UpstreamError
from .upstream.profile import BrowserProfile

log = logging.getLogger("cra.pool")

REFRESH_AHEAD = 300            # 令牌剩不到 5 分钟就先续期再用
BACKGROUND_AHEAD = 24 * 3600   # 后台：一天内过期的提前续期
CLIENT_IDLE = 1800
RATE_LIMIT_COOLDOWN = 900
CHALLENGE_COOLDOWN = 120

ClientFactory = Callable[[dict[str, Any], str, BrowserProfile, str], Any]


def _default_factory(account: dict[str, Any], proxy: str, profile: BrowserProfile, timezone_name: str) -> ChatGPTClient:
    return ChatGPTClient(account["access_token"], profile=profile, device_id=account["device_id"], proxy=proxy,
                         timezone_name=timezone_name)


def public_account(account: dict[str, Any]) -> dict[str, Any]:
    """给管理后台看的样子：不带令牌，只说有没有。"""
    out = {k: v for k, v in account.items() if k not in ("access_token", "refresh_token", "session_token", "device_id")}
    out["has_access_token"] = bool(account.get("access_token"))
    out["has_refresh_token"] = bool(account.get("refresh_token"))
    out["has_session_token"] = bool(account.get("session_token"))
    out["can_refresh"] = bool(account.get("refresh_token") or account.get("session_token"))
    return out


class AccountPool:
    def __init__(self, store: Store, settings: Settings, client_factory: ClientFactory | None = None) -> None:
        self.store = store
        self.settings = settings
        self.profile = BrowserProfile.chrome(settings.impersonate)
        self._factory = client_factory or _default_factory
        self._clients: dict[str, tuple[str, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._inflight: dict[str, int] = {}
        self._usage: dict[str, dict[str, Any]] = {}
        self._usage_locks: dict[str, asyncio.Lock] = {}
        self._catalogs: dict[str, tuple[float, dict[str, Any]]] = {}
        self._catalog_locks: dict[str, asyncio.Lock] = {}

    async def catalog(self, account: dict[str, Any]) -> dict[str, Any]:
        """这个账号自己的模型选择器目录（套餐不同，目录不同），5 分钟内用缓存；取不到用上一次的。"""
        key = account["id"]
        async with self._catalog_locks.setdefault(key, asyncio.Lock()):
            stamp, cached = self._catalogs.get(key, (0.0, {}))
            if cached and time.time() - stamp < 300:
                return cached
            try:
                async with asyncio.timeout(12):
                    client = await self.client(account)
                    found = await client.models()
            except (UpstreamError, TimeoutError):
                return cached
            found = found if isinstance(found, dict) else catalogs.plain(found)
            if found.get("models"):
                self._catalogs[key] = (time.time(), found)
            return found or cached

    def own_choice(self, account: dict[str, Any]) -> tuple[str, str, str] | None:
        """这个账号自己的默认（模型、档位、速度）；没单独设返回 None（用总的默认）。"""
        try:
            saved = json.loads(account.get("model_choice") or "null")
        except ValueError:
            return None
        if not isinstance(saved, list) or len(saved) < 2 or not saved[0]:
            return None
        return str(saved[0]), str(saved[1]), str(saved[2]) if len(saved) > 2 else ""

    async def quota(self, account: dict[str, Any], force: bool = False) -> dict[str, Any]:
        key = account["id"]
        async with self._usage_locks.setdefault(key, asyncio.Lock()):
            cached = self._usage.get(key)
            if cached and now() - cached["checked"] < (3 if force else 60):
                return cached
            try:
                async with asyncio.timeout(5):
                    client = await self.client(account)
                    result = await client.quota()
            except (UpstreamError, TimeoutError, ValueError, TypeError, AttributeError):
                result = {"checked": now(), "error": True}
            self._usage[key] = result
            return result

    async def astra_caps(self) -> tuple[set[str], bool]:
        accounts = self.usable()
        results = await asyncio.gather(*(self.quota(a) for a in accounts))
        capped = {a["id"] for a, usage in zip(accounts, results)
                  if usage.get("astra") is False or int(self.store.setting("astra_until:" + a["id"], "0")) > now()}
        return capped, bool(accounts) and len(capped) == len(accounts)

    # ---- 代理 ----

    def default_proxy_ref(self) -> str:
        return self.store.setting("default_proxy", "") or self.settings.default_proxy

    def resolve_proxy(self, ref: str) -> str:
        """账号或设置里的代理写法 → 实际地址。'' 用默认，'direct' 直连，'id:xxx' 代理表里的一条，其余就是地址。"""
        ref = (ref or "").strip() or self.default_proxy_ref().strip()
        if not ref or ref == "direct":
            return ""
        if ref.startswith("id:"):
            row = self.store.proxy(ref[3:])
            return str(row["url"]) if row else ""
        return ref

    def proxy_for(self, account: dict[str, Any] | None) -> str:
        return self.resolve_proxy(str((account or {}).get("proxy") or ""))

    # ---- 挑账号 ----

    def usable(self) -> list[dict[str, Any]]:
        t = now()
        return [a for a in self.store.accounts()
                if a["enabled"] and a["access_token"] and a["status"] != "invalid" and a["cooldown_until"] <= t]

    def pick(self, account_id: str = "", exclude: set[str] | frozenset[str] = frozenset()) -> dict[str, Any]:
        if account_id:
            account = self.store.account(account_id)
            if account is None:
                raise UpstreamError("account_unavailable", "这个账号已经不在了")
            if not account["enabled"]:
                raise UpstreamError("account_unavailable", "这个账号已停用")
            if account["status"] == "invalid":
                raise UpstreamError("account_unavailable", "这个账号的令牌已失效，需要重新添加")
            if account["cooldown_until"] > now():
                raise UpstreamError("rate_limited", "这个账号额度用完了，稍后再试",
                                    retry_after=account["cooldown_until"] - now())
            return account
        candidates = [a for a in self.usable() if a["id"] not in exclude]
        if not candidates:
            raise UpstreamError("no_account", "没有可用的账号")
        return min(candidates, key=lambda a: (self._inflight.get(a["id"], 0), a["last_used_at"]))

    def begin(self, account_id: str) -> None:
        self._inflight[account_id] = self._inflight.get(account_id, 0) + 1

    def end(self, account_id: str) -> None:
        self._inflight[account_id] = max(0, self._inflight.get(account_id, 0) - 1)

    # ---- 客户端 ----

    async def client(self, account: dict[str, Any]) -> Any:
        """拿这个账号的客户端；令牌快过期了先续期。"""
        if account.get("expires_at") and account["expires_at"] - now() < REFRESH_AHEAD and (account["refresh_token"] or account["session_token"]):
            account = await self.refresh(account["id"])
        proxy = self.proxy_for(account)
        signature = proxy + "|" + self.profile.impersonate
        cached = self._clients.get(account["id"])
        if cached and cached[0] == signature:
            client = cached[1]
            client.access_token = account["access_token"]
            return client
        if cached:
            await _close(cached[1])
        client = self._factory(account, proxy, self.profile, self.settings.timezone)
        self._clients[account["id"]] = (signature, client)
        return client

    async def drop_client(self, account_id: str) -> None:
        cached = self._clients.pop(account_id, None)
        if cached:
            await _close(cached[1])

    async def forget(self, account_id: str) -> None:
        """账号换了一套令牌（重新登录）：原来的连接、额度和模型目录的缓存都不要了。"""
        await self.drop_client(account_id)
        self._usage.pop(account_id, None)
        self._catalogs.pop(account_id, None)

    # ---- 续期 ----

    async def refresh(self, account_id: str, *, force: bool = True) -> dict[str, Any]:
        lock = self._locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            account = self.store.account(account_id)
            if account is None:
                raise UpstreamError("account_unavailable", "这个账号已经不在了")
            if not force and account["expires_at"] and account["expires_at"] - now() > REFRESH_AHEAD:
                return account
            proxy = self.proxy_for(account)
            try:
                if account["refresh_token"]:
                    tokens = await refresh_access_token(account["refresh_token"], account["client_id"],
                                                        profile=self.profile, proxy=proxy)
                elif account["session_token"]:
                    tokens = await refresh_from_session(account["session_token"], profile=self.profile, proxy=proxy)
                else:
                    raise TokenRefreshError("这个账号没有 refresh token 或 session token，令牌过期后只能重新添加", terminal=True)
            except TokenRefreshError as exc:
                values: dict[str, Any] = {"status_note": exc.message}
                if exc.terminal:
                    values["status"] = "invalid"
                self.store.update_account(account_id, values)
                log.warning("账号 %s 续期失败：%s", account_id, exc.message)
                raise
            facts = token_facts(tokens["access_token"])
            values = {
                "access_token": tokens["access_token"],
                "expires_at": facts.get("expires_at", 0),
                "last_refresh_at": now(),
                "status": "ok" if account["status"] in ("invalid", "error") else account["status"],
                "status_note": "",
            }
            if tokens.get("refresh_token"):
                values["refresh_token"] = tokens["refresh_token"]
            if tokens.get("session_token"):
                values["session_token"] = tokens["session_token"]
            for key in ("email", "plan"):
                if facts.get(key) and not account[key]:
                    values[key] = facts[key]
            self.store.update_account(account_id, values)
            log.info("账号 %s 的令牌已续期", account_id)
            return self.store.account(account_id) or account

    # ---- 结果 ----

    def report_ok(self, account_id: str) -> None:
        self.store.count_use(account_id, True)
        account = self.store.account(account_id)
        if account and account["status"] in ("cooling", "error"):
            self.store.update_account(account_id, {"status": "ok", "status_note": "", "cooldown_until": 0})

    def report_error(self, account_id: str, error: UpstreamError) -> None:
        self.store.count_use(account_id, False)
        if error.code == "unauthorized":
            self.store.update_account(account_id, {"status": "invalid", "status_note": error.message[:200]})
        elif error.code == "rate_limited":
            wait = error.retry_after or RATE_LIMIT_COOLDOWN
            self.store.update_account(account_id, {"status": "cooling", "cooldown_until": now() + min(wait, 7 * 86400),
                                                   "status_note": error.message[:200]})
        elif error.code == "challenge":
            self.store.update_account(account_id, {"status": "cooling", "cooldown_until": now() + CHALLENGE_COOLDOWN,
                                                   "status_note": error.message[:200]})
        elif error.code in ("forbidden",):
            self.store.update_account(account_id, {"status": "error", "status_note": error.message[:200]})

    # ---- 检测账号 ----

    async def check(self, account_id: str) -> dict[str, Any]:
        account = self.store.account(account_id)
        if account is None:
            raise UpstreamError("account_unavailable", "这个账号已经不在了")
        for attempt in (1, 2):
            client = await self.client(account)
            try:
                info = await client.account_info()
                break
            except UpstreamError as exc:
                if exc.code == "unauthorized" and attempt == 1 and (account["refresh_token"] or account["session_token"]):
                    account = await self.refresh(account_id)
                    continue
                self.report_error(account_id, exc)
                self.store.update_account(account_id, {"last_check_at": now(), "status_note": exc.message[:200]})
                raise
        values: dict[str, Any] = {"last_check_at": now(), "status_note": ""}
        for key in ("email", "plan", "default_model"):
            if info.get(key):
                values[key] = info[key]
        if account["status"] in ("error", "invalid"):
            values["status"] = "ok"
        self.store.update_account(account_id, values)
        return info

    # ---- 后台 ----

    async def maintain(self) -> None:
        """定时：续期快过期的令牌，关掉闲置的浏览器会话，清理旧的调用记录。"""
        while True:
            try:
                await self.maintain_once()
            except Exception:
                log.exception("后台维护出错")
            await asyncio.sleep(self.settings.refresh_interval)

    async def maintain_once(self) -> None:
        t = now()
        for account in self.store.accounts():
            expiring = account["expires_at"] and account["expires_at"] - t < BACKGROUND_AHEAD
            recently = t - account["last_refresh_at"] < 3600   # session 接口可能还给同一个令牌，别一直刷
            if not recently and account["enabled"] and account["status"] != "invalid" and expiring and (account["refresh_token"] or account["session_token"]):
                try:
                    await self.refresh(account["id"])
                except UpstreamError:
                    pass
            if account["status"] == "cooling" and account["cooldown_until"] <= t:
                self.store.update_account(account["id"], {"status": "ok", "cooldown_until": 0})
        idle = time.monotonic() - CLIENT_IDLE
        for account_id, (_, client) in list(self._clients.items()):
            if getattr(client, "last_used", 0) < idle and not self._inflight.get(account_id):
                await self.drop_client(account_id)
        self.store.prune_calls(t - self.settings.call_retention_days * 86400)

    async def close(self) -> None:
        for account_id in list(self._clients):
            await self.drop_client(account_id)


async def _close(client: Any) -> None:
    closer = getattr(client, "close", None)
    if closer:
        try:
            await closer()
        except Exception:
            pass
