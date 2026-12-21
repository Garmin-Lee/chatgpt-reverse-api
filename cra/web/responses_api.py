"""OpenAI Responses 接口和它周边的几组接口（路径、请求和返回都照 OpenAI 的格式，官方 SDK 能直接用）：

    POST   /v1/responses                              提问（流式 / 非流式 / 后台）
    GET    /v1/responses/{id}                         取回（stream=true&starting_after=n 接着看事件）
    POST   /v1/responses/{id}/cancel                  取消
    DELETE /v1/responses/{id}
    GET    /v1/responses/{id}/input_items
    POST   /v1/responses/input_tokens                 估算输入的 token 数
    POST   /v1/conversations                          会话：新建、取、改 metadata、删除、列出内容
    GET    /v1/conversations/{id}[/items[/{item_id}]]
    POST   /v1/conversations/{id}
    DELETE /v1/conversations/{id}
    POST   /v1/files                                  文件：上传（multipart）、列出、取信息、取内容、删除记录
    GET    /v1/files[/{id}[/content]]
    DELETE /v1/files/{id}
    GET    /v1/containers/{id}[/files[/{file_id}[/content]]]   代码解释器生成的文件

网页版独有的东西：请求里放在 chatgpt 字段（account、conversation_id、parent_message_id、regenerate、fallback_model），
GET 的接口用查询参数 account；返回里放在各处的 chatgpt 字段。会话、文件都属于某一个 ChatGPT 账号，接口自己记着，
不知道的（不是经过这个接口建的）可以用 account 指明，不指明就挨个账号试。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import uuid
from email import policy
from email.parser import BytesParser
from typing import Any, Awaitable, Callable
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..protocol.document import ConversationDocument
from ..protocol.items import (conversation_of_container, container_file_id, container_id, node_of, path_of_container_file,
                              project, user_item)
from ..protocol.media import EXTENSIONS, image_size, sniff_mime
from ..protocol.messages import text_of
from ..protocol.text import estimate_tokens
from ..responses import ResponseRun, base_response, new_response_id, replay
from ..service import INSTANT, ChatRequest
from ..store import now
from ..upstream.errors import UpstreamError
from ..upstream.payload import Attachment, OutgoingMessage
from .common import (ApiError, Caller, CallLog, ctx_of, default_asked, error_response, model_choice, read_json, require_key, sse,
                     upstream_response)
from .openai_api import ROLE_MAP, _image_bytes

router = APIRouter()
RESPONSE_ID = re.compile(r"^resp_[0-9a-f]{16,80}$")
CHATGPT_ID = re.compile(r"^[A-Za-z0-9-]{8,80}$")
LOCAL_CONVERSATION = re.compile(r"^conv_[0-9a-f]{16,64}$")
FILE_ID = re.compile(r"^file[-_][A-Za-z0-9]{8,64}$")
ACCOUNT_ID = re.compile(r"^acc_[0-9a-f]{12}$")
SANDBOX_PATH = re.compile(r"^/mnt/data/[^\x00-\x1f\\]{1,300}$")
UNSUPPORTED_TOOLS = {"function", "custom", "mcp", "computer_use_preview", "computer", "local_shell", "shell", "apply_patch"}
MAX_TEXT = 200_000
MAX_INPUT_FILES = 10


def _not_found(what: str) -> JSONResponse:
    return error_response(404, "not_found", "没有这个" + what)


def _file_url(request: Request) -> Callable[[str], str]:
    base = str(request.base_url).rstrip("/")
    return lambda fid: base + "/v1/files/" + fid + "/content"


def _account(value: Any) -> str:
    value = str(value or "").strip()
    if value and not ACCOUNT_ID.match(value):
        raise ApiError(400, "bad_account", "账号编号不对")
    return value


def _list_page(items: list[dict[str, Any]], *, limit: Any, order: str, after: str, default_order: str = "desc") -> dict[str, Any]:
    try:
        size = max(1, min(100, int(limit or 20)))
    except (TypeError, ValueError):
        size = 20
    order = order if order in ("asc", "desc") else default_order
    seq = list(items) if order == "asc" else list(reversed(items))
    if after:
        ids = [i.get("id") for i in seq]
        seq = seq[ids.index(after) + 1:] if after in ids else []
    page = seq[:size]
    return {"object": "list", "data": page, "first_id": page[0]["id"] if page else None,
            "last_id": page[-1]["id"] if page else None, "has_more": len(seq) > size}


async def _locate(request: Request, hint: str, probe: Callable[[Any], Awaitable[Any]], *, missing: str) -> tuple[str, Any]:
    """在哪个账号上：先用指明的账号，没有就挨个可用的账号试。返回 (账号编号, probe 的结果)。"""
    pool = ctx_of(request).pool
    if hint:
        client = await pool.client(pool.pick(hint))
        return hint, await probe(client)
    for account in pool.usable():
        try:
            return account["id"], await probe(await pool.client(account))
        except UpstreamError as exc:
            if exc.code not in ("gone", "not_found", "forbidden", "bad_request", "file_not_found"):
                raise
    raise UpstreamError("gone", missing)


# ---- 输入 ----

class ParsedInput:
    def __init__(self) -> None:
        self.messages: list[OutgoingMessage] = []
        self.items: list[dict[str, Any]] = []
        self.chars = 0
        self.accounts: set[str] = set()


async def parse_input(request: Request, caller: Caller, body: dict[str, Any], prefix: list[Any] | None = None) -> ParsedInput:
    ctx = ctx_of(request)
    limit = ctx.settings.max_upload_mb * 1024 * 1024
    out = ParsedInput()
    raw = body.get("input")
    if isinstance(raw, str):
        raw = [{"type": "message", "role": "user", "content": raw}]
    elif raw is None:
        raw = []
    elif not isinstance(raw, list):
        raise ApiError(400, "bad_input", "input 应当是字符串或数组")
    raw = list(prefix or []) + raw
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        out.messages.append(OutgoingMessage(role="system", text=instructions))
        out.chars += len(instructions)
    files = 0
    for entry in raw:
        if isinstance(entry, str):
            entry = {"type": "message", "role": "user", "content": entry}
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type") or "message"
        if kind == "function_call_output":
            text = "（工具返回的结果）\n" + str(entry.get("output") or "")
            out.messages.append(OutgoingMessage(role="user", text=text))
            out.items.append({"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "user", "status": "completed",
                              "content": [{"type": "input_text", "text": text}]})
            out.chars += len(text)
            continue
        if kind != "message":
            continue   # reasoning、item_reference、上一轮的工具调用：网页版那边会话里本来就有，跳过
        role = ROLE_MAP.get(str(entry.get("role") or "user"), "user")
        content = entry.get("content")
        parts = [{"type": "input_text", "text": content}] if isinstance(content, str) else content if isinstance(content, list) else []
        texts: list[str] = []
        message = OutgoingMessage(role=role)
        stored: list[dict[str, Any]] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype in ("input_text", "output_text", "text", "summary_text"):
                text = str(part.get("text") or "")
                texts.append(text)
                stored.append({"type": "input_text" if role != "assistant" else "output_text", "text": text})
            elif ptype in ("input_image", "input_file"):
                files += 1
                if files > MAX_INPUT_FILES:
                    raise ApiError(400, "too_many_files", "一次最多 %d 个文件" % MAX_INPUT_FILES)
                stored.append(await _attach(request, caller, message, part, out, limit))
        text = "\n".join(t for t in texts if t)
        message.text = text
        out.chars += len(text)
        if text or message.attachments or message.uploads or message.refs:
            out.messages.append(message)
            out.items.append({"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": role if role != "system" else "developer",
                              "status": "completed", "content": stored})
    if out.chars > MAX_TEXT:
        raise ApiError(413, "text_too_long", "文字太长了")
    if not any(m.role != "system" for m in out.messages):
        raise ApiError(400, "empty", "input 里没有内容")
    return out


def _file_hint(ext: Any, ptype: Any) -> dict[str, Any] | None:
    """input_image / input_file 上的 chatgpt 扩展 {mime, width, height, size, name}：图片要有宽高才算数。"""
    if not isinstance(ext, dict) or not isinstance(ext.get("mime"), str) or "/" not in ext["mime"]:
        return None
    try:
        width, height, size = int(ext.get("width") or 0), int(ext.get("height") or 0), int(ext.get("size") or 0)
    except (TypeError, ValueError):
        return None
    image = ptype == "input_image" or ext["mime"].startswith("image/")
    if image and (width <= 0 or height <= 0 or width > 20000 or height > 20000):
        return None
    name = str(ext.get("name") or "file")[:120] or "file"
    return {"name": name, "mime": ext["mime"][:100], "size": max(0, size), "width": width if image else 0,
            "height": height if image else 0}


async def _attach(request: Request, caller: Caller, message: OutgoingMessage, part: dict[str, Any], out: ParsedInput,
                  limit: int) -> dict[str, Any]:
    ctx = ctx_of(request)
    ptype = part.get("type")
    file_id = str(part.get("file_id") or "")
    if file_id:
        if not FILE_ID.match(file_id):
            raise ApiError(400, "bad_file_id", "文件编号不对：" + file_id[:80])
        row = ctx.store.file(file_id)
        hint = _file_hint(part.get("chatgpt"), ptype)
        if row and row["key_id"] == caller.key_id and (row["width"] or not row["mime"].startswith("image/")):
            message.attachments.append(Attachment(file_id=file_id, name=row["filename"] or "file", mime=row["mime"],
                                                  size=row["bytes"], width=row["width"], height=row["height"]))
            if row["account_id"]:
                out.accounts.add(row["account_id"])
        elif hint:
            # 调用方自己知道尺寸和类型（以前传过的文件）：直接用，不用为了量尺寸再下载一次
            message.attachments.append(Attachment(file_id=file_id, **hint))
            if row and row["key_id"] == caller.key_id and row["account_id"]:
                out.accounts.add(row["account_id"])
        else:
            if row and row["key_id"] == caller.key_id and row["account_id"]:
                out.accounts.add(row["account_id"])
            message.refs.append(file_id)
        if ptype == "input_image":
            return {"type": "input_image", "file_id": file_id, "image_url": None, "detail": part.get("detail") or "auto"}
        return {"type": "input_file", "file_id": file_id, "filename": str(part.get("filename") or "")}
    if ptype == "input_image":
        url = part.get("image_url")
        url = url.get("url") if isinstance(url, dict) else url
        data, mime = await _image_bytes(str(url or ""), ctx.settings.allow_remote_images, limit)
        name = "image_%d.%s" % (len(message.uploads) + 1, EXTENSIONS.get(mime, "png"))
        message.uploads.append((data, name, mime))
        return {"type": "input_image", "file_id": None, "image_url": None if str(url).startswith("data:") else url,
                "detail": part.get("detail") or "auto"}
    filename = str(part.get("filename") or "file")[:120]
    if part.get("file_data"):
        raw = str(part["file_data"])
        mime = ""
        if raw.startswith("data:"):
            header, _, raw = raw.partition(",")
            mime = header[5:].split(";")[0]
        try:
            data = base64.b64decode(raw, validate=False)
        except (binascii.Error, ValueError):
            raise ApiError(400, "bad_file", "file_data 应当是 base64")
    elif part.get("file_url"):
        data, mime = await _image_bytes(str(part["file_url"]), ctx.settings.allow_remote_images, limit)
    else:
        raise ApiError(400, "bad_file", "input_file 要有 file_id、file_data 或 file_url")
    if not data or len(data) > limit:
        raise ApiError(413, "too_large", "文件是空的或太大")
    message.uploads.append((data, re.sub(r"[\\/\r\n\"]", "_", filename), mime or sniff_mime(data)))
    return {"type": "input_file", "file_id": None, "filename": filename}


# ---- Responses ----

@router.post("/v1/responses/input_tokens")
async def input_tokens(request: Request, caller: Caller = Depends(require_key)):
    body = await read_json(request)
    text = json.dumps(body.get("input"), ensure_ascii=False) + str(body.get("instructions") or "")
    return {"object": "response.input_tokens", "input_tokens": estimate_tokens(text)}


@router.post("/v1/responses/compact")
async def compact(request: Request, caller: Caller = Depends(require_key)):
    raise ApiError(400, "unsupported", "网页版没有压缩上下文的功能")


@router.post("/v1/responses")
async def create_response(request: Request, caller: Caller = Depends(require_key)):
    ctx = ctx_of(request)
    body = await read_json(request)
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and tool.get("type") in UNSUPPORTED_TOOLS:
            raise ApiError(400, "unsupported_tool", "不支持 %s 工具：网页版只用它自己的工具（联网搜索、代码解释器、生成图片），"
                           "不能调用你这边的函数" % tool.get("type"))
    store_flag = body.get("store") is not False
    background = body.get("background") is True
    stream = body.get("stream") is True
    if background and not store_flag:
        raise ApiError(400, "bad_request", "后台模式要 store=true")
    ext = body.get("chatgpt") if isinstance(body.get("chatgpt"), dict) else {}
    reasoning = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else {}
    model, effort, tier = model_choice(ctx, body.get("model"), str(reasoning.get("effort") or body.get("reasoning_effort") or ""),
                                       body.get("service_tier"))

    # 接着哪里问：previous_response_id / conversation / chatgpt.conversation_id（不经过这个接口建的网页版会话）
    hint = _account(ext.get("account"))
    conversation_id, parent, account = "", "", ""
    conversation_record, prefix = "", []
    previous = str(body.get("previous_response_id") or "")
    conversation = body.get("conversation")
    conversation = str(conversation.get("id") if isinstance(conversation, dict) else conversation or "")
    if previous and conversation:
        raise ApiError(400, "bad_request", "previous_response_id 和 conversation 只能用一个")
    if previous:
        row = ctx.responses.row(caller.key_id, previous)
        if not row:
            raise ApiError(404, "not_found", "没有这个回答：" + previous[:80])
        if not row["conversation_id"]:
            raise ApiError(400, "bad_request", "上一个回答还没有开始（或者是 store=false 的），不能接着问")
        conversation_id, account = row["conversation_id"], row["account_id"]
        parent = row["message_id"] or json.loads(row["data"]).get("chatgpt", {}).get("message_id", "")
    elif conversation:
        crow = await _conversation_row(request, caller, conversation, hint)
        if not crow:
            raise ApiError(404, "not_found", "没有这个会话：" + conversation[:80])
        if crow["chatgpt_id"]:
            conversation_id, account = crow["chatgpt_id"], crow["account_id"]
        else:
            prefix = json.loads(crow["pending"] or "[]")
        if crow["id"] != crow["chatgpt_id"]:
            conversation_record = crow["id"]
    elif ext.get("conversation_id"):
        conversation_id = str(ext["conversation_id"])
        if not CHATGPT_ID.match(conversation_id):
            raise ApiError(400, "bad_conversation_id", "会话编号不对")
        parent = str(ext.get("parent_message_id") or "")
        if parent and not CHATGPT_ID.match(parent):
            raise ApiError(400, "bad_parent", "parent_message_id 不对")
        row = ctx.store.conversation(conversation_id)
        account = (row or {}).get("account_id") or hint
        if not account:
            raise ApiError(400, "account_required", "接着问不是经过这个接口建的会话时，要在 chatgpt.account 里写明账号")
    if not store_flag and conversation_id:
        raise ApiError(400, "bad_request", "store=false 用的是临时会话，不能接着问")
    regenerate = bool(ext.get("regenerate"))
    if regenerate and not (conversation_id and parent):
        raise ApiError(400, "bad_request", "重新回答要指明要重答的那个回答（previous_response_id）")
    parsed = await parse_input(request, caller, body, prefix)
    if len(parsed.accounts) > 1:
        raise ApiError(400, "bad_request", "这几个文件不在同一个账号上")
    if parsed.accounts:
        owner = next(iter(parsed.accounts))
        if account and owner != account:
            raise ApiError(400, "bad_request", "文件和会话不在同一个账号上")
        account = account or owner
    account = account or hint

    rid = new_response_id()
    response = base_response(rid, body, model=model, effort=effort, store=store_flag, background=background,
                             conversation=conversation_record)
    req = ChatRequest(messages=parsed.messages, model=model, fallback_model=ext.get("fallback_model") or body.get("fallback_model") or INSTANT,
                      conversation_id=conversation_id, parent_message_id=parent, account_id=account, temporary=not store_flag,
                      effort=effort, service_tier=tier, reasoning=True, regenerate=regenerate, snapshots=True,
                      **default_asked(body.get("model"), str(reasoning.get("effort") or body.get("reasoning_effort") or ""),
                                      body.get("service_tier")))
    log = CallLog(request, caller, "responses", model=model, stream=stream, in_chars=parsed.chars)
    run = ResponseRun(response=response, key_id=caller.key_id, store=store_flag, background=background, request=req,
                      in_chars=estimate_tokens("".join(m.text for m in parsed.messages)), file_url=_file_url(request),
                      input_items=parsed.items, conversation_record=conversation_record, finish_log=log.finish)
    ctx.responses.start(run)
    if background:
        if stream:
            return _stream(run, -1, keep=True)
        return JSONResponse(run.snapshot())
    try:
        await asyncio.shield(run.started)
    except UpstreamError as exc:
        return upstream_response(exc)
    except asyncio.CancelledError:
        if not store_flag and run.task:
            run.task.cancel()
        raise
    if stream:
        return _stream(run, -1, keep=store_flag)
    try:
        await asyncio.shield(run.task)
    except asyncio.CancelledError:
        if not store_flag and run.task and not run.task.done():
            run.task.cancel()
        raise
    return JSONResponse(run.snapshot())


def _stream(run: ResponseRun, after: int, *, keep: bool) -> StreamingResponse:
    async def produce():
        try:
            async for event in run.follow(after):
                if event is None:
                    yield ": keep-alive\n\n"
                    continue
                yield sse(event["type"], event)
        finally:
            if not keep and not run.finished and run.task:
                run.task.cancel()   # store=false：调用方走了就不用再收了
    return StreamingResponse(produce(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _response_row(request: Request, caller: Caller, response_id: str) -> dict[str, Any] | None:
    if not RESPONSE_ID.match(response_id):
        return None
    return ctx_of(request).responses.row(caller.key_id, response_id)


@router.get("/v1/responses/{response_id}")
async def get_response(request: Request, response_id: str, stream: bool = False, starting_after: int = -1,
                       caller: Caller = Depends(require_key)):
    row = _response_row(request, caller, response_id)
    if not row:
        return _not_found("回答")
    manager = ctx_of(request).responses
    run = manager.runs.get(response_id)
    if stream:
        if run and not run.finished:
            return _stream(run, starting_after, keep=True)
        events = [e for e in replay(await manager.current(row, _file_url(request))) if e["sequence_number"] > starting_after]

        async def produce():
            for event in events:
                yield sse(event["type"], event)
        return StreamingResponse(produce(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
    return JSONResponse(await manager.current(row, _file_url(request)))


@router.post("/v1/responses/{response_id}/cancel")
async def cancel_response(request: Request, response_id: str, caller: Caller = Depends(require_key)):
    row = _response_row(request, caller, response_id)
    if not row:
        return _not_found("回答")
    return JSONResponse(await ctx_of(request).responses.cancel(row))


@router.delete("/v1/responses/{response_id}")
async def delete_response(request: Request, response_id: str, caller: Caller = Depends(require_key)):
    row = _response_row(request, caller, response_id)
    if not row:
        return _not_found("回答")
    await ctx_of(request).responses.delete(row)
    return {"id": response_id, "object": "response", "deleted": True}


@router.get("/v1/responses/{response_id}/input_items")
async def response_input_items(request: Request, response_id: str, limit: int = 20, order: str = "desc", after: str = "",
                               caller: Caller = Depends(require_key)):
    row = _response_row(request, caller, response_id)
    if not row:
        return _not_found("回答")
    return _list_page(json.loads(row["input"] or "[]"), limit=limit, order=order, after=after)


# ---- 会话 ----

def _conversation_object(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "object": "conversation", "created_at": row["created_at"],
            "metadata": json.loads(row["metadata"] or "{}"),
            "chatgpt": {"conversation_id": row["chatgpt_id"], "account": row["account_id"]}}


async def _conversation_row(request: Request, caller: Caller, conversation: str, hint: str = "") -> dict[str, Any] | None:
    """会话记录；不是经过这个接口建的网页版会话，确认在哪个账号上以后记下来。"""
    store = ctx_of(request).store
    row = store.conversation(conversation)
    if row:
        return row if row["key_id"] == caller.key_id and not row["deleted_at"] else None
    if LOCAL_CONVERSATION.match(conversation) or not CHATGPT_ID.match(conversation):
        return None

    async def probe(client: Any) -> dict[str, Any]:
        return await client.get_conversation(conversation)
    try:
        account, doc = await _locate(request, hint, probe, missing="网页版上找不到这个会话")
    except UpstreamError:
        return None
    row = {"id": conversation, "key_id": caller.key_id, "chatgpt_id": conversation, "account_id": account,
           "created_at": int(float(doc.get("create_time") or now()) if isinstance(doc, dict) else now()),
           "metadata": "{}", "pending": "[]", "deleted_at": 0}
    store.save_conversation(row)
    return row


@router.post("/v1/conversations")
async def create_conversation(request: Request, caller: Caller = Depends(require_key)):
    body = await read_json(request)
    items = body.get("items") or []
    if not isinstance(items, list) or len(items) > 20:
        raise ApiError(400, "bad_items", "items 应当是数组，最多 20 项")
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    row = {"id": "conv_" + uuid.uuid4().hex + uuid.uuid4().hex[:16], "key_id": caller.key_id, "chatgpt_id": "", "account_id": "",
           "created_at": now(), "metadata": json.dumps({str(k)[:64]: str(v)[:512] for k, v in list(metadata.items())[:16]},
                                                       ensure_ascii=False),
           "pending": json.dumps(items, ensure_ascii=False), "deleted_at": 0}
    ctx_of(request).store.save_conversation(row)
    return _conversation_object(row)


@router.get("/v1/conversations/{conversation}")
async def get_conversation(request: Request, conversation: str, account: str = "", caller: Caller = Depends(require_key)):
    row = await _conversation_row(request, caller, conversation, _account(account))
    return _conversation_object(row) if row else _not_found("会话")


@router.post("/v1/conversations/{conversation}")
async def update_conversation(request: Request, conversation: str, caller: Caller = Depends(require_key)):
    body = await read_json(request)
    row = await _conversation_row(request, caller, conversation, _account(request.query_params.get("account")))
    if not row:
        return _not_found("会话")
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    row["metadata"] = json.dumps({str(k)[:64]: str(v)[:512] for k, v in list(metadata.items())[:16]}, ensure_ascii=False)
    ctx_of(request).store.save_conversation(row)
    return _conversation_object(row)


@router.delete("/v1/conversations/{conversation}")
async def delete_conversation(request: Request, conversation: str, account: str = "", caller: Caller = Depends(require_key)):
    """删除会话：网页版上那段会话也删掉（和网页上删除一样，设成不可见）。"""
    ctx = ctx_of(request)
    row = await _conversation_row(request, caller, conversation, _account(account))
    if not row:
        return _not_found("会话")
    if row["chatgpt_id"] and row["account_id"]:
        try:
            client = await ctx.pool.client(ctx.pool.pick(row["account_id"]))
            await client.hide_conversation(row["chatgpt_id"])
        except UpstreamError as exc:
            if exc.code not in ("gone", "not_found"):
                return upstream_response(exc)
    ctx.store.save_conversation({**row, "deleted_at": now()})
    return {"id": row["id"], "object": "conversation.deleted", "deleted": True}


async def _document(request: Request, row: dict[str, Any]) -> ConversationDocument:
    pool = ctx_of(request).pool
    client = await pool.client(pool.pick(row["account_id"]))
    return ConversationDocument(await client.get_conversation(row["chatgpt_id"]))


def _conversation_items(doc: ConversationDocument, conversation_id: str, file_url: Callable[[str], str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    turns = doc.turns()
    for index, (question, nodes) in enumerate(turns):
        user = user_item(doc.message(question))
        if user:
            items.append(user)
        last = index == len(turns) - 1
        final = not last or doc.turn_for_question(question).state == "done"
        items += project([doc.message(n) for n in nodes], conversation_id=conversation_id, final=final, file_url=file_url).items
    return items


@router.get("/v1/conversations/{conversation}/items")
async def conversation_items(request: Request, conversation: str, limit: int = 20, order: str = "desc", after: str = "",
                             account: str = "", caller: Caller = Depends(require_key)):
    row = await _conversation_row(request, caller, conversation, _account(account))
    if not row:
        return _not_found("会话")
    if not row["chatgpt_id"]:
        pending = [i for i in json.loads(row["pending"] or "[]") if isinstance(i, dict)]
        return _list_page(pending, limit=limit, order=order, after=after)
    try:
        doc = await _document(request, row)
    except UpstreamError as exc:
        return upstream_response(exc)
    page = _list_page(_conversation_items(doc, row["chatgpt_id"], _file_url(request)), limit=limit, order=order, after=after)
    page["chatgpt"] = {"title": doc.title, "current_node": doc.current}
    return page


@router.get("/v1/conversations/{conversation}/items/{item}")
async def conversation_item(request: Request, conversation: str, item: str, account: str = "",
                            caller: Caller = Depends(require_key)):
    row = await _conversation_row(request, caller, conversation, _account(account))
    if not row or not row["chatgpt_id"]:
        return _not_found("会话")
    try:
        doc = await _document(request, row)
    except UpstreamError as exc:
        return upstream_response(exc)
    for entry in _conversation_items(doc, row["chatgpt_id"], _file_url(request)):
        if entry["id"] == item:
            return entry
    return _not_found("内容")


@router.post("/v1/conversations/{conversation}/items")
async def add_conversation_items(request: Request, conversation: str, caller: Caller = Depends(require_key)):
    raise ApiError(400, "unsupported", "网页版不能只往会话里加内容而不让它回答：请用 POST /v1/responses 带上 conversation")


@router.delete("/v1/conversations/{conversation}/items/{item}")
async def delete_conversation_item(request: Request, conversation: str, item: str, caller: Caller = Depends(require_key)):
    raise ApiError(400, "unsupported", "网页版不能删除会话里的某一条，只能删除整段会话")


# ---- 文件 ----

def _file_object(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "object": "file", "bytes": row["bytes"], "created_at": row["created_at"], "filename": row["filename"],
            "purpose": row["purpose"] or "user_data", "status": "processed", "expires_at": None, "status_details": None,
            "chatgpt": {"account": row["account_id"], "mime": row["mime"], "width": row["width"], "height": row["height"]}}


def _multipart(content_type: str, body: bytes) -> dict[str, tuple[bytes, str, str]]:
    message = BytesParser(policy=policy.HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
    if not message.is_multipart():
        raise ApiError(400, "bad_multipart", "要用 multipart/form-data 上传")
    fields: dict[str, tuple[bytes, str, str]] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename() or ""
        filename = filename.encode("utf-8", "surrogateescape").decode("utf-8", "replace") if filename else ""
        fields[str(name)] = (part.get_payload(decode=True) or b"", filename, part.get_content_type())
    return fields


@router.post("/v1/files")
async def upload_file(request: Request, caller: Caller = Depends(require_key)):
    ctx = ctx_of(request)
    limit = ctx.settings.max_upload_mb * 1024 * 1024
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise ApiError(400, "bad_multipart", "要用 multipart/form-data 上传（字段 file、purpose）")
    body = await request.body()
    if len(body) > limit + 65536:
        raise ApiError(413, "too_large", "文件超过 %d MB" % ctx.settings.max_upload_mb)
    fields = _multipart(content_type, body)
    if "file" not in fields:
        raise ApiError(400, "bad_multipart", "缺少 file 字段")
    data, filename, part_type = fields["file"]
    if not data:
        raise ApiError(400, "empty", "文件是空的")
    if len(data) > limit:
        raise ApiError(413, "too_large", "文件超过 %d MB" % ctx.settings.max_upload_mb)
    purpose = (fields.get("purpose") or (b"user_data", "", ""))[0].decode("utf-8", "replace").strip()[:40] or "user_data"
    hint = _account(request.query_params.get("account") or (fields.get("account") or (b"", "", ""))[0].decode("utf-8", "replace"))
    mime = part_type if part_type not in ("", "application/octet-stream", "text/plain") else ""
    mime = mime or sniff_mime(data)
    name = re.sub(r"[\\/\r\n\"]", "_", filename)[:120] or "upload." + (mime.split("/")[-1] if "/" in mime else "bin")
    log = CallLog(request, caller, "files.upload", in_chars=len(data))
    try:
        account = ctx.pool.pick(hint)
        client = await ctx.pool.client(account)
        info = await client.upload(data, name, mime)
    except UpstreamError as exc:
        log.finish(ok=False, http_status=exc.http_status, error_code=exc.code, account_id=hint)
        return upstream_response(exc)
    log.finish(ok=True, account_id=account["id"])
    row = {"id": info["file_id"], "key_id": caller.key_id, "account_id": account["id"], "filename": name, "purpose": purpose,
           "mime": info.get("mime") or mime, "bytes": int(info.get("size") or len(data)), "width": int(info.get("width") or 0),
           "height": int(info.get("height") or 0), "created_at": now()}
    ctx.store.save_file(row)
    return _file_object(row)


@router.get("/v1/files")
async def list_files(request: Request, purpose: str = "", limit: int = 100, order: str = "desc", after: str = "",
                     caller: Caller = Depends(require_key)):
    rows = ctx_of(request).store.files(caller.key_id, purpose=purpose, limit=max(1, min(10000, limit)) + 1,
                                       after=after, order="asc" if order == "asc" else "desc")
    page = rows[:max(1, min(10000, limit))]
    data = [_file_object(r) for r in page]
    return {"object": "list", "data": data, "first_id": data[0]["id"] if data else None,
            "last_id": data[-1]["id"] if data else None, "has_more": len(rows) > len(page)}


def _own_file(request: Request, caller: Caller, file_id: str) -> dict[str, Any] | None:
    if not FILE_ID.match(file_id):
        raise ApiError(400, "bad_file_id", "文件编号不对")
    row = ctx_of(request).store.file(file_id)
    return row if row and row["key_id"] == caller.key_id else None


@router.get("/v1/files/{file_id}")
async def get_file(request: Request, file_id: str, caller: Caller = Depends(require_key)):
    row = _own_file(request, caller, file_id)
    return _file_object(row) if row else _not_found("文件")


@router.get("/v1/files/{file_id}/content")
async def file_content(request: Request, file_id: str, account: str = "", caller: Caller = Depends(require_key)):
    ctx = ctx_of(request)
    row = _own_file(request, caller, file_id)
    hint = (row or {}).get("account_id") or _account(account)

    async def probe(client: Any) -> tuple[bytes, str]:
        return await client.download(file_id)
    try:
        owner, (data, mime) = await _locate(request, hint, probe, missing="文件已经不在了")
    except UpstreamError as exc:
        return upstream_response(exc)
    if not row:
        width, height = image_size(data) if mime.startswith("image/") else (0, 0)
        ctx.store.save_file({"id": file_id, "key_id": caller.key_id, "account_id": owner, "filename": file_id, "purpose": "user_data",
                             "mime": mime, "bytes": len(data), "width": width, "height": height, "created_at": now()})
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})


@router.delete("/v1/files/{file_id}")
async def delete_file(request: Request, file_id: str, caller: Caller = Depends(require_key)):
    """只删掉接口这边的记录（网页版没有删除上传文件的接口）。"""
    row = _own_file(request, caller, file_id)
    if not row:
        return _not_found("文件")
    ctx_of(request).store.delete_file(file_id)
    return {"id": file_id, "object": "file", "deleted": True}


# ---- 代码解释器生成的文件：容器 = 网页版的一段会话，文件 = 回答里 sandbox:/mnt/data/… 的链接 ----

async def _container_row(request: Request, caller: Caller, cid: str, account: str) -> dict[str, Any] | None:
    conversation = conversation_of_container(cid)
    if not conversation:
        return None
    row = ctx_of(request).store.conversation_for(conversation, caller.key_id)
    return row or await _conversation_row(request, caller, conversation, _account(account))


def _container_file(cid: str, path: str, created: int) -> dict[str, Any]:
    return {"id": container_file_id(path), "object": "container.file", "bytes": None, "container_id": cid, "created_at": created,
            "path": unquote(path), "source": "assistant"}


@router.get("/v1/containers/{cid}")
async def get_container(request: Request, cid: str, account: str = "", caller: Caller = Depends(require_key)):
    row = await _container_row(request, caller, cid, account)
    if not row:
        return _not_found("容器")
    return {"id": cid, "object": "container", "name": "chatgpt-sandbox", "created_at": row["created_at"], "status": "running",
            "chatgpt": {"conversation_id": row["chatgpt_id"]}}


@router.get("/v1/containers/{cid}/files")
async def list_container_files(request: Request, cid: str, account: str = "", limit: int = 20, order: str = "desc",
                               after: str = "", caller: Caller = Depends(require_key)):
    row = await _container_row(request, caller, cid, account)
    if not row:
        return _not_found("容器")
    try:
        doc = await _document(request, row)
    except UpstreamError as exc:
        return upstream_response(exc)
    paths: list[str] = []
    for node in doc.branch():
        for match in re.finditer(r"sandbox:(/mnt/data/[^\s)\"'<>\]]+)", text_of(doc.message(node))):
            if match.group(1) not in paths:
                paths.append(match.group(1))
    return _list_page([_container_file(cid, p, row["created_at"]) for p in paths], limit=limit, order=order, after=after)


@router.get("/v1/containers/{cid}/files/{fid}")
async def get_container_file(request: Request, cid: str, fid: str, account: str = "", caller: Caller = Depends(require_key)):
    row = await _container_row(request, caller, cid, account)
    path = path_of_container_file(fid)
    if not row or not SANDBOX_PATH.match(path):
        return _not_found("文件")
    return _container_file(cid, path, row["created_at"])


@router.get("/v1/containers/{cid}/files/{fid}/content")
async def container_file_content(request: Request, cid: str, fid: str, account: str = "", message_id: str = "",
                                 caller: Caller = Depends(require_key)):
    """message_id 是写着这个链接的回答（网页版消息编号或 msg_ 开头的输出项编号；不传就在会话里找）。"""
    path = path_of_container_file(fid)
    if not SANDBOX_PATH.match(path) or "/../" in path or path.endswith("/.."):
        raise ApiError(400, "bad_path", "只能取 /mnt/data 下面的文件")
    message_id = node_of(message_id)
    if message_id and not CHATGPT_ID.match(message_id):
        raise ApiError(400, "bad_message_id", "message_id 不对")
    row = await _container_row(request, caller, cid, account)
    if not row:
        return _not_found("容器")
    ctx = ctx_of(request)
    try:
        client = await ctx.pool.client(ctx.pool.pick(row["account_id"]))
        if not message_id:
            message_id = ConversationDocument(await client.get_conversation(row["chatgpt_id"])).sandbox_message(path)
            if not message_id:
                raise ApiError(404, "not_found", "会话里没有这个文件")
        data, mime, name = await client.download_sandbox(row["chatgpt_id"], message_id, unquote(path))
    except UpstreamError as exc:
        return upstream_response(exc)
    name = re.sub(r"[\x00-\x1f\\/\"]", "_", name or unquote(path).rsplit("/", 1)[-1])[:200] or "file"
    return Response(content=data, media_type=mime or "application/octet-stream", headers={
        "Cache-Control": "private, max-age=3600",
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
    })
