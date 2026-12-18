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
from ..protocol import models as catalogs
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
    models_cache: tuple[float, dict[str, Any]] = (0.0, {})
    catalog_accounts: tuple[str, ...] = ()
    catalog_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    responses: Any = None   # ResponseManager：Responses 接口正在跑、刚答完的回答


# 账号的目录里没有“默认”那一项时补一个：model=auto 由 ChatGPT 自己挑，和网页“默认 · 即时”一样
AUTO = {"slug": "auto", "title": "默认", "short": "默认", "efforts": [], "labels": {}, "default_effort": "",
        "options": [{"model": "auto", "effort": "", "label": "即时", "caption": "默认"}], "legacy": False, "retires": "",
        "priority": -1, "range": True}


async def model_catalog(ctx: Context) -> dict[str, Any]:
    """所有可用账号的模型选择器目录合在一起（见 cra/protocol/models.py），5 分钟内用缓存。"""
    async with ctx.catalog_lock:
        return await _catalog(ctx)


async def _catalog(ctx: Context) -> dict[str, Any]:
    accounts = ctx.pool.usable()
    ids = tuple(sorted(a["id"] for a in accounts))
    stamp, cached = ctx.models_cache
    if ctx.catalog_accounts != ids:
        cached = {}
    if cached and time.time() - stamp < 300:
        return cached
    slots = asyncio.Semaphore(4)

    async def fetch(account):
        try:
            async with slots, asyncio.timeout(12):
                client = await ctx.pool.client(account)
                found = await client.models()
                if isinstance(found, dict):
                    return found
                plain = [_plain(m) for m in found]
                return {"models": plain, "slugs": {m["slug"]: m["efforts"] for m in plain}}
        except (UpstreamError, TimeoutError):
            return {}

    merged = catalogs.merge([c for c in await asyncio.gather(*(fetch(a) for a in accounts)) if c])
    if not any(m["slug"] == "auto" and m.get("range") for m in merged["models"]):
        merged["models"] = [AUTO, *(m for m in merged["models"] if m["slug"] != "auto")]
    if len(merged["models"]) > 1:
        ctx.catalog_accounts = ids
        ctx.models_cache = (time.time(), merged)
        return merged
    return cached or merged


def _plain(item: dict[str, Any]) -> dict[str, Any]:
    """只给了 slug、title、efforts 的简单目录（测试替身）补成选择器的一项。"""
    slug, title = str(item["slug"]), str(item.get("title") or item["slug"])
    efforts = list(item.get("efforts") or [])
    labels = {e: (item.get("labels") or {}).get(e) or catalogs.EFFORT_NAMES.get(e, e) for e in efforts}
    short = catalogs.short_title(title)
    options = [{"model": slug, "effort": e, "label": labels[e], "caption": short} for e in efforts] \
        or [{"model": slug, "effort": "", "label": "默认", "caption": short}]
    return {"slug": slug, "title": title, "short": short, "efforts": efforts, "labels": labels,
            "default_effort": "", "options": options, "legacy": bool(item.get("legacy")), "retires": "", "priority": 0,
            "range": False}


def model_choice(ctx: Context, model: Any = None, effort: str = "", tier: Any = "") -> tuple[str, str, str]:
    """请求里的（模型、档位、速度）；没写或写 default 用后台保存的。档位换成网页版的名字；写的是选择器一项的编号时
    换成这一项滑杆上那一档的模型，其余的把档位调到这个模型有的档位上（见 models.resolve）；速度只在这一档支持时才用。"""
    if model and model != "default":
        chosen, level, speed = str(model), effort, tier
    else:
        saved = json.loads(ctx.store.setting("model_choice", '["auto", ""]'))
        chosen, level, speed = saved[0], effort or saved[1], tier or (saved[2] if len(saved) > 2 else "")
    catalog = ctx.models_cache[1] or {}
    chosen, level = catalogs.resolve(catalog, chosen, catalogs.normalize_effort(level))
    return chosen, level, catalogs.fit_tier(catalog, chosen, level, speed)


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
