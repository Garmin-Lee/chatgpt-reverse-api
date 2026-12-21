"""OpenAI 兼容接口：POST /v1/chat/completions、GET /v1/models。

默认用网页版的临时会话（不留在账号的聊天记录里），每次把 messages 全部发过去。
请求里写 "store": true 则用正常会话（会留在账号里）。
"""
from __future__ import annotations

import base64
import binascii
import time
import uuid
from typing import Any

from curl_cffi.requests import AsyncSession, RequestsError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..protocol.media import EXTENSIONS, sniff_mime
from ..protocol.text import estimate_tokens
from ..service import ASTRA, INSTANT, SOL, ChatOutcome, ChatRequest, run_chat
from ..upstream.errors import UpstreamError
from ..upstream.payload import OutgoingMessage
from .common import (ApiError, Caller, CallLog, chain_first, close_quietly, ctx_of, error_body, read_json, require_key, sse,
                     default_asked, model_catalog, model_choice, upstream_response, with_heartbeat)

router = APIRouter()
ROLE_MAP = {"system": "system", "developer": "system", "user": "user", "assistant": "assistant", "tool": "user", "function": "user"}


async def _image_bytes(url: str, allow_remote: bool, limit: int) -> tuple[bytes, str]:
    if url.startswith("data:"):
        header, _, encoded = url.partition(",")
        if ";base64" not in header:
            raise ApiError(400, "bad_image", "图片的 data URL 要用 base64")
        try:
            data = base64.b64decode(encoded, validate=False)
        except (binascii.Error, ValueError):
            raise ApiError(400, "bad_image", "图片的 base64 解不开")
        mime = header[5:].split(";")[0] or sniff_mime(data)
    elif url.startswith(("http://", "https://")) and allow_remote:
        try:
            async with AsyncSession(impersonate="chrome", timeout=30) as session:
                resp = await session.get(url)
        except RequestsError as exc:
            raise ApiError(400, "bad_image", "取图片失败：" + str(exc)[:200])
        if resp.status_code != 200:
            raise ApiError(400, "bad_image", "取图片失败：HTTP %d" % resp.status_code)
        data = bytes(resp.content or b"")
        mime = sniff_mime(data)
    else:
        raise ApiError(400, "bad_image", "图片只支持 data URL（base64）" + ("" if allow_remote else "；要用网址请设置 CRA_ALLOW_REMOTE_IMAGES=1"))
    if not data or len(data) > limit:
        raise ApiError(413, "image_too_large", "图片是空的或太大")
    return data, mime


async def convert_messages(raw: Any, *, allow_remote: bool, limit: int) -> tuple[list[OutgoingMessage], int]:
    if not isinstance(raw, list) or not raw:
        raise ApiError(400, "bad_messages", "messages 必须是非空数组")
    out: list[OutgoingMessage] = []
    chars = 0
    for item in raw:
        if not isinstance(item, dict):
            raise ApiError(400, "bad_messages", "messages 里每一项都应当是对象")
        role = ROLE_MAP.get(str(item.get("role") or "user"), "user")
        content = item.get("content")
        texts: list[str] = []
        uploads: list[tuple[bytes, str, str]] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                kind = part.get("type")
                if kind in ("text", "input_text"):
                    texts.append(str(part.get("text") or ""))
                elif kind in ("image_url", "input_image"):
                    ref = part.get("image_url")
                    url = ref.get("url") if isinstance(ref, dict) else ref
                    data, mime = await _image_bytes(str(url or ""), allow_remote, limit)
                    uploads.append((data, "image_%d.%s" % (len(uploads) + 1, EXTENSIONS.get(mime, "png")), mime))
        elif content is not None:
            texts.append(str(content))
        text = "\n".join(t for t in texts if t)
        if item.get("role") == "tool" and text:
            text = "（工具返回的结果）\n" + text
        chars += len(text)
        if text or uploads:
            out.append(OutgoingMessage(role=role, text=text, uploads=uploads))
    if not out:
        raise ApiError(400, "bad_messages", "messages 里没有内容")
    return out, chars


def _effort(body: dict[str, Any]) -> str:
    if body.get("reasoning_effort"):
        return str(body["reasoning_effort"])
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        return str(reasoning.get("effort") or "")
    return ""


@router.post("/v1/chat/completions")
async def chat_completions(request: Request, caller: Caller = Depends(require_key)):
    ctx = ctx_of(request)
    body = await read_json(request)
    messages, in_chars = await convert_messages(body.get("messages"), allow_remote=ctx.settings.allow_remote_images,
                                                limit=ctx.settings.max_upload_mb * 1024 * 1024)
    model, effort, tier = model_choice(ctx, body.get("model"), _effort(body), body.get("service_tier"))
    stream = bool(body.get("stream"))
    include_usage = bool((body.get("stream_options") or {}).get("include_usage")) if isinstance(body.get("stream_options"), dict) else False
    want_reasoning = bool(body.get("include_reasoning"))
    req = ChatRequest(messages=messages, model=model, temporary=body.get("store") is not True, effort=effort,
                      service_tier=tier, fallback_model=body.get("fallback_model"),
                      reasoning=want_reasoning, **default_asked(body.get("model"), _effort(body), body.get("service_tier")))
    log = CallLog(request, caller, "chat.completions", model=model, stream=stream, in_chars=in_chars)
    outcome = ChatOutcome()
    events = run_chat(ctx.pool, req, outcome)
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    prompt_tokens = estimate_tokens("".join(m.text for m in messages))

    # 先拿到第一个事件：还没开始回答就出错（没有账号、令牌失效）时按普通的 HTTP 错误返回
    try:
        first = await events.__anext__()
    except StopAsyncIteration:
        first = None
    except UpstreamError as exc:
        log.finish(ok=False, http_status=exc.http_status, error_code=exc.code, account_id=outcome.account_id)
        return upstream_response(exc)

    model = log.values["model"] = outcome.model or model
    if not stream:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        try:
            pending = [first] if first else []
            async for event in chain_first(pending, events):
                if event.kind == "text":
                    log.first_output()
                    _apply(text_parts, event.data)
                elif event.kind == "reasoning":
                    _apply(reasoning_parts, event.data)
        except UpstreamError as exc:
            log.finish(ok=False, http_status=exc.http_status, error_code=exc.code, account_id=outcome.account_id,
                       conversation_id=outcome.conversation_id)
            return upstream_response(exc)
        finally:
            await close_quietly(events)
        text = "".join(text_parts)
        message: dict[str, Any] = {"role": "assistant", "content": text}
        if want_reasoning and reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)
        log.finish(ok=True, account_id=outcome.account_id, out_chars=len(text), conversation_id=outcome.conversation_id)
        completion_tokens = estimate_tokens(text)
        return JSONResponse({
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                      "total_tokens": prompt_tokens + completion_tokens},
        })

    def chunk(delta: dict[str, Any], finish: str | None = None) -> str:
        return sse(None, {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model,
                          "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

    async def produce():
        out_chars = 0
        yield chunk({"role": "assistant", "content": ""})
        beat = with_heartbeat(chain_first([first] if first else [], events))
        try:
            async for event in beat:
                if event is None:
                    yield ": keep-alive\n\n"
                    continue
                if event.kind == "text" and event.data["delta"]:
                    # 只能往后加：上游改写了前面的字时，只补上新的部分（已经发出去的收不回来）
                    log.first_output()
                    out_chars += len(event.data["delta"])
                    yield chunk({"content": event.data["delta"]})
                elif event.kind == "reasoning" and event.data["delta"]:
                    yield chunk({"reasoning_content": event.data["delta"]})
            yield chunk({}, "stop")
            if include_usage:
                completion_tokens = estimate_tokens("x" * out_chars)
                yield sse(None, {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model,
                                 "choices": [], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                                                          "total_tokens": prompt_tokens + completion_tokens}})
            log.finish(ok=True, account_id=outcome.account_id, out_chars=out_chars, conversation_id=outcome.conversation_id)
        except UpstreamError as exc:
            log.finish(ok=False, http_status=exc.http_status, error_code=exc.code, account_id=outcome.account_id,
                       out_chars=out_chars, conversation_id=outcome.conversation_id)
            yield sse(None, error_body(exc.code, exc.message))
        finally:
            log.finish(ok=False, http_status=499, error_code="client_closed", account_id=outcome.account_id,
                       out_chars=out_chars, conversation_id=outcome.conversation_id)
            await close_quietly(beat)
            await close_quietly(events)
        yield sse(None, "[DONE]")

    return StreamingResponse(produce(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _apply(parts: list[str], data: dict[str, Any]) -> None:
    back = int(data.get("back") or 0)
    if back:
        joined = "".join(parts)
        parts.clear()
        parts.append(joined[:len(joined) - back])
    parts.append(data.get("delta") or "")


@router.get("/v1/models/default")
async def current_default(request: Request, caller: Caller = Depends(require_key)):
    model, effort, tier = model_choice(ctx_of(request), request.query_params.get("model"))
    if model == ASTRA and (await ctx_of(request).pool.astra_caps())[1]:
        model = SOL if request.query_params.get("fallback_model") == SOL else INSTANT
        effort, tier = "", ""
    return {"model": model, "effort": effort, "service_tier": tier}


@router.get("/v1/models")
async def list_models(request: Request, caller: Caller = Depends(require_key)):
    catalog = await model_catalog(ctx_of(request))
    return {"object": "list", "default": catalog.get("default"), "slider": catalog.get("slider", []),
            "data": [{"id": m["slug"], "object": "model", "created": 0, "owned_by": "chatgpt-web",
                      "title": m.get("title") or m["slug"], "short_title": m.get("short") or m["slug"],
                      "thinking_efforts": m["efforts"], "effort_labels": m.get("labels", {}),
                      "default_effort": m.get("default_effort", ""), "legacy": bool(m.get("legacy")),
                      "retires": m.get("retires") or None, "range": bool(m.get("range")), "options": m.get("options", [])}
                     for m in catalog["models"]]}
