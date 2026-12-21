"""一次对话的调度：挑账号、续期、出错换账号，把上游的流变成事件。OpenAI 兼容接口和原生接口共用。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from .pool import AccountPool
from .protocol import models as catalogs
from .protocol.answer import AnswerAssembler, Event
from .protocol.document import ConversationDocument
from .upstream.errors import MODEL_CAP_CODES, UpstreamError
from .protocol.media import image_size, sniff_mime
from .store import now
from .upstream.payload import Attachment, OutgoingMessage, conversation_payload

log = logging.getLogger("cra.chat")
MAX_SWITCHES = 3
ASTRA = "gpt-6.3-astra-wm"
INSTANT = "gpt-6-2-instant"
SOL = "gpt-6.2-sol-wm"


@dataclass
class ChatRequest:
    messages: list[OutgoingMessage]
    model: str = "auto"
    fallback_model: str = INSTANT
    conversation_id: str = ""
    parent_message_id: str = ""
    account_id: str = ""
    temporary: bool = False
    effort: str = ""
    service_tier: str = ""     # 速度：fast 是网页滑杆上的闪电（快速）
    use_default: bool = False  # 请求没指定模型：选中的账号自己设了默认模型就用它的（model 等是总的默认）
    asked_effort: str = ""     # 请求里自己写的档位、速度（没指定模型时也可以单独写），盖过账号默认设置里的
    asked_tier: str = ""
    reasoning: bool = False
    regenerate: bool = False   # 重新回答：parent_message_id 是要重答的那条回答，往上找到它的提问，在提问前面那条消息下面重新问
    snapshots: bool = False    # 每次这一轮的消息有变化就交出一个 snapshot 事件（Responses 接口按它算输出项）


@dataclass
class ChatOutcome:
    """调用记录用：最后用了哪个账号、会话编号、输出了多少字。"""

    account_id: str = ""
    conversation_id: str = ""
    message_id: str = ""
    question_id: str = ""
    parent: str = ""
    title: str = ""
    out_chars: int = 0
    model: str = ""
    end_turn: bool = False
    error: UpstreamError | None = None
    extra: dict[str, Any] = field(default_factory=dict)


async def run_chat(pool: AccountPool, req: ChatRequest, outcome: ChatOutcome | None = None) -> AsyncIterator[Event]:
    """逐个交出事件：conversation（带 account）、text、reasoning、tool、thinking、title、finish、error；
    req.snapshots 时还有 snapshot {"messages": 这一轮到目前为止的消息, "final": 是不是已经答完}。

    会话和账号是绑定的：接着问（带 conversation_id）时只能用原来的账号，出错不换。
    请求没指定模型（req.use_default）时，模型在挑好账号以后定：这个账号单独设了默认模型就用它的；
    没单独设、总的默认模型又不在这个账号的套餐里时，用这个账号自己目录里的默认模型。
    新会话在还没输出任何东西之前遇到令牌失效、额度用完、被拦截，会换一个账号重来。
    """
    outcome = outcome or ChatOutcome()
    fixed = bool(req.account_id)
    tried: set[str] = set()
    refreshed: set[str] = set()
    capped_out: set[str] = set()
    while True:
        account = pool.pick(req.account_id, exclude=tried | capped_out)
        model, effort, tier = req.model, req.effort, req.service_tier
        own = pool.own_choice(account) if req.use_default else None
        if own:
            catalog = await pool.catalog(account)
            model, effort = catalogs.resolve(catalog, own[0], req.asked_effort or own[1])
            tier = catalogs.fit_tier(catalog, model, effort, req.asked_tier or own[2])
        elif req.use_default and model != catalogs.AUTO:
            # 没单独设的账号用总的默认；这个账号的套餐里没有这个模型（或这一档）时，用它自己目录里的默认模型
            catalog = await pool.catalog(account)
            if catalog.get("models") and catalog.get("default") and not catalogs.supports(catalog, model, effort):
                model, effort, tier = str(catalog["default"]["model"]), "", ""
        if model == ASTRA:
            capped, exhausted = await pool.astra_caps()
            if exhausted:
                model, effort, tier = (SOL if req.fallback_model == SOL else INSTANT), "", ""
            elif account["id"] in capped:
                if fixed:
                    raise UpstreamError("rate_limited", "原会话账号的模型额度已用完")
                capped_out.add(account["id"])
                continue
        outcome.model = model
        account_id = account["id"]
        outcome.account_id = account_id
        emitted = False
        pool.begin(account_id)
        try:
            client = await pool.client(account)
            parent = req.parent_message_id
            if req.regenerate and req.conversation_id and parent:
                doc = ConversationDocument(await client.get_conversation(req.conversation_id))
                parent = doc.question_parent(parent)
                if not parent:
                    raise UpstreamError("bad_request", "找不到要重新回答的那句提问")
            if req.conversation_id and not parent:
                doc = await client.get_conversation(req.conversation_id)
                parent = str(doc.get("current_node") or "")
                if not parent:
                    raise UpstreamError("gone", "这个会话里没有消息")
            messages = await _materialize(client, req.messages)
            payload = conversation_payload(
                messages, model=model, conversation_id=req.conversation_id, parent_message_id=parent,
                temporary=req.temporary, effort=effort, service_tier=tier, timezone_name=pool.settings.timezone,
            )
            assembler = AnswerAssembler(reasoning=req.reasoning)
            handoff = ""
            outcome.question_id = str(payload["messages"][-1]["id"])
            outcome.parent = parent
            async with contextlib.aclosing(client.stream_conversation(payload)) as stream:
                async for data in stream:
                    if "stream_handoff" in data:
                        with contextlib.suppress(ValueError):
                            obj = json.loads(data)
                            if isinstance(obj, dict) and obj.get("type") == "stream_handoff":
                                handoff = str(obj.get("conversation_id") or "")
                                emitted = True
                    for event in assembler.feed_data(data):
                        if event.kind == "conversation":
                            outcome.conversation_id = event.data["conversation_id"]
                            event.data["account"] = account_id
                            event.data["question_id"] = outcome.question_id
                            if parent:
                                event.data["parent"] = parent   # 这一问接在哪条消息下面（重新回答时调用方要用它接回回答）
                        elif event.kind == "text":
                            emitted = True
                            outcome.out_chars += len(event.data["delta"]) - event.data["back"]
                        elif event.kind in ("tool", "thinking", "reasoning"):
                            emitted = True
                        elif event.kind == "title":
                            outcome.title = event.data["title"]
                        elif event.kind == "error":
                            if event.data.get("upstream_code") in MODEL_CAP_CODES:
                                raise UpstreamError("model_quota", event.data["message"])
                            raise UpstreamError(event.data.get("code") or "upstream", event.data.get("message") or "上游返回错误")
                        elif event.kind == "finish":
                            continue   # 下面统一处理
                        emitted = True
                        yield event
                    if req.snapshots and assembler.changed:
                        yield Event("snapshot", {"messages": assembler.live_messages(), "final": False})
                    if assembler.finished:
                        break
            tail = assembler.close()
            for event in tail:
                if event.kind == "text":
                    outcome.out_chars += len(event.data["delta"]) - event.data["back"]
                    yield event
            if req.snapshots:
                yield Event("snapshot", {"messages": assembler.live_messages(), "final": True})
            outcome.message_id = assembler.end_message_id or _last_finish(tail)
            outcome.end_turn = bool(assembler.end_message_id)
            outcome.conversation_id = outcome.conversation_id or assembler.conversation_id or req.conversation_id
            if handoff and not outcome.out_chars and not outcome.end_turn:
                # 后台生成只返回接管事件。只取这次发送的消息分支，不能接成并发的另一问。
                if not outcome.conversation_id:
                    outcome.conversation_id = handoff
                    yield Event("conversation", {"conversation_id": handoff, "account": account_id, "parent": parent})
                for attempt in range(90):
                    if attempt:
                        await asyncio.sleep(2)
                    try:
                        doc = ConversationDocument(await client.get_conversation(handoff))
                    except UpstreamError as err:
                        if err.code == "gone" and attempt < 2:
                            continue
                        raise
                    turn = doc.turn_for_question(payload["messages"][-1]["id"])
                    if turn.state == "done":
                        outcome.message_id, outcome.title, outcome.end_turn = turn.message_id, turn.title, True
                        outcome.out_chars = len(turn.text)
                        yield Event("text", {"delta": turn.text, "back": 0})
                        if req.snapshots:
                            yield Event("snapshot", {"messages": turn.messages or [], "final": True})
                        break
                else:
                    raise UpstreamError("timeout", "等待后台回答超时")
            if not outcome.end_turn and outcome.conversation_id and not req.temporary:
                # 没看到“写完”的标记（比如上游提前关了流）：读一次会话，拿到停在的那条消息
                with contextlib.suppress(UpstreamError):
                    doc = await client.get_conversation(outcome.conversation_id)
                    outcome.message_id = str(doc.get("current_node") or outcome.message_id)
                    outcome.title = outcome.title or str(doc.get("title") or "")
            pool.report_ok(account_id)
            yield Event("finish", {
                "model": model,
                "conversation_id": outcome.conversation_id,
                "message_id": outcome.message_id,
                "account": account_id,
                "title": outcome.title,
                "end_turn": outcome.end_turn,
                "tool_calls": assembler.tool_calls,
                "question_id": outcome.question_id,
                "parent": parent,
            })
            return
        except UpstreamError as exc:
            if exc.code == "model_quota":
                if model == ASTRA:
                    pool.store.set_setting("astra_until:" + account_id, str(now() + (exc.retry_after or 900)))
                    if not emitted:
                        continue
                outcome.error = UpstreamError("rate_limited", exc.message, retry_after=exc.retry_after)
                raise outcome.error from exc
            if exc.code == "unauthorized" and account_id not in refreshed and not emitted and (account["refresh_token"] or account["session_token"]):
                refreshed.add(account_id)
                try:
                    await pool.refresh(account_id)
                    continue
                except UpstreamError:
                    pass
            pool.report_error(account_id, exc)
            if fixed or emitted or not exc.switchable or len(tried) + 1 >= MAX_SWITCHES:
                outcome.error = exc
                raise
            log.info("账号 %s 出错（%s），换一个账号", account_id, exc.code)
            tried.add(account_id)
        finally:
            pool.end(account_id)


async def _materialize(client: Any, messages: list[OutgoingMessage]) -> list[OutgoingMessage]:
    """把消息里还没上传的文件传到这次选中的账号上，换成附件；只知道编号的文件取回来量一下大小宽高。
    不改原来的消息（换账号重试时还要再传）。"""
    out: list[OutgoingMessage] = []
    for message in messages:
        if not message.uploads and not message.refs:
            out.append(message)
            continue
        attachments = list(message.attachments)
        for file_id in message.refs:
            try:
                data, mime = await client.download(file_id)
            except UpstreamError as exc:
                raise UpstreamError("file_not_found", "这个账号上没有文件 " + file_id[:80], status=exc.upstream_status) from exc
            width, height = image_size(data) if mime.startswith("image/") else (0, 0)
            attachments.append(Attachment(file_id=file_id, name="file", mime=mime or sniff_mime(data), size=len(data),
                                          width=width, height=height))
        for data, name, mime in message.uploads:
            attachments.append(Attachment.from_dict(await client.upload(data, name, mime)))
        out.append(OutgoingMessage(role=message.role, text=message.text, attachments=attachments))
    return out


def _last_finish(events: list[Event]) -> str:
    for event in events:
        if event.kind == "finish":
            return str(event.data.get("message_id") or "")
    return ""
