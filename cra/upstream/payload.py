"""拼网页版 POST /backend-api/conversation 的请求体。"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from ..protocol.proof import timezone_info
from ..protocol.models import normalize_effort  # 网页版的 5 档：min / standard / extended / xhigh / max


@dataclass
class Attachment:
    """已经传到 ChatGPT 上的文件（上传接口返回的）。"""

    file_id: str
    name: str = "file"
    mime: str = "application/octet-stream"
    size: int = 0
    width: int = 0
    height: int = 0

    @property
    def is_image(self) -> bool:
        return self.mime.startswith("image/") and self.width > 0 and self.height > 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Attachment":
        def num(key: str) -> int:
            try:
                return int(raw.get(key) or 0)
            except (TypeError, ValueError):
                return 0
        return cls(
            file_id=str(raw.get("file_id") or raw.get("id") or ""),
            name=str(raw.get("name") or "file")[:200],
            mime=str(raw.get("mime") or raw.get("mime_type") or "application/octet-stream"),
            size=num("size"),
            width=num("width"),
            height=num("height"),
        )


@dataclass
class OutgoingMessage:
    role: str
    text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    # 还没传的文件 (字节, 文件名, mime)：发送前用选中的账号先传上去（同一个文件只能在自己账号的会话里用）
    uploads: list[tuple[bytes, str, str]] = field(default_factory=list)
    # 已经在 ChatGPT 上、但不知道大小宽高的文件编号：发送前用选中的账号取回来量一下（不重新上传）
    refs: list[str] = field(default_factory=list)

    def to_upstream(self) -> dict[str, Any]:
        images = [a for a in self.attachments if a.is_image]
        message: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "author": {"role": self.role},
        }
        if images:
            parts: list[Any] = [{
                "content_type": "image_asset_pointer",
                "asset_pointer": "file-service://" + a.file_id,
                "size_bytes": a.size,
                "width": a.width,
                "height": a.height,
            } for a in images]
            if self.text:
                parts.append(self.text)
            message["content"] = {"content_type": "multimodal_text", "parts": parts}
        else:
            message["content"] = {"content_type": "text", "parts": [self.text]}
        if self.attachments:
            meta_items = []
            for a in self.attachments:
                item: dict[str, Any] = {"id": a.file_id, "name": a.name, "mimeType": a.mime, "size": a.size}
                if a.is_image:
                    item.update({"width": a.width, "height": a.height})
                meta_items.append(item)
            message["metadata"] = {"attachments": meta_items}
        return message




def conversation_payload(
    messages: list[OutgoingMessage],
    *,
    model: str = "auto",
    conversation_id: str = "",
    parent_message_id: str = "",
    temporary: bool = False,
    effort: str = "",
    service_tier: str = "",
    timezone_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    offset, _ = timezone_info(timezone_name)
    payload: dict[str, Any] = {
        "action": "next",
        "messages": [m.to_upstream() for m in messages],
        "model": model or "auto",
        "parent_message_id": parent_message_id or str(uuid.uuid4()),
        "conversation_mode": {"kind": "primary_assistant"},
        "conversation_origin": None,
        "history_and_training_disabled": bool(temporary),
        "force_paragen": False,
        "force_paragen_model_slug": "",
        "force_rate_limit": False,
        "force_use_sse": True,
        "reset_rate_limits": False,
        "suggestions": [],
        "supported_encodings": ["v1"],
        "system_hints": [],
        "timezone": timezone_name,
        "timezone_offset_min": -offset,
        "websocket_request_id": str(uuid.uuid4()),
        "client_contextual_info": {
            "is_dark_mode": False,
            "time_since_loaded": 60,
            "page_height": 960,
            "page_width": 1512,
            "pixel_ratio": 2,
            "screen_height": 982,
            "screen_width": 1512,
        },
    }
    if conversation_id:
        payload["conversation_id"] = conversation_id
    level = normalize_effort(effort)
    if level:
        payload["thinking_effort"] = level
    if service_tier in ("fast", "ultrafast"):     # 网页滑杆上的闪电（快速，用量更高）
        payload["service_tier"] = service_tier
    return payload
