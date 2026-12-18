"""接口层共用的东西：上下文、错误、调用密钥校验、调用记录、SSE 心跳。"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from fastapi import Request
from fastapi.responses import JSONResponse

from ..config import Settings
from ..pool import AccountPool
from ..store import Store
from ..upstream.auth import OAuthFlows
from ..upstream.errors import UpstreamError

HEARTBEAT = 15.0


@dataclass
class Context:
    settings: Settings
    store: Store
    pool: AccountPool
    oauth: OAuthFlows = field(default_factory=OAuthFlows)
    admin_sessions: dict[str, float] = field(default_factory=dict)
    login_failures: dict[str, list[float]] = field(default_factory=dict)
    models_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
    catalog_accounts: tuple[str, ...] = ()
    catalog_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


async def model_catalog(ctx: Context) -> list[dict[str, Any]]:
    async with ctx.catalog_lock:
        return await _catalog(ctx)


async def _catalog(ctx: Context) -> list[dict[str, Any]]:
    accounts = ctx.pool.usable()
    ids = tuple(sorted(a["id"] for a in accounts))
    stamp, cached = ctx.models_cache
    if ctx.catalog_accounts != ids:
        cached = []
    if cached and time.time() - stamp < 300:
        return cached
    models = {"auto": {"slug": "auto", "title": "Auto", "efforts": []}}
    slots = asyncio.Semaphore(4)

    async def fetch(account):
        try:
            async with slots, asyncio.timeout(8):
                client = await ctx.pool.client(account)
                return await client.models()
        except (UpstreamError, TimeoutError):
            return []

    for items in await asyncio.gather(*(fetch(a) for a in accounts)):
        for item in items:
            current = models.setdefault(item["slug"], {**item, "efforts": []})
            current.setdefault("labels", {}).update(item.get("labels", {}))
            for preset in item.get("presets", []):
                if preset not in current.setdefault("presets", []):
                    current["presets"].append(preset)
            for effort in item.get("efforts", []):
                if effort not in current["efforts"]:
                    current["efforts"].append(effort)
    if len(models) > 1:
        cached = list(models.values())
        ctx.catalog_accounts = ids
        ctx.models_cache = (time.time(), cached)
    return cached or list(models.values())


def model_choice(ctx: Context, model: Any = None, effort: str = "") -> tuple[str, str]:
    if model and model != "default":
        return str(model), effort
    saved = json.loads(ctx.store.setting("model_choice", '["auto", ""]'))
    return saved[0], effort or saved[1]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "type": code, **extra}}


def error_response(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(error_body(code, message, **extra), status_code=status)


def upstream_response(exc: UpstreamError) -> JSONResponse:
    extra = {"retry_after": exc.retry_after} if exc.retry_after else {}
    response = error_response(exc.http_status, exc.code, exc.message, **extra)
    if exc.retry_after:
        response.headers["Retry-After"] = str(exc.retry_after)
    return response


def ctx_of(request: Request) -> Context:
    return request.app.state.ctx


def client_ip(request: Request) -> str:
    if ctx_of(request).settings.trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()[:64]
        real = request.headers.get("x-real-ip", "")
        if real:
            return real.strip()[:64]
    return request.client.host if request.client else ""


@dataclass
class Caller:
    key_id: str
    name: str


def require_key(request: Request) -> Caller:
    ctx = ctx_of(request)
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header[:7].lower() == "bearer " else request.headers.get("x-api-key", "").strip()
    if not token:
        raise ApiError(401, "missing_key", "缺少调用密钥：请求头写 Authorization: Bearer <密钥>")
    for static in ctx.settings.static_api_keys:
        if hmac.compare_digest(static.encode(), token.encode()):
            return Caller("env", "环境变量里的密钥")
    row = ctx.store.key_by_secret(token)
    if not row or not row["enabled"]:
        raise ApiError(401, "invalid_key", "调用密钥不对或已停用")
    ctx.store.touch_key(row["id"])
    return Caller(row["id"], row["name"])


class CallLog:
    """一次接口调用的记录：结束时写进 calls 表。"""

    def __init__(self, request: Request, caller: Caller, endpoint: str, *, model: str = "", stream: bool = False,
                 in_chars: int = 0) -> None:
        self.store = ctx_of(request).store
        self.started = time.monotonic()
        self.first_ms = 0
        self.values: dict[str, Any] = {
            "key_id": caller.key_id, "endpoint": endpoint, "model": model, "stream": 1 if stream else 0,
            "in_chars": in_chars, "client_ip": client_ip(request),
        }
        self._saved = False

    def first_output(self) -> None:
        if not self.first_ms:
            self.first_ms = max(1, int((time.monotonic() - self.started) * 1000))

    def finish(self, *, ok: bool, http_status: int = 200, error_code: str = "", account_id: str = "", out_chars: int = 0,
               conversation_id: str = "") -> None:
        if self._saved:
            return
        self._saved = True
        self.store.record_call({
            **self.values,
            "ok": 1 if ok else 0,
            "http_status": http_status,
            "error_code": error_code,
            "account_id": account_id,
            "out_chars": max(0, out_chars),
            "conversation_id": conversation_id,
            "duration_ms": int((time.monotonic() - self.started) * 1000),
            "first_ms": self.first_ms,
        })


def sse(event: str | None, data: Any) -> str:
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return ("event: " + event + "\n" if event else "") + "data: " + payload + "\n\n"


async def with_heartbeat(source: AsyncIterator[Any], interval: float = HEARTBEAT) -> AsyncIterator[Any]:
    """转交 source 的每一项；长时间没有新的一项（比如在思考）时交出 None，调用方据此发一条 SSE 注释保活。"""
    pending: asyncio.Future[Any] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(source.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield None
                continue
            task, pending = pending, None
            try:
                item = task.result()
            except StopAsyncIteration:
                return
            yield item
    finally:
        if pending is not None:
            pending.cancel()
            with contextlib.suppress(BaseException):
                await pending
        closer = getattr(source, "aclose", None)
        if closer:
            with contextlib.suppress(BaseException):
                await closer()


async def chain_first(first: list[Any], rest: AsyncIterator[Any]) -> AsyncIterator[Any]:
    """先交出已经取出来的几项，再接着交 rest 的。"""
    for item in first:
        yield item
    async for item in rest:
        yield item


async def close_quietly(agen: Any) -> None:
    """客户端断开时及时关掉上游的流（不等垃圾回收）。"""
    closer = getattr(agen, "aclose", None)
    if closer:
        with contextlib.suppress(BaseException):
            await closer()


async def read_json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "bad_json", "请求体不是合法的 JSON")
    if not isinstance(body, dict):
        raise ApiError(400, "bad_json", "请求体应当是一个 JSON 对象")
    return body
