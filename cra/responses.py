"""OpenAI Responses 接口的核心：把一次提问跑成一个回答（resp_…），边跑边产生标准的流式事件，记下来以后能取回、接着问。

- 每个回答在接口里是一个任务（ResponseRun），事件按顺序记在内存里：几个调用方同时在看、后台模式断开后再连上
  （从第 n 个事件接着看）都从这里取。答完以后在内存里留 10 分钟，之后只从数据库取。
- store=true（默认）用网页版的正常会话：会话、提问、回答的编号和账号记进数据库，接着问用 previous_response_id
  或 conversation。调用方断开了任务照样跑完（网页版那边本来也会答完），之后取回答拿到的是完整的。
- store=false 用网页版的临时会话，不记数据库；调用方断开就停。
- 取回答时（最近一小时内答完的、还没答完的、出了错的），会去网页版读一次会话（同一个回答最多 5 秒一次），
  以网页版上存下的为准：正文、联网来源、代码输出、配图常常是答完以后才补全的；接口断开过的回答也能这样接回来。
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .protocol.document import ConversationDocument
from .protocol.items import Projection, output_files, output_text, project
from .protocol.text import TextDiff, estimate_tokens
from .service import ChatOutcome, ChatRequest, run_chat
from .store import Store, now
from .upstream.errors import UpstreamError

log = logging.getLogger("cra.responses")
RUN_KEEP = 600            # 答完以后在内存里留多久（秒）
REFRESH_WINDOW = 3600     # 答完以后多久之内取回答时再读一次网页版
REFRESH_GAP = 5           # 同一个回答两次读网页版至少隔几秒
LOST_AFTER = 900          # 开始以后多久还接不回来就算失败
RESPONSE_TTL = 30 * 86400
DONE_STATUSES = ("completed", "failed", "incomplete", "cancelled")


def new_response_id() -> str:
    return "resp_" + uuid.uuid4().hex + uuid.uuid4().hex[:16]


def base_response(rid: str, body: dict[str, Any], *, model: str, effort: str, store: bool, background: bool,
                  conversation: str = "") -> dict[str, Any]:
    reasoning = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else {}
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    return {
        "id": rid,
        "object": "response",
        "created_at": now(),
        "status": "queued" if background else "in_progress",
        "background": background,
        "completed_at": None,
        "error": None,
        "incomplete_details": None,
        "instructions": body.get("instructions") if isinstance(body.get("instructions"), str) else None,
        "max_output_tokens": body.get("max_output_tokens"),
        "metadata": {str(k)[:64]: str(v)[:512] for k, v in list(metadata.items())[:16]},
        "model": model,
        "output": [],
        "parallel_tool_calls": bool(body.get("parallel_tool_calls", True)),
        "previous_response_id": body.get("previous_response_id") or None,
        "reasoning": {"effort": effort or None, "summary": reasoning.get("summary") or None},
        "store": store,
        "temperature": body.get("temperature", 1),
        "text": body.get("text") if isinstance(body.get("text"), dict) else {"format": {"type": "text"}},
        "tool_choice": body.get("tool_choice", "auto"),
        "tools": body.get("tools") if isinstance(body.get("tools"), list) else [],
        "top_p": body.get("top_p", 1),
        "truncation": body.get("truncation", "disabled"),
        "usage": None,
        "user": body.get("user"),
        "conversation": {"id": conversation} if conversation else None,
        "chatgpt": {"account": "", "conversation_id": "", "parent_message_id": "", "question_id": "", "message_id": "",
                    "title": "", "end_turn": False, "tool_calls": 0, "thinking_seconds": 0},
    }


def usage(in_chars: int, items: list[dict[str, Any]]) -> dict[str, Any]:
    reasoning = "".join(p.get("text", "") for i in items if i.get("type") == "reasoning" for p in i.get("summary") or [])
    output = estimate_tokens(output_text(items)) + estimate_tokens(reasoning)
    return {
        "input_tokens": in_chars,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": output,
        "output_tokens_details": {"reasoning_tokens": estimate_tokens(reasoning)},
        "total_tokens": in_chars + output,
    }


# ---- 流式事件 ----

class Emitter:
    """把一次次的输出项快照换成 Responses 的流式事件。

    事件只能往后加：网页版改写了已经发出去的字时（很少见），那一条 delta 带 chatgpt.back（先删掉末尾几个字再接上 delta），
    output_text.done 和 response.completed 里的全文总是对的。
    """

    def __init__(self) -> None:
        self.states: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []

    def update(self, items: list[dict[str, Any]], final: bool) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for item in items:
            state = self.states.get(item["id"])
            if state is None:
                for key in self.order:
                    if not self.states[key]["done"]:
                        self._finish(self.states[key], events)
                state = self._add(item, events)
            if state["done"]:
                continue
            state["item"] = item
            self._progress(state, events)
            if final or _item_done(item):
                self._finish(state, events)
        if final:
            for key in self.order:
                if not self.states[key]["done"]:
                    self._finish(self.states[key], events)
        return events

    def _add(self, item: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
        index = len(self.order)
        kind = item["type"]
        state = {"item": item, "index": index, "done": False, "text": TextDiff(), "parts": [], "code": TextDiff()}
        self.states[item["id"]] = state
        self.order.append(item["id"])
        head = {"id": item["id"], "type": kind, "status": "in_progress"}
        if kind == "message":
            head.update({"role": "assistant", "phase": item.get("phase"), "content": []})
        elif kind == "reasoning":
            head["summary"] = []
        elif kind == "code_interpreter_call":
            head.update({"code": "", "container_id": item.get("container_id", ""), "outputs": None,
                         "chatgpt": {"reasoning": (item.get("chatgpt") or {}).get("reasoning", False)}})
        elif kind == "web_search_call":
            head.update({"action": {"type": "search"}, "chatgpt": {"reasoning": (item.get("chatgpt") or {}).get("reasoning", False)}})
        elif kind == "image_generation_call":
            head.update({"result": None})
        elif kind == "chatgpt_tool_call":
            head.update({"name": item.get("name", "")})
        events.append({"type": "response.output_item.added", "output_index": index, "item": head})
        if kind == "message":
            events.append({"type": "response.content_part.added", "item_id": item["id"], "output_index": index,
                           "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": [], "logprobs": []}})
        elif kind == "code_interpreter_call":
            events.append({"type": "response.code_interpreter_call.in_progress", "item_id": item["id"], "output_index": index})
        elif kind == "web_search_call":
            events.append({"type": "response.web_search_call.in_progress", "item_id": item["id"], "output_index": index})
            events.append({"type": "response.web_search_call.searching", "item_id": item["id"], "output_index": index})
        elif kind == "image_generation_call":
            events.append({"type": "response.image_generation_call.in_progress", "item_id": item["id"], "output_index": index})
            events.append({"type": "response.image_generation_call.generating", "item_id": item["id"], "output_index": index})
        return state

    def _progress(self, state: dict[str, Any], events: list[dict[str, Any]]) -> None:
        item, index, iid = state["item"], state["index"], state["item"]["id"]
        kind = item["type"]
        if kind == "message":
            back, delta = state["text"].update(_message_text(item))
            if back or delta:
                event = {"type": "response.output_text.delta", "item_id": iid, "output_index": index, "content_index": 0,
                         "delta": delta, "logprobs": []}
                if back:
                    event["chatgpt"] = {"back": back}
                events.append(event)
        elif kind == "reasoning":
            parts = [p.get("text", "") for p in item.get("summary") or []]
            for i, text in enumerate(parts):
                if i >= len(state["parts"]):
                    if state["parts"]:
                        self._part_done(state, len(state["parts"]) - 1, events)
                    state["parts"].append(TextDiff())
                    events.append({"type": "response.reasoning_summary_part.added", "item_id": iid, "output_index": index,
                                   "summary_index": i, "part": {"type": "summary_text", "text": ""}})
                back, delta = state["parts"][i].update(text)
                if back or delta:
                    event = {"type": "response.reasoning_summary_text.delta", "item_id": iid, "output_index": index,
                             "summary_index": i, "delta": delta}
                    if back:
                        event["chatgpt"] = {"back": back}
                    events.append(event)
        elif kind == "code_interpreter_call":
            back, delta = state["code"].update(item.get("code") or "")
            if back or delta:
                event = {"type": "response.code_interpreter_call_code.delta", "item_id": iid, "output_index": index, "delta": delta}
                if back:
                    event["chatgpt"] = {"back": back}
                events.append(event)

    def _part_done(self, state: dict[str, Any], i: int, events: list[dict[str, Any]]) -> None:
        iid, index = state["item"]["id"], state["index"]
        text = state["parts"][i].sent
        events.append({"type": "response.reasoning_summary_text.done", "item_id": iid, "output_index": index,
                       "summary_index": i, "text": text})
        events.append({"type": "response.reasoning_summary_part.done", "item_id": iid, "output_index": index,
                       "summary_index": i, "part": {"type": "summary_text", "text": text}})

    def _finish(self, state: dict[str, Any], events: list[dict[str, Any]]) -> None:
        self._progress(state, events)
        state["done"] = True
        item, index, iid = state["item"], state["index"], state["item"]["id"]
        kind = item["type"]
        final = copy.deepcopy(item)
        if final.get("status") in ("in_progress", "generating", "searching", "interpreting"):
            final["status"] = "completed"
        if kind == "message":
            part = final["content"][0]
            for i, note in enumerate(part.get("annotations") or []):
                events.append({"type": "response.output_text.annotation.added", "item_id": iid, "output_index": index,
                               "content_index": 0, "annotation_index": i, "annotation": note})
            events.append({"type": "response.output_text.done", "item_id": iid, "output_index": index, "content_index": 0,
                           "text": part["text"], "logprobs": []})
            events.append({"type": "response.content_part.done", "item_id": iid, "output_index": index, "content_index": 0,
                           "part": part})
        elif kind == "reasoning":
            if state["parts"]:
                self._part_done(state, len(state["parts"]) - 1, events)
        elif kind == "code_interpreter_call":
            events.append({"type": "response.code_interpreter_call_code.done", "item_id": iid, "output_index": index,
                           "code": final.get("code") or ""})
            events.append({"type": "response.code_interpreter_call.interpreting", "item_id": iid, "output_index": index})
            events.append({"type": "response.code_interpreter_call.completed", "item_id": iid, "output_index": index})
        elif kind == "web_search_call":
            events.append({"type": "response.web_search_call.completed", "item_id": iid, "output_index": index})
        elif kind == "image_generation_call":
            events.append({"type": "response.image_generation_call.completed", "item_id": iid, "output_index": index})
        events.append({"type": "response.output_item.done", "output_index": index, "item": final})


def _message_text(item: dict[str, Any]) -> str:
    content = item.get("content") or []
    return str(content[0].get("text") or "") if content else ""


def _item_done(item: dict[str, Any]) -> bool:
    return item.get("status") in ("completed", "failed", "incomplete")


def replay(response: dict[str, Any]) -> list[dict[str, Any]]:
    """已经不在内存里的回答：照最后的样子重新生成一遍事件（流式取回时用）。"""
    head = {**response, "output": [], "status": "in_progress"}
    events: list[dict[str, Any]] = [{"type": "response.created", "response": head},
                                    {"type": "response.in_progress", "response": head}]
    done = response.get("status") in DONE_STATUSES
    events += Emitter().update(response.get("output") or [], final=done)
    if response.get("status") == "completed":
        events.append({"type": "response.completed", "response": response})
    elif response.get("status") in ("failed", "cancelled"):
        events.append({"type": "response.failed", "response": response})
    elif response.get("status") == "incomplete":
        events.append({"type": "response.incomplete", "response": response})
    for seq, event in enumerate(events):
        event["sequence_number"] = seq
    return events


# ---- 一个回答的任务 ----

@dataclass
class ResponseRun:
    response: dict[str, Any]
    key_id: str
    store: bool
    background: bool
    request: ChatRequest
    in_chars: int
    file_url: Callable[[str], str]
    input_items: list[dict[str, Any]] = field(default_factory=list)
    conversation_record: str = ""          # 用 conversation 参数时，会话记录的编号（conv_…）
    finish_log: Callable[..., None] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    projection: Projection = field(default_factory=Projection)
    emitter: Emitter = field(default_factory=Emitter)
    started: asyncio.Future | None = None
    task: asyncio.Task | None = None
    finished: bool = False
    finished_at: float = 0.0
    cancel_requested: bool = False
    _wake: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def id(self) -> str:
        return self.response["id"]

    def push(self, event: dict[str, Any]) -> None:
        event["sequence_number"] = len(self.events)
        self.events.append(event)
        self._wake.set()
        self._wake = asyncio.Event()

    def snapshot(self) -> dict[str, Any]:
        out = copy.deepcopy(self.response)
        if not self.finished:
            out["output"] = copy.deepcopy(self.projection.items)
        return out

    async def follow(self, after: int = -1, heartbeat: float = 15.0):
        """从第 after+1 个事件起一个个交出来，答完为止；长时间没有新事件时交出 None（调用方发一条保活注释）。"""
        index = after + 1
        while True:
            wake = self._wake
            while index < len(self.events):
                yield self.events[index]
                index += 1
            if self.finished:
                return
            try:
                await asyncio.wait_for(wake.wait(), heartbeat)
            except asyncio.TimeoutError:
                yield None


class ResponseManager:
    def __init__(self, store: Store, pool: Any) -> None:
        self.store = store
        self.pool = pool
        self.runs: dict[str, ResponseRun] = {}
        self._refreshed: dict[str, float] = {}
        self._pruned = 0.0

    # ---- 开始 ----

    def start(self, run: ResponseRun) -> ResponseRun:
        self._sweep()
        self.runs[run.id] = run
        loop = asyncio.get_running_loop()
        run.started = loop.create_future()
        run.started.add_done_callback(lambda f: f.cancelled() or f.exception())
        if run.store:
            self._persist(run)
        run.task = asyncio.create_task(self._execute(run))
        return run

    def _sweep(self) -> None:
        t = time.time()
        for rid in [rid for rid, run in self.runs.items() if run.finished and t - run.finished_at > RUN_KEEP]:
            self.runs.pop(rid, None)
            self._refreshed.pop(rid, None)
        if t - self._pruned > 3600:
            self._pruned = t
            with contextlib.suppress(Exception):
                self.store.prune_responses(now() - RESPONSE_TTL)

    async def _execute(self, run: ResponseRun) -> None:
        outcome = ChatOutcome()
        ext = run.response["chatgpt"]
        began = False
        try:
            events = run_chat(self.pool, run.request, outcome)
            async with contextlib.aclosing(events):
                async for event in events:
                    if event.kind == "conversation":
                        self._conversation(run, event.data)
                    if not began:
                        began = True
                        run.response["status"] = "in_progress"
                        run.push({"type": "response.created", "response": run.snapshot()})
                        run.push({"type": "response.in_progress", "response": run.snapshot()})
                        if run.started and not run.started.done():
                            run.started.set_result(True)
                        if run.store:
                            self._persist(run)
                    if event.kind == "snapshot":
                        run.messages = list(event.data.get("messages") or [])
                        run.projection = project(run.messages, conversation_id=ext["conversation_id"], file_url=run.file_url)
                        for item in run.emitter.update(run.projection.items, final=False):
                            run.push(item)
                    elif event.kind == "title":
                        ext["title"] = str(event.data.get("title") or "")
                    elif event.kind == "finish":
                        data = event.data
                        ext.update({"message_id": str(data.get("message_id") or ""), "end_turn": bool(data.get("end_turn")),
                                    "title": str(data.get("title") or ext["title"]), "tool_calls": int(data.get("tool_calls") or 0)})
                        if data.get("model"):
                            run.response["model"] = data["model"]
            run.projection = project(run.messages, conversation_id=ext["conversation_id"], final=True, file_url=run.file_url)
            for item in run.emitter.update(run.projection.items, final=True):
                run.push(item)
            self._complete(run)
            run.push({"type": "response.completed", "response": run.snapshot()})
            if run.finish_log:
                run.finish_log(ok=True, account_id=ext["account"], out_chars=len(output_text(run.projection.items)),
                               conversation_id=ext["conversation_id"])
        except asyncio.CancelledError:
            run.response["status"] = "cancelled"
            if run.started and not run.started.done():
                run.started.set_exception(UpstreamError("cancelled", "回答已取消"))
            if run.finish_log:
                run.finish_log(ok=False, http_status=499, error_code="cancelled", account_id=ext["account"],
                               conversation_id=ext["conversation_id"])
        except UpstreamError as exc:
            run.response["status"] = "failed"
            run.response["error"] = {"code": exc.code, "message": exc.message}
            if run.started and not run.started.done():
                run.started.set_exception(exc)
            else:
                run.push({"type": "response.failed", "response": run.snapshot()})
            if run.finish_log:
                run.finish_log(ok=False, http_status=exc.http_status, error_code=exc.code, account_id=ext["account"],
                               conversation_id=ext["conversation_id"])
        except Exception as exc:   # 不该出现：记下来，回答算失败
            log.exception("回答出错")
            run.response["status"] = "failed"
            run.response["error"] = {"code": "server_error", "message": "接口内部出错：" + str(exc)[:200]}
            if run.started and not run.started.done():
                run.started.set_exception(UpstreamError("upstream", "接口内部出错"))
            else:
                run.push({"type": "response.failed", "response": run.snapshot()})
            if run.finish_log:
                run.finish_log(ok=False, http_status=500, error_code="server_error", account_id=ext["account"])
        finally:
            if run.response["status"] != "completed":
                run.response["output"] = copy.deepcopy(run.projection.items)
            run.finished = True
            run.finished_at = time.time()
            if run.store:
                with contextlib.suppress(Exception):
                    self._persist(run)
            run._wake.set()

    def _conversation(self, run: ResponseRun, data: dict[str, Any]) -> None:
        ext = run.response["chatgpt"]
        cid = str(data.get("conversation_id") or "")
        ext.update({"conversation_id": cid, "account": str(data.get("account") or ext["account"]),
                    "question_id": str(data.get("question_id") or ext["question_id"]),
                    "parent_message_id": str(data.get("parent") or "")})
        if not cid:
            return
        if run.conversation_record:
            run.response["conversation"] = {"id": run.conversation_record}
        else:
            run.response["conversation"] = {"id": cid}
        if not run.store:
            return
        if run.conversation_record:
            row = self.store.conversation(run.conversation_record) or {}
            if row and not row["chatgpt_id"]:
                self.store.save_conversation({**row, "chatgpt_id": cid, "account_id": ext["account"], "pending": "[]"})
        elif not self.store.conversation(cid):
            self.store.save_conversation({"id": cid, "key_id": run.key_id, "chatgpt_id": cid, "account_id": ext["account"],
                                          "created_at": now(), "metadata": "{}", "pending": "[]", "deleted_at": 0})

    def _complete(self, run: ResponseRun) -> None:
        response, proj = run.response, run.projection
        response["output"] = copy.deepcopy(proj.items)
        response["status"] = "completed"
        response["completed_at"] = now()
        response["usage"] = usage(run.in_chars, proj.items)
        ext = response["chatgpt"]
        ext["thinking_seconds"] = proj.thinking_seconds
        ext["tool_calls"] = max(ext["tool_calls"], proj.tool_calls)
        if run.store:
            self._register_files(run.key_id, ext["account"], proj.items)

    def _register_files(self, key_id: str, account_id: str, items: list[dict[str, Any]]) -> None:
        for image in output_files(items):
            if not self.store.file(image["file_id"]):
                self.store.save_file({"id": image["file_id"], "key_id": key_id, "account_id": account_id,
                                      "filename": image["file_id"] + ".png", "purpose": "assistants_output", "mime": "image/png",
                                      "bytes": 0, "width": int(image.get("width") or 0), "height": int(image.get("height") or 0),
                                      "created_at": now()})

    def _persist(self, run: ResponseRun) -> None:
        response = run.snapshot()
        ext = response["chatgpt"]
        self.store.save_response({
            "id": run.id, "key_id": run.key_id, "created_at": response["created_at"], "status": response["status"],
            "account_id": ext["account"], "conversation_id": ext["conversation_id"], "question_id": ext["question_id"],
            "message_id": ext["message_id"], "data": json.dumps(response, ensure_ascii=False),
            "input": json.dumps(run.input_items, ensure_ascii=False),
        })

    # ---- 取回、取消 ----

    def row(self, key_id: str, response_id: str) -> dict[str, Any] | None:
        row = self.store.response(response_id)
        if not row or row["key_id"] != key_id:
            return None
        return row

    async def current(self, row: dict[str, Any], file_url: Callable[[str], str]) -> dict[str, Any]:
        """取回一个回答：还在跑的给现在的样子；别的按需去网页版读一次会话、以网页版上的为准。"""
        run = self.runs.get(row["id"])
        if run and not run.finished:
            return run.snapshot()
        response = json.loads(row["data"])
        if not self._want_refresh(row, response):
            return response
        self._refreshed[row["id"]] = time.time()
        ext = response.setdefault("chatgpt", {})
        cid, qid, account_id = row["conversation_id"], row["question_id"], row["account_id"]
        age = now() - int(response.get("created_at") or 0)
        if not (cid and qid and account_id):
            if response.get("status") in ("in_progress", "queued") and age > LOST_AFTER:
                response.update(status="failed", error={"code": "interrupted", "message": "回答被打断了，没有接回来"})
                self._save_data(row, response)
            return response
        try:
            account = self.pool.pick(account_id)
            client = await self.pool.client(account)
            doc = ConversationDocument(await client.get_conversation(cid))
        except UpstreamError as exc:
            if exc.code == "gone" and response.get("status") in ("in_progress", "queued"):
                response.update(status="failed", error={"code": "gone", "message": "网页版上找不到这个会话了"})
                self._save_data(row, response)
            return response
        turn = doc.turn_for_question(qid)
        if turn.state == "none":
            if response.get("status") in ("in_progress", "queued") and age > LOST_AFTER:
                response.update(status="failed", error={"code": "interrupted", "message": "回答被打断了，没有接回来"})
                self._save_data(row, response)
            return response
        done = turn.state == "done"
        if not done and response.get("status") == "completed":
            return response     # 刚答完时网页版那边可能还没存好：以答完的为准，不退回成“还在答”
        proj = project(turn.messages or [], conversation_id=cid, final=done, file_url=file_url)
        response["output"] = proj.items
        ext.update({"message_id": turn.message_id, "title": turn.title or ext.get("title", ""), "end_turn": done,
                    "tool_calls": turn.tool_calls, "thinking_seconds": proj.thinking_seconds})
        if done:
            response.update(status="completed", error=None, completed_at=response.get("completed_at") or now())
            in_tokens = (response.get("usage") or {}).get("input_tokens") or 0
            response["usage"] = usage(in_tokens, proj.items)
            self._register_files(row["key_id"], account_id, proj.items)
        elif response.get("status") != "cancelled":
            response["status"] = "in_progress"
        self._save_data(row, response)
        return response

    def _want_refresh(self, row: dict[str, Any], response: dict[str, Any]) -> bool:
        if not response.get("store", True):
            return False
        if time.time() - self._refreshed.get(row["id"], 0) < REFRESH_GAP:
            return False
        status = response.get("status")
        if status in ("in_progress", "queued", "failed", "incomplete"):
            return now() - int(response.get("created_at") or 0) < 86400
        if status == "completed":
            return now() - int(response.get("completed_at") or 0) < REFRESH_WINDOW
        return False

    def _save_data(self, row: dict[str, Any], response: dict[str, Any]) -> None:
        ext = response.get("chatgpt") or {}
        self.store.save_response({**{k: row[k] for k in ("id", "key_id", "created_at", "account_id", "conversation_id",
                                                         "question_id", "input")},
                                  "status": response.get("status") or "", "message_id": ext.get("message_id") or row["message_id"],
                                  "data": json.dumps(response, ensure_ascii=False)})

    async def cancel(self, row: dict[str, Any]) -> dict[str, Any]:
        run = self.runs.get(row["id"])
        if run and not run.finished and run.task:
            run.cancel_requested = True
            run.task.cancel()
            with contextlib.suppress(BaseException):
                await run.task
            return run.snapshot()
        response = json.loads(row["data"])
        if response.get("status") in ("in_progress", "queued"):
            response["status"] = "cancelled"
            self._save_data(row, response)
        return response

    async def delete(self, row: dict[str, Any]) -> None:
        run = self.runs.pop(row["id"], None)
        if run and not run.finished and run.task:
            run.task.cancel()
            with contextlib.suppress(BaseException):
                await run.task
        self.store.delete_response(row["id"])
