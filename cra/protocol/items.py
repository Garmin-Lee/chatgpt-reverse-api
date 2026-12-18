"""把网页版一轮里的消息换成 OpenAI Responses 的输出项（output items）。

网页版的一轮回答是好几条消息，对到 Responses 里是这样：

    思考摘要（content_type=thoughts）       → reasoning，每段思考一条 summary_text（“**标题**\\n\\n内容”）
    思考前的开场白                         → message，phase=commentary
    回答正文                               → message，phase=final_answer；联网来源是 url_citation 标注，
                                              代码解释器生成的文件链接是 container_file_citation 标注
    Python / container.exec 和它的输出       → code_interpreter_call（输出的文字是 logs，图片是 image）
    联网搜索（web.run）                     → web_search_call（来源在 action.sources 和 results 里）
    生成图片                               → image_generation_call（图片的文件编号在 chatgpt.images）
    别的工具                               → chatgpt_tool_call（Responses 里没有对应的类型）

输出项的编号 = 前缀 + 网页版消息的编号：同一条消息流式时和答完以后读会话时编号一样，也能反查回去。
网页版独有、Responses 里没有位置的信息放在各处的 chatgpt 字段里（官方 SDK 会原样保留）。
"""
from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import unquote

from .document import _asset_images, _sources, async_images, citations_of
from .messages import (
    Kind,
    author_name,
    content_type_of,
    is_final,
    is_image_gen,
    kind_of,
    metadata_of,
    recipient_of,
    role_of,
    text_of,
    thoughts_of,
    tool_name,
)
from .text import clean_text

PREFIX = {
    "message": "msg_",
    "reasoning": "rs_",
    "code_interpreter_call": "ci_",
    "web_search_call": "ws_",
    "image_generation_call": "ig_",
    "chatgpt_tool_call": "tc_",
}
CODE_TOOLS = ("python", "container.exec")
MAX_CODE = 20_000
MAX_LOGS = 20_000
_CITE_SPAN = re.compile(r"<Cite\b[^>]*>")
_CITE_KEY = re.compile(r"[\"'](turn\d+[a-z_]+\d+)[\"']")
_SANDBOX = re.compile(r"sandbox:(/mnt/data/[^\s)\"'<>\]]+)")
_DIGITS = re.compile(r"(\d+)")
_BOLD_TITLE = re.compile(r"^\*\*(.+?)\*\*(?:\n\n|$)", re.S)


def item_id(kind: str, node: str) -> str:
    return PREFIX[kind] + node


def node_of(any_id: str) -> str:
    """输出项编号 → 网页版消息编号（去掉前缀）。"""
    head, sep, rest = (any_id or "").partition("_")
    return rest if sep and head + "_" in PREFIX.values() else any_id


def container_id(conversation_id: str) -> str:
    return "cntr_" + conversation_id if conversation_id else ""


def conversation_of_container(cid: str) -> str:
    return cid[5:] if cid.startswith("cntr_") else ""


def container_file_id(path: str) -> str:
    return "cfile_" + base64.urlsafe_b64encode(path.encode()).decode().rstrip("=")


def path_of_container_file(fid: str) -> str:
    if not fid.startswith("cfile_"):
        return ""
    raw = fid[6:]
    try:
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return ""


def summary_text(title: str, text: str) -> str:
    """一段思考摘要写成 Responses 的样子：标题加粗，空一行接内容（官方的思考摘要也是这样）。"""
    if title and text:
        return "**" + title + "**\n\n" + text
    return "**" + title + "**" if title else text


def split_summary(text: str) -> tuple[str, str]:
    """summary_text → (标题, 内容)，给调用方用。"""
    match = _BOLD_TITLE.match(text or "")
    if not match:
        return "", (text or "").strip()
    return match.group(1).strip(), text[match.end():].strip()


def reply_text(msg: dict[str, Any]) -> str:
    return clean_text(text_of(msg)).strip("\n").rstrip()


@dataclass
class Projection:
    items: list[dict[str, Any]] = field(default_factory=list)
    thinking_seconds: int = 0
    tool_calls: int = 0
    title: str = ""


def project(messages: list[dict[str, Any]], *, conversation_id: str = "", final: bool = False,
            file_url: Callable[[str], str] | None = None) -> Projection:
    """一轮里的消息（按先后，不含提问）→ 输出项。final：这一轮已经结束（还在写的一律当写完）。"""
    out = Projection()
    open_code: dict[str, Any] | None = None
    open_search: dict[str, Any] | None = None
    open_image: dict[str, Any] | None = None
    open_tools: dict[str, dict[str, Any]] = {}
    seen_urls: set[str] = set()
    url = file_url or (lambda fid: "/v1/files/" + fid + "/content")
    cid = container_id(conversation_id)

    def done(msg: dict[str, Any]) -> bool:
        return final or is_final(msg)

    for msg in messages:
        if not msg:
            continue
        kind = kind_of(msg)
        node = str(msg.get("id") or "")
        meta = metadata_of(msg)
        in_reasoning = meta.get("reasoning_status") == "is_reasoning"
        if kind in (Kind.HIDDEN, Kind.USER, Kind.OTHER) or not node:
            continue
        if kind == Kind.RECAP:
            try:
                seconds = int(meta.get("finished_duration_sec") or 0)
            except (TypeError, ValueError):
                seconds = 0
            out.thinking_seconds = max(out.thinking_seconds, seconds)
            for item in reversed(out.items):
                if item["type"] == "reasoning":
                    item.setdefault("chatgpt", {})["duration_seconds"] = seconds
                    break
            continue
        if kind == Kind.THOUGHTS:
            thoughts = [t for t in thoughts_of(msg) if t["title"] or t["text"]]
            if not done(msg) and thoughts and not thoughts[-1]["text"]:
                thoughts = thoughts[:-1]   # 最后一段只有标题、还没有内容：标题可能还没写完，先不给
            out.items.append({
                "id": item_id("reasoning", node), "type": "reasoning",
                "summary": [{"type": "summary_text", "text": summary_text(t["title"], t["text"])} for t in thoughts],
                "status": "completed" if done(msg) else "in_progress",
            })
            continue
        if kind in (Kind.PREAMBLE, Kind.REPLY):
            text = reply_text(msg)
            if not text.strip():
                continue
            item: dict[str, Any] = {
                "id": item_id("message", node), "type": "message", "role": "assistant",
                "status": "completed" if done(msg) else "in_progress",
                "phase": "commentary" if kind == Kind.PREAMBLE else "final_answer",
                "content": [{"type": "output_text", "text": text, "annotations": [], "logprobs": []}],
            }
            if kind == Kind.REPLY and done(msg):
                item["content"][0]["annotations"] = annotations(msg, text, conversation_id)
                pictures = async_images(msg)
                if pictures:
                    item["chatgpt"] = {"async_images": pictures}
            out.items.append(item)
            continue
        if kind == Kind.TOOL_CALL:
            out.tool_calls += 1
            to = recipient_of(msg)
            if is_image_gen(msg):
                open_image = {"id": item_id("image_generation_call", node), "type": "image_generation_call",
                              "status": "generating", "result": None, "chatgpt": {"images": [], "title": ""}}
                out.items.append(open_image)
            elif to in CODE_TOOLS:
                code = str((msg.get("content") or {}).get("text") or text_of(msg) or "")
                open_code = {"id": item_id("code_interpreter_call", node), "type": "code_interpreter_call",
                             "status": "in_progress", "code": code[:MAX_CODE], "container_id": cid, "outputs": [],
                             "chatgpt": {"reasoning": in_reasoning, "images": [], "failed": False}}
                out.items.append(open_code)
            elif _is_web(to):
                open_search = _search_item(item_id("web_search_call", node), msg, in_reasoning)
                out.items.append(open_search)
            else:
                name = tool_name(msg)
                tool = {"id": item_id("chatgpt_tool_call", node), "type": "chatgpt_tool_call", "name": name,
                        "status": "completed" if final else "in_progress", "chatgpt": {"reasoning": in_reasoning}}
                open_tools[name] = tool
                out.items.append(tool)
            continue
        # 工具的输出：并进前面那一次调用
        ctype = content_type_of(msg)
        if ctype == "multimodal_text" and is_image_gen(msg):
            pictures = _asset_images(msg)
            if not pictures:
                continue
            target = open_image
            if target is None:
                target = {"id": item_id("image_generation_call", node), "type": "image_generation_call",
                          "status": "generating", "result": None, "chatgpt": {"images": [], "title": ""}}
                out.items.append(target)
            target["chatgpt"]["images"] = (target["chatgpt"]["images"] + pictures)[:8]
            target["chatgpt"]["title"] = str(meta.get("image_gen_title") or target["chatgpt"]["title"])[:200]
            target["status"] = "completed" if done(msg) else "generating"
            open_image = None
        elif ctype == "execution_output":
            target = open_code
            if target is None:
                target = {"id": item_id("code_interpreter_call", node), "type": "code_interpreter_call",
                          "status": "in_progress", "code": "", "container_id": cid, "outputs": [],
                          "chatgpt": {"reasoning": in_reasoning, "images": [], "failed": False}}
                out.items.append(target)
            _fill_code(target, msg, url)
            open_code = None
        elif _is_web(author_name(msg)):
            target = open_search
            if target is None:
                target = _search_item(item_id("web_search_call", node), {}, in_reasoning)
                out.items.append(target)
            _fill_search(target, msg, seen_urls)
            open_search = None
        else:
            tool = open_tools.pop(author_name(msg), None)
            if tool is not None:
                tool["status"] = "completed"

    if final:
        for item in out.items:
            if item["type"] in ("message", "reasoning", "chatgpt_tool_call", "web_search_call"):
                item["status"] = "completed"
            elif item["type"] == "code_interpreter_call" and item["status"] == "in_progress":
                item["status"] = "incomplete"
            elif item["type"] == "image_generation_call" and item["status"] == "generating":
                item["status"] = "completed" if item["chatgpt"]["images"] else "failed"
    return out


def _is_web(name: str) -> bool:
    return name in ("web", "browser", "web.run") or name.startswith("web.")


def _search_item(iid: str, msg: dict[str, Any], in_reasoning: bool) -> dict[str, Any]:
    queries: list[str] = []
    raw = str((msg.get("content") or {}).get("text") or text_of(msg) or "")
    try:
        body = json.loads(raw) if raw.strip().startswith("{") else {}
    except ValueError:
        body = {}
    for entry in (body.get("search_query") or []) if isinstance(body, dict) else []:
        if isinstance(entry, dict) and entry.get("q"):
            queries.append(str(entry["q"])[:300])
    action: dict[str, Any] = {"type": "search", "sources": []}
    if queries:
        action["query"] = queries[0]
        action["queries"] = queries
    return {"id": iid, "type": "web_search_call", "status": "searching", "action": action, "results": [],
            "chatgpt": {"reasoning": in_reasoning, "count": 0, "sources": []}}


def _fill_search(item: dict[str, Any], msg: dict[str, Any], seen: set[str]) -> None:
    meta = metadata_of(msg)
    sources = _sources(meta, seen)
    match = _DIGITS.search(str(meta.get("reasoning_title") or ""))
    item["action"]["sources"] = (item["action"].get("sources") or []) + [{"type": "url", "url": s["url"]} for s in sources]
    item["results"] = (item.get("results") or []) + [{"type": "text_result", "title": s["title"], "url": s["url"]} for s in sources]
    ext = item["chatgpt"]
    ext["sources"] = (ext["sources"] + sources)[:40]
    ext["count"] = int(match.group(1)) if match else len(ext["sources"])
    if meta.get("reasoning_status") == "is_reasoning":
        ext["reasoning"] = True
    item["status"] = "completed"


def _fill_code(item: dict[str, Any], msg: dict[str, Any], url: Callable[[str], str]) -> None:
    result = metadata_of(msg).get("aggregate_result") or {}
    if not isinstance(result, dict):
        result = {}
    if not item["code"]:
        item["code"] = str(result.get("code") or "")[:MAX_CODE]
    outputs = [x for x in result.get("messages") or [] if isinstance(x, dict)]
    if outputs:
        logs = "".join(str(x.get("text") or "") for x in outputs if x.get("message_type") == "stream")
    else:
        logs = str((msg.get("content") or {}).get("text") or "").replace("<<ImageDisplayed>>", "")
    logs = logs.strip("\n")[:MAX_LOGS]
    item["outputs"] = [{"type": "logs", "logs": logs}] if logs else []
    for entry in outputs:
        if entry.get("message_type") != "image" or len(item["chatgpt"]["images"]) >= 8:
            continue
        ref = str(entry.get("image_url") or "").split("://")[-1]
        if re.match(r"^file[-_][A-Za-z0-9]{8,64}$", ref):
            image = {"file_id": ref, "width": _int(entry.get("width")), "height": _int(entry.get("height"))}
            item["chatgpt"]["images"].append(image)
            item["outputs"].append({"type": "image", "url": url(ref)})
    status = result.get("status")
    failed = bool(status and status != "success")
    item["chatgpt"]["failed"] = failed
    item["status"] = "failed" if failed else "completed"


def annotations(msg: dict[str, Any], text: str, conversation_id: str = "") -> list[dict[str, Any]]:
    """正文里的 <Cite refs={[…]}/> → url_citation（每个来源一条，范围是整个标签）；sandbox: 链接 → container_file_citation。"""
    out: list[dict[str, Any]] = []
    if "<Cite" in text:
        sources = citations_of(msg, text)
        for tag in _CITE_SPAN.finditer(text):
            for key in _CITE_KEY.findall(tag.group(0)):
                source = sources.get(key)
                if not source:
                    continue
                ext: dict[str, Any] = {"ref": key, "site": source.get("site", "")}
                if source.get("date"):
                    ext["date"] = source["date"]
                out.append({"type": "url_citation", "start_index": tag.start(), "end_index": tag.end(),
                            "url": source["url"], "title": source.get("title", ""), "chatgpt": ext})
    if conversation_id and "sandbox:" in text:
        for link in _SANDBOX.finditer(text):
            path = link.group(1)
            out.append({"type": "container_file_citation", "start_index": link.start(), "end_index": link.end(),
                        "container_id": container_id(conversation_id), "file_id": container_file_id(path),
                        "filename": unquote(path.rsplit("/", 1)[-1]),
                        "chatgpt": {"path": unquote(path), "message_id": str(msg.get("id") or "")}})
    return out


def user_item(msg: dict[str, Any]) -> dict[str, Any] | None:
    """会话里的一句提问 → Responses 的输入消息（列会话内容时用）。"""
    node = str(msg.get("id") or "")
    if not node:
        return None
    content: list[dict[str, Any]] = []
    seen: set[str] = set()
    for part in (msg.get("content") or {}).get("parts") or []:
        if isinstance(part, dict) and part.get("content_type") == "image_asset_pointer":
            ref = str(part.get("asset_pointer") or "").split("://")[-1]
            if ref and ref not in seen:
                seen.add(ref)
                content.append({"type": "input_image", "file_id": ref, "image_url": None, "detail": "auto"})
    for attachment in metadata_of(msg).get("attachments") or []:
        if not isinstance(attachment, dict) or not attachment.get("id") or str(attachment["id"]) in seen:
            continue
        seen.add(str(attachment["id"]))
        if str(attachment.get("mimeType") or "").startswith("image/"):
            content.append({"type": "input_image", "file_id": str(attachment["id"]), "image_url": None, "detail": "auto"})
        else:
            content.append({"type": "input_file", "file_id": str(attachment["id"]), "filename": str(attachment.get("name") or "")})
    text = text_of(msg)
    if text:
        content.insert(0, {"type": "input_text", "text": text})
    return {"id": item_id("message", node), "type": "message", "role": "user", "status": "completed", "content": content}


def output_text(items: list[dict[str, Any]]) -> str:
    """回答正文：每条 final_answer 消息的字，中间空一行（和网页版接回一轮回答时拼的一样）。"""
    parts = []
    for item in items:
        if item.get("type") == "message" and item.get("phase") != "commentary":
            for part in item.get("content") or []:
                if part.get("type") == "output_text" and str(part.get("text") or "").strip():
                    parts.append(str(part["text"]).rstrip())
    return "\n\n".join(parts)


def output_files(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """输出项里的图片文件（代码解释器画的图、生成的图片）。"""
    found = []
    for item in items:
        for image in (item.get("chatgpt") or {}).get("images") or []:
            if isinstance(image, dict) and image.get("file_id"):
                found.append(image)
    return found


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
