"""判断一条网页版消息是什么：给用户看的回答、调用工具、工具输出、思考……

网页版一轮回答里通常有好几条消息，只有“写给所有人（recipient 为 all）的正文”才是回答本身：

    assistant  content_type=thoughts                     思考过程（思考摘要）
    assistant  content_type=text  is_thinking_preamble    思考前的开场白（“我会先查一下……”）
    assistant  recipient=python   content_type=code       调用工具：写给 Python 的代码
    tool       content_type=execution_output              工具的输出
    assistant  content_type=reasoning_recap               “思考了 12 秒”
    assistant  content_type=text  recipient=all           回答
"""
from __future__ import annotations

from enum import Enum
from typing import Any


class Kind(str, Enum):
    USER = "user"
    REPLY = "reply"
    TOOL_CALL = "tool_call"
    TOOL_OUTPUT = "tool_output"
    THOUGHTS = "thoughts"
    RECAP = "recap"
    PREAMBLE = "preamble"
    HIDDEN = "hidden"
    OTHER = "other"


REPLY_TYPES = {"text", "multimodal_text"}
TOOL_CONTENT_TYPES = {"code", "execution_output", "tether_browsing_code", "tether_quote", "system_error"}
FINAL_STATUSES = {"finished_successfully", "finished_partial_completion"}


def role_of(msg: dict[str, Any]) -> str:
    return str((msg.get("author") or {}).get("role") or "").lower()


def author_name(msg: dict[str, Any]) -> str:
    return str((msg.get("author") or {}).get("name") or "")


def content_type_of(msg: dict[str, Any]) -> str:
    return str((msg.get("content") or {}).get("content_type") or "").lower()


def recipient_of(msg: dict[str, Any]) -> str:
    value = str(msg.get("recipient") or "").strip()
    return "all" if value.lower() in ("", "all") else value


def metadata_of(msg: dict[str, Any]) -> dict[str, Any]:
    meta = msg.get("metadata")
    return meta if isinstance(meta, dict) else {}


def is_hidden(msg: dict[str, Any]) -> bool:
    return bool(metadata_of(msg).get("is_visually_hidden_from_conversation"))


def kind_of(msg: dict[str, Any]) -> Kind:
    if not msg:
        return Kind.OTHER
    role, ctype, to = role_of(msg), content_type_of(msg), recipient_of(msg)
    if is_hidden(msg):
        return Kind.HIDDEN
    if role == "user":
        return Kind.USER
    if role == "tool":
        return Kind.TOOL_OUTPUT
    if role != "assistant":
        return Kind.OTHER
    if to != "all" or ctype in TOOL_CONTENT_TYPES:
        return Kind.TOOL_CALL
    if ctype == "thoughts":
        return Kind.THOUGHTS
    if ctype == "reasoning_recap":
        return Kind.RECAP
    if metadata_of(msg).get("is_thinking_preamble_message"):
        return Kind.PREAMBLE
    if ctype in REPLY_TYPES:
        return Kind.REPLY
    return Kind.OTHER


# 生成图片的工具：网页版给它起了个打乱的名字（recipient / author.name 是 t2uay3k.sj1i4kz），元数据里带 image_gen_* 字段
IMAGE_GEN_TOOLS = {"t2uay3k.sj1i4kz", "image_gen", "image_gen.text2im", "dalle.text2im"}


def is_image_gen(msg: dict[str, Any]) -> bool:
    if any(str(k).startswith("image_gen") for k in metadata_of(msg)):
        return True
    name = recipient_of(msg) if role_of(msg) == "assistant" else author_name(msg)
    return name in IMAGE_GEN_TOOLS


def tool_name(msg: dict[str, Any]) -> str:
    if is_image_gen(msg):
        return "image_gen"
    to = recipient_of(msg)
    if to != "all":
        return to
    return author_name(msg) or content_type_of(msg) or "tool"


def text_of(msg: dict[str, Any]) -> str:
    """消息里的文字部分（多模态消息里的图片指针跳过）。"""
    content = msg.get("content") or {}
    parts = content.get("parts")
    if isinstance(parts, list):
        return "".join(p for p in parts if isinstance(p, str))
    text = content.get("text")
    return text if isinstance(text, str) else ""


def is_final(msg: dict[str, Any]) -> bool:
    return str(msg.get("status") or "") in FINAL_STATUSES


def ends_turn(msg: dict[str, Any]) -> bool:
    return str(msg.get("status") or "") == "finished_successfully" and msg.get("end_turn") is True


def thoughts_of(msg: dict[str, Any]) -> list[dict[str, str]]:
    out = []
    for item in (msg.get("content") or {}).get("thoughts") or []:
        if isinstance(item, dict):
            out.append({
                "title": str(item.get("summary") or "").strip(),
                "text": str(item.get("content") or "").strip(),
            })
    return out
