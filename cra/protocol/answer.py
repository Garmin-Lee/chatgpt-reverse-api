"""把一轮对话流变成调用方能直接用的事件。

输入是上游 SSE 里的一个个 data（JSON 文本），输出是这些事件：

    conversation  {"conversation_id"}                 拿到会话编号（新会话第一次出现时）
    text          {"delta", "back"}                    回答正文：先退回 back 个字，再接上 delta
    reasoning     {"delta", "back", "title"}           思考摘要的文字（只在要求时给）；title 是最新一段思考的标题（ChatGPT 上思考时那一行灰字）
    tool          {"name", "message_id"}               调用了一次工具（代码和工具输出不进正文）
    thinking      {"after_text"}                       开始（又一次）思考
    title         {"title"}                            会话标题
    finish        {"message_id", "end_turn"}           这一轮回答完了
    error         {"code", "message"}                  上游报错或内容被拦

回答完的判断：这一轮里的一条回答消息标成 finished_successfully 且 end_turn 为 true，就立即结束，
不等后面的标题、统计等事件。接着问时上游可能先把历史消息再发一遍，所以只认“这一轮”的消息：
看到本轮的提问之后出现的，或者出现时还没写完的。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .delta import DeltaDecoder, Step
from .messages import FINAL_STATUSES, Kind, ends_turn, kind_of, text_of, thoughts_of, tool_name
from .text import TextDiff, clean_text


@dataclass
class Event:
    kind: str
    data: dict[str, Any] = field(default_factory=dict)


class AnswerAssembler:
    def __init__(self, *, reasoning: bool = False) -> None:
        self.decoder = DeltaDecoder()
        self.reasoning = reasoning
        self.conversation_id = ""
        self.title = ""
        self.finished = False
        self.end_message_id = ""
        self.tool_calls = 0
        self._text = TextDiff()
        self._thoughts = TextDiff()
        self._turn_started = False
        self._live: set[str] = set()
        self._announced: set[str] = set()
        self.changed = False   # 最近一次 feed 动过这一轮的消息没有（Responses 接口据此重新算输出项）

    # ---- 输入 ----

    def feed_data(self, data: str) -> list[Event]:
        if self.finished:
            return []
        data = data.strip()
        if not data:
            return []
        if data == "[DONE]":
            return self.close()
        try:
            obj = json.loads(data)
        except ValueError:
            return []
        return self.feed(obj)

    def feed(self, obj: Any) -> list[Event]:
        if self.finished:
            return []
        step = self.decoder.feed(obj)
        out: list[Event] = []
        self.changed = bool(step.touched or step.created)
        self._conversation(out)
        for raw in step.events:
            self._side_event(raw, out)
        self._admit(step)
        self._announce(step, out)
        self._sync(out, final=False)
        if not self.finished:
            self._check_end(step, out)
        return out

    def close(self) -> list[Event]:
        """流结束了（[DONE] 或者连接关了）：把还压着的字发完。"""
        if self.finished:
            return []
        out: list[Event] = []
        self._conversation(out)
        self._sync(out, final=True)
        self.finished = True
        out.append(Event("finish", {"message_id": self._last_reply_id(), "end_turn": False}))
        return out

    # ---- 结果 ----

    @property
    def text(self) -> str:
        return self._compose_text(final=True)

    @property
    def reasoning_text(self) -> str:
        return self._compose_thoughts()

    # ---- 内部 ----

    def _conversation(self, out: list[Event]) -> None:
        cid = self.decoder.conversation_id
        if cid and not self.conversation_id:
            self.conversation_id = cid
            out.append(Event("conversation", {"conversation_id": cid}))

    def _side_event(self, raw: dict[str, Any], out: list[Event]) -> None:
        kind = raw.get("type")
        if kind == "title_generation" and raw.get("title"):
            self.title = str(raw["title"])
            out.append(Event("title", {"title": self.title}))
        elif kind == "input_message":
            self._turn_started = True
        elif kind == "moderation":
            moderation = raw.get("moderation_response") or {}
            if isinstance(moderation, dict) and moderation.get("blocked") is True:
                out.append(Event("error", {"code": "content_blocked", "message": "内容被 ChatGPT 拦截"}))
        elif kind == "error":
            error = raw.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            code = error.get("code") if isinstance(error, dict) else raw.get("code")
            out.append(Event("error", {"code": "upstream", "upstream_code": code,
                                       "message": str(message or "上游返回错误")[:500]}))

    def _admit(self, step: Step) -> None:
        """新出现的消息算不算这一轮的。"""
        for key in step.created:
            slot = self.decoder.slots[key]
            kind = kind_of(slot.message)
            if kind == Kind.USER:
                # 本轮的提问到了：之前出现的都是回放的历史（还没发过字时才清，免得已经发出去的字被收回）
                if not self._text.sent:
                    self._live.clear()
                self._turn_started = True
                continue
            if self._turn_started or slot.born_status not in FINAL_STATUSES:
                self._live.add(key)

    def _announce(self, step: Step, out: list[Event]) -> None:
        for key in step.touched:
            if key not in self._live or key in self._announced:
                continue
            msg = self.decoder.message(key)
            kind = kind_of(msg)
            if kind == Kind.TOOL_CALL:
                self._announced.add(key)
                self.tool_calls += 1
                out.append(Event("tool", {"name": tool_name(msg), "message_id": str(msg.get("id") or "")}))
            elif kind == Kind.THOUGHTS:
                self._announced.add(key)
                out.append(Event("thinking", {"after_text": bool(self._text.sent)}))

    def _live_messages(self) -> list[dict[str, Any]]:
        return [self.decoder.message(k) for k in self.decoder.order if k in self._live]

    def live_messages(self) -> list[dict[str, Any]]:
        """这一轮到目前为止的消息（按先后，不含提问和回放的历史）。"""
        return self._live_messages()

    def _compose_text(self, final: bool) -> str:
        parts: list[str] = []
        for msg in self._live_messages():
            if kind_of(msg) != Kind.REPLY:
                continue
            piece = clean_text(text_of(msg)).lstrip("\n")
            if piece.strip():
                parts.append(piece)
        if not parts:
            return ""
        # 几段之间空一行；末尾的空白一律先压着：下一段可能是标点，整理时会把空白去掉，提前发了就得退回
        return "\n\n".join([p.rstrip() for p in parts[:-1]] + [parts[-1]]).rstrip()

    def _compose_thoughts(self) -> str:
        return self._thoughts_now()[0]

    def _thoughts_now(self) -> tuple[str, str]:
        """到目前为止的思考摘要（每段“标题\n内容”，段与段之间空一行）和最新一段的标题。"""
        blocks: list[str] = []
        title = ""
        for msg in self._live_messages():
            if kind_of(msg) != Kind.THOUGHTS:
                continue
            for item in thoughts_of(msg):
                block = "\n".join(x for x in (item["title"], item["text"]) if x)
                if block:
                    blocks.append(block)
                if item["title"]:
                    title = item["title"]
        return "\n\n".join(blocks), title

    def _sync(self, out: list[Event], final: bool) -> None:
        if self.reasoning:
            text, title = self._thoughts_now()
            back, delta = self._thoughts.update(text)
            if back or delta:
                out.append(Event("reasoning", {"delta": delta, "back": back, "title": title}))
        back, delta = self._text.update(self._compose_text(final))
        if back or delta:
            out.append(Event("text", {"delta": delta, "back": back}))

    def _check_end(self, step: Step, out: list[Event]) -> None:
        for key in step.touched:
            if key not in self._live:
                continue
            msg = self.decoder.message(key)
            if kind_of(msg) == Kind.REPLY and ends_turn(msg):
                self._sync(out, final=True)
                self.finished = True
                self.end_message_id = str(msg.get("id") or "")
                out.append(Event("finish", {"message_id": self.end_message_id, "end_turn": True}))
                return

    def _last_reply_id(self) -> str:
        for msg in reversed(self._live_messages()):
            if kind_of(msg) == Kind.REPLY and str(msg.get("id") or ""):
                return str(msg["id"])
        return ""
