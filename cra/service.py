"""一次对话的调度：挑账号、续期、出错换账号，把上游的流变成事件。OpenAI 兼容接口和原生接口共用。"""
from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from .pool import AccountPool
from .protocol.answer import AnswerAssembler, Event
from .protocol.document import ConversationDocument
from .upstream.errors import UpstreamError
from .upstream.payload import Attachment, OutgoingMessage, conversation_payload

log = logging.getLogger("cra.chat")
MAX_SWITCHES = 3


@dataclass
class ChatRequest:
    messages: list[OutgoingMessage]
    model: str = "auto"
    conversation_id: str = ""
    parent_message_id: str = ""
    account_id: str = ""
    temporary: bool = False
    effort: str = ""
    reasoning: bool = False
    regenerate: bool = False   # 重新回答：parent_message_id 是要重答的那条回答，往上找到它的提问，在提问前面那条消息下面重新问


@dataclass
class ChatOutcome:
    """调用记录用：最后用了哪个账号、会话编号、输出了多少字。"""

    account_id: str = ""
    conversation_id: str = ""
    message_id: str = ""
    title: str = ""
    out_chars: int = 0
    end_turn: bool = False
    error: UpstreamError | None = None
    extra: dict[str, Any] = field(default_factory=dict)


async def run_chat(pool: AccountPool, req: ChatRequest, outcome: ChatOutcome | None = None) -> AsyncIterator[Event]:
    """逐个交出事件：conversation（带 account）、text、reasoning、tool、thinking、title、finish、error。

    会话和账号是绑定的：接着问（带 conversation_id）时只能用原来的账号，出错不换。
    新会话在还没输出任何东西之前遇到令牌失效、额度用完、被拦截，会换一个账号重来。
    """
    outcome = outcome or ChatOutcome()
    fixed = bool(req.account_id)
    tried: set[str] = set()
    refreshed: set[str] = set()
    while True:
        account = pool.pick(req.account_id, exclude=tried)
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
                messages, model=req.model, conversation_id=req.conversation_id, parent_message_id=parent,
                temporary=req.temporary, effort=req.effort, timezone_name=pool.settings.timezone,
            )
            assembler = AnswerAssembler(reasoning=req.reasoning)
            async with contextlib.aclosing(client.stream_conversation(payload)) as stream:
                async for data in stream:
                    for event in assembler.feed_data(data):
                        if event.kind == "conversation":
                            outcome.conversation_id = event.data["conversation_id"]
                            event.data["account"] = account_id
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
                            raise UpstreamError(event.data.get("code") or "upstream", event.data.get("message") or "上游返回错误")
                        elif event.kind == "finish":
                            continue   # 下面统一处理
                        yield event
                    if assembler.finished:
                        break
            tail = assembler.close()
            for event in tail:
                if event.kind == "text":
                    outcome.out_chars += len(event.data["delta"]) - event.data["back"]
                    yield event
            outcome.message_id = assembler.end_message_id or _last_finish(tail)
            outcome.end_turn = bool(assembler.end_message_id)
            outcome.conversation_id = outcome.conversation_id or assembler.conversation_id or req.conversation_id
            if not outcome.end_turn and outcome.conversation_id and not req.temporary:
                # 没看到“写完”的标记（比如上游提前关了流）：读一次会话，拿到停在的那条消息
                with contextlib.suppress(UpstreamError):
                    doc = await client.get_conversation(outcome.conversation_id)
                    outcome.message_id = str(doc.get("current_node") or outcome.message_id)
                    outcome.title = outcome.title or str(doc.get("title") or "")
            pool.report_ok(account_id)
            yield Event("finish", {
                "conversation_id": outcome.conversation_id,
                "message_id": outcome.message_id,
                "account": account_id,
                "title": outcome.title,
                "end_turn": outcome.end_turn,
                "tool_calls": assembler.tool_calls,
            })
            return
        except UpstreamError as exc:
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
    """把消息里还没上传的文件传到这次选中的账号上，换成附件。不改原来的消息（换账号重试时还要再传）。"""
    out: list[OutgoingMessage] = []
    for message in messages:
        if not message.uploads:
            out.append(message)
            continue
        attachments = list(message.attachments)
        for data, name, mime in message.uploads:
            attachments.append(Attachment.from_dict(await client.upload(data, name, mime)))
        out.append(OutgoingMessage(role=message.role, text=message.text, attachments=attachments))
    return out


def _last_finish(events: list[Event]) -> str:
    for event in events:
        if event.kind == "finish":
            return str(event.data.get("message_id") or "")
    return ""
