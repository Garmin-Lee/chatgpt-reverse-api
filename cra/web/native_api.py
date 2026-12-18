"""原生接口：网页版的正常会话（留在账号里、能接着问）、文件、接回回答、配图和来源、删除会话。

会话和文件都属于某一个账号：接着问、取文件、读会话都要带上当初返回的 account。
"""
from __future__ import annotations

import base64
import binascii
import re
from typing import Any
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response, StreamingResponse

from ..protocol.document import IMAGE_HOST, ConversationDocument
from ..protocol.media import sniff_mime
from ..service import ChatOutcome, ChatRequest, run_chat
from ..upstream.errors import UpstreamError
from ..upstream.payload import Attachment, OutgoingMessage
from .common import model_choice
from .common import (
    ApiError,
    Caller,
    CallLog,
    chain_first,
    close_quietly,
    ctx_of,
    read_json,
    require_key,
    sse,
    upstream_response,
    with_heartbeat,
)

router = APIRouter(prefix="/api")
CONVERSATION_ID = re.compile(r"^[A-Za-z0-9-]{8,80}$")
FILE_ID = re.compile(r"^file[-_][A-Za-z0-9]{8,64}$")
SANDBOX_PATH = re.compile(r"^/mnt/data/[^\x00-\x1f\\]{1,300}$")
ACCOUNT_ID = re.compile(r"^acc_[0-9a-f]{12}$")
DOMAIN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
MAX_TEXT = 100_000
MAX_FILES = 10


def _conversation_id(value: str) -> str:
    if not CONVERSATION_ID.match(value or ""):
        raise ApiError(400, "bad_conversation_id", "会话编号不对")
    return value


def _account_id(value: str, required: bool = False) -> str:
    value = (value or "").strip()
    if not value:
        if required:
            raise ApiError(400, "account_required", "要带上会话所在的账号（account）")
        return ""
    if not ACCOUNT_ID.match(value):
        raise ApiError(400, "bad_account", "账号编号不对")
    return value


async def _client_for(request: Request, account_id: str):
    pool = ctx_of(request).pool
    account = pool.pick(account_id)
    return account, await pool.client(account)


# ---- 对话 ----

@router.post("/chat")
async def chat(request: Request, caller: Caller = Depends(require_key)):
    ctx = ctx_of(request)
    body = await read_json(request)
    text = str(body.get("text") or "")
    if len(text) > MAX_TEXT:
        raise ApiError(413, "text_too_long", "文字太长了")
    files = body.get("files") or []
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise ApiError(400, "bad_files", "files 最多 %d 个" % MAX_FILES)
    attachments = []
    for item in files:
        attachment = Attachment.from_dict(item if isinstance(item, dict) else {"file_id": str(item)})
        if not FILE_ID.match(attachment.file_id):
            raise ApiError(400, "bad_files", "文件编号不对：" + attachment.file_id[:80])
        attachments.append(attachment)
    if not text and not attachments:
        raise ApiError(400, "empty", "没有内容")
    conversation_id = str(body.get("conversation_id") or "")
    if conversation_id:
        _conversation_id(conversation_id)
    account_id = _account_id(str(body.get("account") or ""), required=bool(conversation_id or attachments))
    parent = str(body.get("parent_message_id") or "")
    if parent and not CONVERSATION_ID.match(parent):
        raise ApiError(400, "bad_parent", "parent_message_id 不对")
    model, effort = model_choice(ctx, body.get("model"), str(body.get("effort") or ""))
    req = ChatRequest(
        messages=[OutgoingMessage(role="user", text=text, attachments=attachments)],
        model=model,
        fallback_model=body.get("fallback_model"),
        conversation_id=conversation_id,
        parent_message_id=parent,
        account_id=account_id,
        temporary=bool(body.get("temporary")),
        effort=effort,
        reasoning=bool(body.get("reasoning")),
        regenerate=bool(body.get("regenerate")) and bool(conversation_id and parent),
    )
    log = CallLog(request, caller, "api.chat", model=model, stream=True, in_chars=len(text))
    outcome = ChatOutcome()
    events = run_chat(ctx.pool, req, outcome)
    try:
        first = await events.__anext__()
    except StopAsyncIteration:
        first = None
    except UpstreamError as exc:
        log.finish(ok=False, http_status=exc.http_status, error_code=exc.code, account_id=outcome.account_id)
        return upstream_response(exc)

    log.values["model"] = outcome.model or model
    async def produce():
        beat = with_heartbeat(chain_first([first] if first else [], events))
        try:
            async for event in beat:
                if event is None:
                    yield ": keep-alive\n\n"
                    continue
                if event.kind == "text":
                    log.first_output()
                if event.kind == "finish":
                    yield sse("done", event.data)
                else:
                    yield sse(event.kind, event.data)
            log.finish(ok=True, account_id=outcome.account_id, out_chars=outcome.out_chars,
                       conversation_id=outcome.conversation_id)
        except UpstreamError as exc:
            log.finish(ok=False, http_status=exc.http_status, error_code=exc.code, account_id=outcome.account_id,
                       out_chars=outcome.out_chars, conversation_id=outcome.conversation_id)
            yield sse("error", {**exc.as_dict(), "conversation_id": outcome.conversation_id, "account": outcome.account_id})
        finally:
            log.finish(ok=False, http_status=499, error_code="client_closed", account_id=outcome.account_id,
                       out_chars=outcome.out_chars, conversation_id=outcome.conversation_id)
            await close_quietly(beat)
            await close_quietly(events)

    return StreamingResponse(produce(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ---- 会话 ----

@router.get("/conversations/{conversation_id}/turn")
async def conversation_turn(request: Request, conversation_id: str, account: str = "", after: str = "", since: float = 0,
                            caller: Caller = Depends(require_key)):
    """接回一轮回答：after 是提问前会话停在的那条消息（新会话不传），返回 done / pending / none。"""
    _conversation_id(conversation_id)
    account_id = _account_id(account, required=True)
    if after and not CONVERSATION_ID.match(after):
        raise ApiError(400, "bad_after", "after 不对")
    try:
        _, client = await _client_for(request, account_id)
        doc = ConversationDocument(await client.get_conversation(conversation_id))
    except UpstreamError as exc:
        return upstream_response(exc)
    return doc.turn_after(after, since).as_dict()


@router.get("/conversations/{conversation_id}/extras")
async def conversation_extras(request: Request, conversation_id: str, account: str = "", steps: int = 0,
                              caller: Caller = Depends(require_key)):
    """当前这一支上每条回答的配图、引用来源（steps=1 时再带上每一轮的思考和工具步骤）。"""
    _conversation_id(conversation_id)
    account_id = _account_id(account, required=True)
    try:
        _, client = await _client_for(request, account_id)
        doc = ConversationDocument(await client.get_conversation(conversation_id))
    except UpstreamError as exc:
        return upstream_response(exc)
    return {"conversation_id": conversation_id, "title": doc.title, "current_node": doc.current,
            "messages": doc.extras(with_steps=bool(steps))}


@router.delete("/conversations/{conversation_id}")
async def conversation_delete(request: Request, conversation_id: str, account: str = "", caller: Caller = Depends(require_key)):
    _conversation_id(conversation_id)
    account_id = _account_id(account, required=True)
    try:
        _, client = await _client_for(request, account_id)
        await client.hide_conversation(conversation_id)
    except UpstreamError as exc:
        return upstream_response(exc)
    return {"ok": True}


@router.get("/conversations/{conversation_id}/sandbox")
async def conversation_sandbox(request: Request, conversation_id: str, account: str = "", path: str = "", message_id: str = "",
                               caller: Caller = Depends(require_key)):
    """代码解释器生成的文件：path 是回答正文里 sandbox: 后面那一段（/mnt/data/…），
    message_id 是写着这个链接的回答（不传就在会话里找）。"""
    _conversation_id(conversation_id)
    account_id = _account_id(account, required=True)
    if not SANDBOX_PATH.match(path) or "/../" in path or path.endswith("/.."):
        raise ApiError(400, "bad_path", "只能取 /mnt/data 下面的文件")
    if message_id and not CONVERSATION_ID.match(message_id):
        raise ApiError(400, "bad_message_id", "message_id 不对")
    try:
        _, client = await _client_for(request, account_id)
        if not message_id:
            message_id = ConversationDocument(await client.get_conversation(conversation_id)).sandbox_message(path)
            if not message_id:
                raise ApiError(404, "not_found", "会话里没有这个文件")
        data, mime, name = await client.download_sandbox(conversation_id, message_id, unquote(path))
    except UpstreamError as exc:
        return upstream_response(exc)
    name = re.sub(r"[\x00-\x1f\\/\"]", "_", name or unquote(path).rsplit("/", 1)[-1])[:200] or "file"
    return Response(content=data, media_type=mime or "application/octet-stream", headers={
        "Cache-Control": "private, max-age=3600",
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
    })


# ---- 文件 ----

@router.post("/files")
async def upload_file(request: Request, caller: Caller = Depends(require_key)):
    """两种传法：JSON {data: base64, name, mime, account}，或者请求体直接是文件（文件名、账号放在查询参数里）。"""
    ctx = ctx_of(request)
    limit = ctx.settings.max_upload_mb * 1024 * 1024
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type == "application/json":
        body = await read_json(request)
        try:
            data = base64.b64decode(str(body.get("data") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise ApiError(400, "bad_data", "data 应当是 base64")
        name = str(body.get("name") or "")
        mime = str(body.get("mime") or "")
        account_id = _account_id(str(body.get("account") or ""))
    else:
        data = await request.body()
        name = request.query_params.get("name", "")
        mime = content_type if content_type not in ("", "application/octet-stream") else ""
        account_id = _account_id(request.query_params.get("account", ""))
    if not data:
        raise ApiError(400, "empty", "文件是空的")
    if len(data) > limit:
        raise ApiError(413, "too_large", "文件超过 %d MB" % ctx.settings.max_upload_mb)
    mime = mime or sniff_mime(data)
    name = re.sub(r"[\\/\r\n\"]", "_", name)[:120] or "upload." + (mime.split("/")[-1] if "/" in mime else "bin")
    log = CallLog(request, caller, "api.files.upload", in_chars=len(data))
    try:
        account, client = await _client_for(request, account_id)
        info = await client.upload(data, name, mime)
    except UpstreamError as exc:
        log.finish(ok=False, http_status=exc.http_status, error_code=exc.code, account_id=account_id)
        return upstream_response(exc)
    log.finish(ok=True, account_id=account["id"])
    return {**info, "account": account["id"]}


@router.get("/files/{file_id}")
async def download_file(request: Request, file_id: str, account: str = "", conversation_id: str = "",
                        caller: Caller = Depends(require_key)):
    if not FILE_ID.match(file_id):
        raise ApiError(400, "bad_file_id", "文件编号不对")
    if conversation_id:
        _conversation_id(conversation_id)
    account_id = _account_id(account)
    try:
        _, client = await _client_for(request, account_id)
        data, mime = await client.download(file_id, conversation_id)
    except UpstreamError as exc:
        return upstream_response(exc)
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})


# ---- 公开资源代理 ----

@router.get("/assets/image")
async def asset_image(request: Request, url: str = "", account: str = "", caller: Caller = Depends(require_key)):
    """回答配图（images.openai.com）经服务端出口取回。"""
    if not url.startswith(IMAGE_HOST) or len(url) > 3000 or any(c in url for c in "\r\n \\"):
        raise ApiError(400, "bad_url", "只能取 images.openai.com 上的图片")
    try:
        _, client = await _client_for(request, _account_id(account))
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
        _, client = await _client_for(request, _account_id(account))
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
