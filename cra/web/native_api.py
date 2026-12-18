"""几个 OpenAI 没有对应接口的小工具：回答配图和网站小图标的转取、能用的账号。

对话、会话、文件都已经换成 OpenAI 的格式（见 responses_api.py）。0.3.0 以前的 /api/chat、/api/conversations/…、
/api/files 已经删掉。
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from ..protocol.document import IMAGE_HOST
from ..upstream.errors import UpstreamError
from .common import ApiError, Caller, ctx_of, require_key, upstream_response

router = APIRouter(prefix="/api")
ACCOUNT_ID = re.compile(r"^acc_[0-9a-f]{12}$")
DOMAIN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def _account_id(value: str) -> str:
    value = (value or "").strip()
    if value and not ACCOUNT_ID.match(value):
        raise ApiError(400, "bad_account", "账号编号不对")
    return value


async def _client_for(request: Request, account_id: str):
    pool = ctx_of(request).pool
    return await pool.client(pool.pick(account_id))


@router.get("/assets/image")
async def asset_image(request: Request, url: str = "", account: str = "", caller: Caller = Depends(require_key)):
    """回答配图（images.openai.com）经服务端出口取回。"""
    if not url.startswith(IMAGE_HOST) or len(url) > 3000 or any(c in url for c in "\r\n \\"):
        raise ApiError(400, "bad_url", "只能取 images.openai.com 上的图片")
    try:
        client = await _client_for(request, _account_id(account))
        data, mime = await client.fetch_public(url, accept="image/avif,image/webp,image/*;q=0.8")
    except UpstreamError as exc:
        return upstream_response(exc)
    if not mime.startswith("image/"):
        raise ApiError(502, "not_image", "取回来的不是图片")
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/assets/favicon")
async def asset_favicon(request: Request, domain: str = "", account: str = "", caller: Caller = Depends(require_key)):
    """网站的小图标（和网页版一样从 Google 的图标服务取）。"""
    domain = domain.strip().lower()
    if len(domain) > 253 or not DOMAIN.match(domain):
        raise ApiError(400, "bad_domain", "域名不对")
    url = "https://www.google.com/s2/favicons?domain=https://" + quote(domain) + "&sz=32"
    try:
        client = await _client_for(request, _account_id(account))
        data, mime = await client.fetch_public(url, limit=200 * 1024)
    except UpstreamError as exc:
        return upstream_response(exc)
    if not mime.startswith("image/"):
        raise ApiError(404, "no_icon", "没有图标")
    return Response(content=data, media_type=mime, headers={"Cache-Control": "public, max-age=604800"})


@router.get("/accounts")
async def usable_accounts(request: Request, caller: Caller = Depends(require_key)) -> dict[str, Any]:
    """现在能用的账号（不含令牌），调用方想指定账号时用。"""
    pool = ctx_of(request).pool
    return {"accounts": [{"id": a["id"], "label": a["label"], "plan": a["plan"]} for a in pool.usable()]}
