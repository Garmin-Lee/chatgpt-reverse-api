"""测试用的假数据：照网页版对话流和会话文档的样子拼出来（不连 ChatGPT）。"""
from __future__ import annotations

import base64
import json
import struct
import zlib
from typing import Any

CID = "6789abcd-0000-4000-8000-000000000001"


def message(mid: str, role: str = "assistant", *, parts: list[Any] | None = None, ctype: str = "text",
            status: str = "in_progress", recipient: str = "all", end_turn: Any = None, metadata: dict[str, Any] | None = None,
            text: str | None = None, thoughts: list[dict[str, str]] | None = None, name: str | None = None,
            create_time: float | None = None) -> dict[str, Any]:
    content: dict[str, Any] = {"content_type": ctype}
    if thoughts is not None:
        content["thoughts"] = thoughts
    elif text is not None:
        content["text"] = text
    else:
        content["parts"] = list(parts if parts is not None else [""])
    return {
        "id": mid,
        "author": {"role": role, "name": name, "metadata": {}},
        "create_time": create_time,
        "content": content,
        "status": status,
        "end_turn": end_turn,
        "weight": 1.0,
        "metadata": metadata or {},
        "recipient": recipient,
    }


def add(c: int, msg: dict[str, Any], cid: str = CID) -> dict[str, Any]:
    return {"p": "", "o": "add", "v": {"message": msg, "conversation_id": cid, "error": None}, "c": c}


def append(text: str, path: str = "/message/content/parts/0") -> dict[str, Any]:
    return {"p": path, "o": "append", "v": text}


def more(text: str) -> dict[str, Any]:
    return {"v": text}


def done_patch(end_turn: bool = True, text: str | None = None) -> dict[str, Any]:
    ops: list[dict[str, Any]] = []
    if text is not None:
        ops.append({"p": "/message/content/parts/0", "o": "append", "v": text})
    ops += [
        {"p": "/message/status", "o": "replace", "v": "finished_successfully"},
        {"p": "/message/end_turn", "o": "replace", "v": end_turn},
        {"p": "/message/metadata", "o": "append", "v": {"is_complete": True, "finish_details": {"type": "stop"}}},
    ]
    return {"p": "", "o": "patch", "v": ops}


def head_events(cid: str = CID, question: str = "问题") -> list[Any]:
    """一轮开头：恢复令牌、版本、提问回显。"""
    user = message("user-1", "user", parts=[question], status="finished_successfully")
    return [
        {"type": "resume_conversation_token", "token": "tok", "conversation_id": cid},
        "v1",
        {"type": "input_message", "input_message": user, "conversation_id": cid},
    ]


def tail_events(cid: str = CID, title: str = "测试标题") -> list[Any]:
    return [
        {"type": "title_generation", "title": title, "conversation_id": cid},
        {"type": "message_stream_complete", "conversation_id": cid},
        {"type": "conversation_detail_metadata", "conversation_id": cid},
    ]


def simple_turn(chunks: list[str], *, cid: str = CID, reply_id: str = "reply-1", title: str = "测试标题") -> list[Any]:
    """最普通的一轮：开头 → 一条回答一点点写出来 → 写完 → 标题等尾巴。"""
    events: list[Any] = head_events(cid)
    events.append(add(1, message(reply_id, parts=[chunks[0]]), cid))
    for index, chunk in enumerate(chunks[1:]):
        events.append(append(chunk) if index == 0 else more(chunk))
    events.append({"type": "title_generation", "title": title, "conversation_id": cid})
    events.append(done_patch())
    events += tail_events(cid, title)[1:]
    return events


def frames(events: list[Any]) -> list[str]:
    """事件 → SSE 的 data 文本（上游实际发的就是这些 JSON 文本）。"""
    return [e if isinstance(e, str) and e == "[DONE]" else json.dumps(e, ensure_ascii=False) for e in events] + ["[DONE]"]


# ---- 会话文档 ----

def node(mid: str, msg: dict[str, Any] | None, parent: str | None, children: list[str]) -> dict[str, Any]:
    return {"id": mid, "message": msg, "parent": parent, "children": children}


def build_document(chain: list[tuple[str, dict[str, Any] | None]], *, title: str = "会话", extra: dict[str, Any] | None = None,
                   current: str | None = None) -> dict[str, Any]:
    """按顺序连成一条链（每个节点是上一个的孩子）；extra 里可以再挂别的分支节点。"""
    mapping: dict[str, Any] = {}
    previous: str | None = None
    for mid, msg in chain:
        mapping[mid] = node(mid, msg, previous, [])
        if previous:
            mapping[previous]["children"].append(mid)
        previous = mid
    for mid, item in (extra or {}).items():
        mapping[mid] = item
        parent = item.get("parent")
        if parent and parent in mapping:
            mapping[parent]["children"].append(mid)
    return {"title": title, "current_node": current or previous, "mapping": mapping, "conversation_id": CID}


# ---- 图片和令牌 ----

def png_bytes(width: int = 3, height: int = 2) -> bytes:
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def fake_jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return part({"alg": "none", "typ": "JWT"}) + "." + part(claims) + ".c2lnbmF0dXJl"


def access_token(email: str = "someone@example.com", exp: int = 4_102_444_800, plan: str = "plus") -> str:
    return fake_jwt({
        "exp": exp,
        "https://api.openai.com/profile": {"email": email},
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan, "chatgpt_account_id": "acct-1"},
        "client_id": "app_test",
    })
