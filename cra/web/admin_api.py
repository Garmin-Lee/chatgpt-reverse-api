"""管理后台的接口（/admin/api）。登录用管理密钥，登录后靠 HttpOnly cookie；
改东西的请求还要带请求头 X-CRA-Admin: 1（别的网站的表单带不了，防跨站请求）。"""
from __future__ import annotations

import hashlib
import json
import hmac
import re
import secrets
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from curl_cffi.requests import AsyncSession, RequestsError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .. import __version__
from ..pool import public_account
from ..protocol.credentials import CredentialError, parse_import, token_facts
from ..protocol.proof import timezone_info
from ..store import now
from ..upstream.auth import OAUTH_CLIENTS, TokenRefreshError, refresh_access_token, refresh_from_session
from ..upstream.errors import UpstreamError
from ..protocol import models as catalogs
from .common import ApiError, client_ip, ctx_of, model_catalog, model_choice, read_json, upstream_response

router = APIRouter(prefix="/admin/api")
COOKIE = "cra_admin"
SESSION_TTL = 12 * 3600
LOGIN_WINDOW, LOGIN_LIMIT = 600, 10
PROXY_URL = re.compile(r"^(https?|socks5h?|socks4a?)://[^\s/]+(:\d+)?/?$", re.I)
TRACE_URL = "https://chatgpt.com/cdn-cgi/trace"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def require_admin(request: Request) -> None:
    ctx = ctx_of(request)
    token = request.cookies.get(COOKIE, "")
    expiry = ctx.admin_sessions.get(_digest(token)) if token else None
    if not expiry or expiry < time.time():
        raise ApiError(401, "login_required", "请先登录管理后台")
    if request.method not in ("GET", "HEAD") and request.headers.get("x-cra-admin") != "1":
        raise ApiError(403, "csrf", "缺少后台请求头 X-CRA-Admin")


def mask_proxy(url: str) -> str:
    if not url or "@" not in url:
        return url
    parts = urlsplit(url)
    user = parts.username or ""
    host = parts.hostname or ""
    port = (":" + str(parts.port)) if parts.port else ""
    return urlunsplit((parts.scheme, user + ":****@" + host + port, parts.path, "", ""))


def _proxy_ref(ctx: Any, value: Any) -> str:
    ref = str(value or "").strip()
    if ref in ("", "direct"):
        return ref
    if ref.startswith("id:"):
        if not ctx.store.proxy(ref[3:]):
            raise ApiError(400, "bad_proxy", "选的代理不存在")
        return ref
    if not PROXY_URL.match(ref):
        raise ApiError(400, "bad_proxy", "代理地址不对，应当像 http://主机:端口 或 socks5://用户:密码@主机:端口")
    return ref


def _public_proxy_ref(ref: str) -> str:
    return ref if ref in ("", "direct") or ref.startswith("id:") else mask_proxy(ref)


def _account_view(account: dict[str, Any]) -> dict[str, Any]:
    view = public_account(account)
    view["proxy"] = _public_proxy_ref(account["proxy"])
    view["usable"] = bool(account["enabled"] and account["access_token"] and account["status"] != "invalid"
                          and account["cooldown_until"] <= now())
    try:    # 这个账号单独设的默认（模型、档位[、fast]）；没设是 None（用总览里的默认模型）
        own = json.loads(account.get("model_choice") or "null")
    except ValueError:
        own = None
    view["model_choice"] = own if isinstance(own, list) and len(own) >= 2 else None
    return view


def _checked_choice(catalog: dict[str, Any], choice: Any) -> list[str]:
    """后台要保存的（模型、档位[、速度]）：只收这份目录的选择器里有的。"""
    if not isinstance(choice, list) or len(choice) not in (2, 3) or not all(isinstance(v, str) for v in choice):
        raise ApiError(400, "bad_model", "请指定模型和档位")
    if not catalogs.supports(catalog, choice[0], choice[1]):
        raise ApiError(400, "bad_model", "当前账号不支持这个模型或档位")
    tier = catalogs.normalize_tier(choice[2]) if len(choice) > 2 else ""
    if tier and catalogs.fit_tier(catalog, choice[0], choice[1], tier) != tier:
        raise ApiError(400, "bad_model", "这一档不能选快速")
    return [choice[0], choice[1], tier] if tier else choice[:2]


# ---- 登录 ----

@router.post("/login")
async def login(request: Request):
    ctx = ctx_of(request)
    ip = client_ip(request)
    recent = [t for t in ctx.login_failures.get(ip, []) if time.time() - t < LOGIN_WINDOW]
    if len(recent) >= LOGIN_LIMIT:
        raise ApiError(429, "too_many_attempts", "登录失败次数太多，10 分钟后再试")
    body = await read_json(request)
    key = str(body.get("key") or "")
    if not key or not hmac.compare_digest(key.encode(), ctx.settings.admin_key.encode()):
        recent.append(time.time())
        ctx.login_failures[ip] = recent
        raise ApiError(401, "wrong_key", "管理密钥不对")
    ctx.login_failures.pop(ip, None)
    token = secrets.token_urlsafe(32)
    for digest in [d for d, exp in ctx.admin_sessions.items() if exp < time.time()]:
        ctx.admin_sessions.pop(digest, None)
    ctx.admin_sessions[_digest(token)] = time.time() + SESSION_TTL
    secure = request.url.scheme == "https" or (ctx.settings.trust_proxy_headers and request.headers.get("x-forwarded-proto") == "https")
    response = JSONResponse({"ok": True})
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="strict", secure=secure, path="/admin")
    return response


@router.post("/logout")
async def logout(request: Request):
    ctx = ctx_of(request)
    token = request.cookies.get(COOKIE, "")
    if token:
        ctx.admin_sessions.pop(_digest(token), None)
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/admin")
    return response


@router.get("/session", dependencies=[Depends(require_admin)])
async def session_info():
    return {"ok": True, "version": __version__}


# ---- 总览 ----

@router.get("/overview", dependencies=[Depends(require_admin)])
async def overview(request: Request):
    ctx = ctx_of(request)
    t = now()
    accounts = ctx.store.accounts()
    states = {"total": len(accounts), "usable": 0, "cooling": 0, "invalid": 0, "disabled": 0, "error": 0}
    for a in accounts:
        if not a["enabled"]:
            states["disabled"] += 1
        elif a["status"] == "invalid" or not a["access_token"]:
            states["invalid"] += 1
        elif a["cooldown_until"] > t:
            states["cooling"] += 1
        else:
            states["usable"] += 1
            if a["status"] == "error":
                states["error"] += 1
    offset = timezone_info(ctx.settings.timezone)[0]
    day_start = ((t + offset * 60) // 86400) * 86400 - offset * 60
    usage = ctx.store.usage(day_start - 13 * 86400, offset)
    today = next((d for d in usage["daily"] if d["day"] == (t + offset * 60) // 86400), None) or {}
    recent_errors, _ = ctx.store.calls(page=1, size=8, ok=False)
    return {
        "version": __version__,
        "tz_offset": offset,
        "accounts": states,
        "keys": len(ctx.store.keys()) + len(ctx.settings.static_api_keys),
        "today": {"calls": today.get("calls") or 0, "ok": today.get("ok") or 0,
                  "out_chars": today.get("out_chars") or 0, "avg_first_ms": int(today.get("avg_first_ms") or 0)},
        "daily": usage["daily"],
        "recent_errors": recent_errors,
    }


# ---- 账号 ----

@router.get("/accounts", dependencies=[Depends(require_admin)])
async def accounts(request: Request):
    return {"accounts": [_account_view(a) for a in ctx_of(request).store.accounts()]}


@router.post("/accounts", dependencies=[Depends(require_admin)])
async def add_account(request: Request):
    ctx = ctx_of(request)
    body = await read_json(request)
    try:
        creds = parse_import(str(body.get("kind") or "auto"), str(body.get("payload") or ""))
    except CredentialError as exc:
        raise ApiError(400, "bad_credentials", str(exc))
    target = _relogin_target(ctx, body)
    proxy_ref = target["proxy"] if target else _proxy_ref(ctx, body.get("proxy"))
    proxy = ctx.pool.resolve_proxy(proxy_ref)
    try:
        if not creds.get("access_token") and creds.get("refresh_token"):
            tokens = await refresh_access_token(creds["refresh_token"], creds.get("client_id", ""), profile=ctx.pool.profile, proxy=proxy)
            creds.update({"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"]})
            creds.update({k: v for k, v in token_facts(tokens["access_token"]).items() if k != "client_id"})
        elif not creds.get("access_token") and creds.get("session_token"):
            tokens = await refresh_from_session(creds["session_token"], profile=ctx.pool.profile, proxy=proxy)
            creds.update(tokens)
            creds.update({k: v for k, v in token_facts(tokens["access_token"]).items() if k != "client_id"})
    except TokenRefreshError as exc:
        raise ApiError(400, "refresh_failed", exc.message)
    except UpstreamError as exc:
        return upstream_response(exc)
    if target:
        return await _relogin(ctx, target, creds)
    return _save_account(ctx, creds, label=str(body.get("label") or ""), proxy_ref=proxy_ref, note=str(body.get("note") or ""))


def _relogin_target(ctx: Any, body: dict[str, Any]) -> dict[str, Any] | None:
    """请求里带了 account（账号编号）就是给这个账号重新登录：只换它的令牌，别的都不动。"""
    account_id = str(body.get("account") or "")
    if not account_id:
        return None
    account = ctx.store.account(account_id)
    if not account:
        raise ApiError(404, "not_found", "没有这个账号")
    return account


async def _relogin(ctx: Any, target: dict[str, Any], creds: dict[str, Any]) -> dict[str, Any]:
    """重新登录：账号编号、名字、出口、默认模型、成功失败次数都留着（名下的会话和文件还能接着用），
    令牌整套换成新的。原来的 refresh token、session token 一个不留，免得自动续期又拿失效的去换。"""
    email = str(creds.get("email") or "")
    if email and target["email"] and email.lower() != target["email"].lower():
        raise ApiError(400, "account_mismatch", "登录的是 %s，不是这个账号（%s）。要加别的账号请用“添加账号”" % (email, target["email"]))
    if email and not target["email"]:
        other = next((a for a in ctx.store.accounts() if a["id"] != target["id"] and a["email"].lower() == email.lower()), None)
        if other:
            raise ApiError(400, "account_mismatch", "%s 已经在账号列表里了（%s）" % (email, other["label"] or other["id"]))
    values: dict[str, Any] = {k: creds.get(k) or "" for k in ("access_token", "refresh_token", "session_token", "client_id")}
    values.update({"expires_at": int(creds.get("expires_at") or 0), "last_refresh_at": now(),
                   "status": "ok", "status_note": "", "cooldown_until": 0})
    for key in ("email", "plan"):
        if creds.get(key):
            values[key] = creds[key]
    ctx.store.update_account(target["id"], values)
    await ctx.pool.forget(target["id"])
    return {"account": _account_view(ctx.store.account(target["id"]) or target), "updated": True, "relogin": True}


def _save_account(ctx: Any, creds: dict[str, Any], *, label: str, proxy_ref: str, note: str = "") -> dict[str, Any]:
    values = {k: creds[k] for k in ("access_token", "refresh_token", "session_token", "client_id", "email", "plan", "expires_at") if creds.get(k)}
    values.update({"status": "ok", "status_note": "", "cooldown_until": 0})
    existing = None
    if creds.get("email"):
        existing = next((a for a in ctx.store.accounts() if a["email"] and a["email"].lower() == str(creds["email"]).lower()), None)
    if existing:
        if label:
            values["label"] = label[:60]
        if proxy_ref:
            values["proxy"] = proxy_ref
        ctx.store.update_account(existing["id"], values)
        account = ctx.store.account(existing["id"]) or existing
        return {"account": _account_view(account), "updated": True}
    values.update({"label": label[:60] or str(creds.get("email") or "")[:60], "proxy": proxy_ref, "note": note[:200]})
    account = ctx.store.add_account(values)
    return {"account": _account_view(account), "updated": False}


@router.patch("/accounts/{account_id}", dependencies=[Depends(require_admin)])
async def update_account(request: Request, account_id: str):
    ctx = ctx_of(request)
    account = ctx.store.account(account_id)
    if not account:
        raise ApiError(404, "not_found", "没有这个账号")
    body = await read_json(request)
    values: dict[str, Any] = {}
    if "label" in body:
        values["label"] = str(body["label"] or "")[:60]
    if "note" in body:
        values["note"] = str(body["note"] or "")[:200]
    if "enabled" in body:
        values["enabled"] = 1 if body["enabled"] else 0
    if "proxy" in body:
        values["proxy"] = _proxy_ref(ctx, body["proxy"])
    if body.get("reset"):
        values.update({"status": "ok", "status_note": "", "cooldown_until": 0})
    if "model_choice" in body:      # 空的（null、[]）是不单独设，跟着总的默认模型
        if body["model_choice"]:
            catalog = await ctx.pool.catalog(account)
            if not catalog.get("models"):
                raise ApiError(502, "upstream", "读不到这个账号的模型目录，稍后再试")
            values["model_choice"] = json.dumps(_checked_choice(catalog, body["model_choice"]))
        else:
            values["model_choice"] = ""
    ctx.store.update_account(account_id, values)
    if "proxy" in values:
        await ctx.pool.drop_client(account_id)
    return {"account": _account_view(ctx.store.account(account_id) or account)}


@router.get("/accounts/{account_id}/models", dependencies=[Depends(require_admin)])
async def account_models(request: Request, account_id: str):
    """这个账号自己的模型选择器目录（套餐不同，能选的不一样）。"""
    ctx = ctx_of(request)
    account = ctx.store.account(account_id)
    if not account:
        raise ApiError(404, "not_found", "没有这个账号")
    catalog = await ctx.pool.catalog(account)
    if not catalog.get("models"):
        raise ApiError(502, "upstream", "读不到这个账号的模型目录，稍后再试")
    return catalog


@router.delete("/accounts/{account_id}", dependencies=[Depends(require_admin)])
async def delete_account(request: Request, account_id: str):
    ctx = ctx_of(request)
    await ctx.pool.drop_client(account_id)
    if not ctx.store.delete_account(account_id):
        raise ApiError(404, "not_found", "没有这个账号")
    return {"ok": True}


@router.post("/accounts/{account_id}/refresh", dependencies=[Depends(require_admin)])
async def refresh_account(request: Request, account_id: str):
    ctx = ctx_of(request)
    current = ctx.store.account(account_id)
    if not current:
        raise ApiError(404, "not_found", "没有这个账号")
    if not (current["refresh_token"] or current["session_token"]):
        raise ApiError(400, "cannot_refresh", "这个账号只有 access token，不能自动续期；过期后请重新添加")
    try:
        account = await ctx.pool.refresh(account_id)
    except UpstreamError as exc:
        return upstream_response(exc)
    return {"account": _account_view(account)}


@router.get("/accounts/{account_id}/quota", dependencies=[Depends(require_admin)])
async def account_quota(request: Request, account_id: str, refresh: bool = False):
    ctx = ctx_of(request)
    account = ctx.store.account(account_id)
    if not account:
        raise ApiError(404, "not_found", "没有这个账号")
    return await ctx.pool.quota(account, refresh)


@router.post("/accounts/{account_id}/check", dependencies=[Depends(require_admin)])
async def check_account(request: Request, account_id: str):
    ctx = ctx_of(request)
    try:
        info = await ctx.pool.check(account_id)
    except UpstreamError as exc:
        return upstream_response(exc)
    account = ctx.store.account(account_id)
    return {"account": _account_view(account) if account else None, "info": info}


# ---- OAuth 登录 ----

@router.get("/oauth/clients", dependencies=[Depends(require_admin)])
async def oauth_clients():
    return {"clients": [{"key": c.key, "label": c.label, "redirect_uri": c.redirect_uri} for c in OAUTH_CLIENTS.values()]}


@router.post("/oauth/start", dependencies=[Depends(require_admin)])
async def oauth_start(request: Request):
    body = await read_json(request)
    try:
        return ctx_of(request).oauth.start(str(body.get("client") or "platform"), str(body.get("email") or "").strip())
    except ValueError as exc:
        raise ApiError(400, "bad_client", str(exc))


@router.post("/oauth/finish", dependencies=[Depends(require_admin)])
async def oauth_finish(request: Request):
    ctx = ctx_of(request)
    body = await read_json(request)
    target = _relogin_target(ctx, body)
    proxy_ref = target["proxy"] if target else _proxy_ref(ctx, body.get("proxy"))
    try:
        tokens = await ctx.oauth.finish(str(body.get("flow") or ""), str(body.get("callback") or ""),
                                        profile=ctx.pool.profile, proxy=ctx.pool.resolve_proxy(proxy_ref))
    except ValueError as exc:
        raise ApiError(400, "oauth_failed", str(exc))
    except UpstreamError as exc:
        return upstream_response(exc)
    creds = {**tokens, **{k: v for k, v in token_facts(tokens["access_token"]).items() if k != "client_id"}}
    if target:
        return await _relogin(ctx, target, creds)
    return _save_account(ctx, creds, label=str(body.get("label") or ""), proxy_ref=proxy_ref)


# ---- 调用密钥 ----

@router.get("/keys", dependencies=[Depends(require_admin)])
async def keys(request: Request):
    ctx = ctx_of(request)
    return {"keys": ctx.store.keys(), "env_keys": len(ctx.settings.static_api_keys)}


@router.post("/keys", dependencies=[Depends(require_admin)])
async def create_key(request: Request):
    body = await read_json(request)
    name = str(body.get("name") or "").strip() or "未命名"
    row, secret = ctx_of(request).store.create_key(name)
    return {"key": row, "secret": secret}


@router.patch("/keys/{key_id}", dependencies=[Depends(require_admin)])
async def update_key(request: Request, key_id: str):
    ctx = ctx_of(request)
    body = await read_json(request)
    name = str(body["name"]).strip() if "name" in body else None
    enabled = bool(body["enabled"]) if "enabled" in body else None
    if not ctx.store.key(key_id):
        raise ApiError(404, "not_found", "没有这个密钥")
    ctx.store.update_key(key_id, name=name, enabled=enabled)
    return {"key": ctx.store.key(key_id)}


@router.delete("/keys/{key_id}", dependencies=[Depends(require_admin)])
async def delete_key(request: Request, key_id: str):
    if not ctx_of(request).store.delete_key(key_id):
        raise ApiError(404, "not_found", "没有这个密钥")
    return {"ok": True}


# ---- 代理 ----

def _proxy_view(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "url": mask_proxy(row["url"])}


@router.get("/proxies", dependencies=[Depends(require_admin)])
async def proxies(request: Request):
    ctx = ctx_of(request)
    default_ref = ctx.store.setting("default_proxy", "")
    return {
        "proxies": [_proxy_view(p) for p in ctx.store.proxies()],
        "default_proxy": _public_proxy_ref(default_ref),
        "env_proxy": mask_proxy(ctx.settings.default_proxy),
    }


@router.post("/proxies", dependencies=[Depends(require_admin)])
async def add_proxy(request: Request):
    ctx = ctx_of(request)
    body = await read_json(request)
    url = str(body.get("url") or "").strip()
    if not PROXY_URL.match(url):
        raise ApiError(400, "bad_proxy", "代理地址不对，应当像 http://主机:端口 或 socks5://用户:密码@主机:端口")
    row = ctx.store.add_proxy(str(body.get("name") or "").strip() or url.split("@")[-1], url)
    return {"proxy": _proxy_view(row)}


@router.patch("/proxies/{proxy_id}", dependencies=[Depends(require_admin)])
async def update_proxy(request: Request, proxy_id: str):
    ctx = ctx_of(request)
    if not ctx.store.proxy(proxy_id):
        raise ApiError(404, "not_found", "没有这个代理")
    body = await read_json(request)
    values: dict[str, Any] = {}
    if "name" in body:
        values["name"] = str(body["name"] or "")[:60]
    if body.get("url"):
        url = str(body["url"]).strip()
        if not PROXY_URL.match(url):
            raise ApiError(400, "bad_proxy", "代理地址不对")
        values["url"] = url
    ctx.store.update_proxy(proxy_id, values)
    if "url" in values:
        for account in ctx.store.accounts():
            await ctx.pool.drop_client(account["id"])
    return {"proxy": _proxy_view(ctx.store.proxy(proxy_id) or {})}


@router.delete("/proxies/{proxy_id}", dependencies=[Depends(require_admin)])
async def delete_proxy(request: Request, proxy_id: str):
    ctx = ctx_of(request)
    if not ctx.store.delete_proxy(proxy_id):
        raise ApiError(404, "not_found", "没有这个代理")
    for account in ctx.store.accounts():
        await ctx.pool.drop_client(account["id"])
    return {"ok": True}


async def probe(url: str, impersonate: str) -> dict[str, Any]:
    started = time.monotonic()
    try:
        async with AsyncSession(impersonate=impersonate, proxy=url or None, timeout=20) as session:
            resp = await session.get(TRACE_URL)
    except RequestsError as exc:
        return {"ok": False, "error": str(exc)[:200]}
    ms = int((time.monotonic() - started) * 1000)
    if resp.status_code != 200:
        return {"ok": False, "error": "HTTP %d" % resp.status_code, "ms": ms}
    fields = dict(line.split("=", 1) for line in resp.text.splitlines() if "=" in line)
    return {"ok": True, "ip": fields.get("ip", ""), "loc": fields.get("loc", ""), "ms": ms}


@router.post("/proxies/{proxy_id}/test", dependencies=[Depends(require_admin)])
async def test_proxy(request: Request, proxy_id: str):
    ctx = ctx_of(request)
    row = ctx.store.proxy(proxy_id)
    if not row:
        raise ApiError(404, "not_found", "没有这个代理")
    result = await probe(row["url"], ctx.pool.profile.impersonate)
    summary = ("%s · %s · %d ms" % (result.get("loc", ""), result.get("ip", ""), result.get("ms", 0))) if result["ok"] else ("失败：" + result.get("error", ""))
    ctx.store.update_proxy(proxy_id, {"checked_at": now(), "check_result": summary[:200]})
    return result


@router.post("/proxies/test-direct", dependencies=[Depends(require_admin)])
async def test_direct(request: Request):
    """测一下默认出口（不在代理表里的情况，比如环境变量里配的或直连）。"""
    ctx = ctx_of(request)
    return await probe(ctx.pool.resolve_proxy(""), ctx.pool.profile.impersonate)


# ---- 设置 ----

@router.get("/models", dependencies=[Depends(require_admin)])
async def available_models(request: Request):
    return await model_catalog(ctx_of(request))


@router.get("/settings", dependencies=[Depends(require_admin)])
async def settings_view(request: Request):
    ctx = ctx_of(request)
    s = ctx.settings
    return {
        "model_choice": [v for i, v in enumerate(model_choice(ctx)) if i < 2 or v],
        "default_proxy": _public_proxy_ref(ctx.store.setting("default_proxy", "")),
        "env_proxy": mask_proxy(s.default_proxy),
        "impersonate": s.impersonate,
        "timezone": s.timezone,
        "refresh_interval": s.refresh_interval,
        "max_upload_mb": s.max_upload_mb,
        "call_retention_days": s.call_retention_days,
        "allow_remote_images": s.allow_remote_images,
        "version": __version__,
    }


@router.put("/settings", dependencies=[Depends(require_admin)])
async def settings_update(request: Request):
    ctx = ctx_of(request)
    body = await read_json(request)
    if "model_choice" in body:
        ctx.store.set_setting("model_choice", json.dumps(_checked_choice(await model_catalog(ctx), body["model_choice"])))
    if "default_proxy" in body:
        ctx.store.set_setting("default_proxy", _proxy_ref(ctx, body["default_proxy"]))
        for account in ctx.store.accounts():
            await ctx.pool.drop_client(account["id"])
    return await settings_view(request)


# ---- 调用记录和用量 ----

@router.get("/calls", dependencies=[Depends(require_admin)])
async def calls(request: Request, page: int = 1, ok: str = "", key: str = "", account: str = "", endpoint: str = ""):
    ctx = ctx_of(request)
    flag = True if ok == "1" else False if ok == "0" else None
    rows, total = ctx.store.calls(page=max(1, page), size=50, ok=flag, key_id=key, account_id=account, endpoint=endpoint)
    return {"calls": rows, "total": total, "page": max(1, page), "size": 50}


@router.get("/usage", dependencies=[Depends(require_admin)])
async def usage(request: Request, days: int = 14):
    ctx = ctx_of(request)
    days = min(90, max(1, days))
    offset = timezone_info(ctx.settings.timezone)[0]
    t = now()
    day_start = ((t + offset * 60) // 86400) * 86400 - offset * 60
    return {"days": days, "tz_offset": offset, **ctx.store.usage(day_start - (days - 1) * 86400, offset)}
