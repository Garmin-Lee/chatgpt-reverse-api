"""接口测试用的假上游：代替真的 ChatGPT 客户端，按脚本回答，记下收到的请求。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from cra.config import Settings
from cra.protocol.media import image_size
from cra.store import Store
from cra.upstream.errors import UpstreamError
from cra.web.app import create_app
from samples import access_token, frames, simple_turn

ADMIN_KEY = "test-admin-key-0123456789"

Script = Callable[[dict[str, Any], "FakeClient"], list[str]]


@dataclass
class FakeUpstream:
    """所有账号共用的假 ChatGPT。scripts 按调用顺序取；取完了就一直用最后一个。"""

    scripts: list[Script] = field(default_factory=list)
    conversations: dict[str, dict[str, Any]] = field(default_factory=dict)
    files: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    sandbox: dict[tuple[str, str, str], tuple[bytes, str, str]] = field(default_factory=dict)
    payloads: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)
    clients: list["FakeClient"] = field(default_factory=list)
    calls: int = 0

    def next_script(self) -> Script:
        if not self.scripts:
            return lambda payload, client: frames(simple_turn(["默认", "回答"]))
        index = min(self.calls, len(self.scripts) - 1)
        self.calls += 1
        return self.scripts[index]


class FakeClient:
    def __init__(self, upstream: FakeUpstream, account: dict[str, Any], proxy: str) -> None:
        self.upstream = upstream
        self.account_id = account["id"]
        self.access_token = account["access_token"]
        self.proxy = proxy
        self.last_used = 0.0
        self.closed = False
        upstream.clients.append(self)

    async def stream_conversation(self, payload: dict[str, Any]):
        self.upstream.payloads.append((self.account_id, payload))
        script = self.upstream.next_script()
        for data in script(payload, self):
            if isinstance(data, (int, float)):   # 脚本里的数字：停一会儿（测取消、后台用）
                await asyncio.sleep(data)
                continue
            yield data

    async def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        doc = self.upstream.conversations.get(conversation_id)
        if doc is None:
            raise UpstreamError("gone", "会话不在了", status=404)
        return doc

    async def hide_conversation(self, conversation_id: str) -> None:
        self.upstream.hidden.append(conversation_id)

    async def upload(self, data: bytes, name: str, mime: str = "") -> dict[str, Any]:
        file_id = "file-%012d" % (len(self.upstream.files) + 1)
        self.upstream.files[file_id] = (data, mime or "application/octet-stream")
        width, height = image_size(data)
        return {"file_id": file_id, "name": name, "mime": mime, "size": len(data), "width": width, "height": height}

    async def download(self, file_id: str, conversation_id: str = "") -> tuple[bytes, str]:
        if file_id not in self.upstream.files:
            raise UpstreamError("not_found", "没有这个文件", status=404)
        return self.upstream.files[file_id]

    async def download_sandbox(self, conversation_id: str, message_id: str, path: str) -> tuple[bytes, str, str]:
        hit = self.upstream.sandbox.get((conversation_id, message_id, path))
        if hit is None:
            raise UpstreamError("gone", "文件已经不在了", status=404)
        return hit

    async def fetch_public(self, url: str, *, accept: str = "image/*", limit: int = 0) -> tuple[bytes, str]:
        return b"\x89PNG\r\n\x1a\nfake", "image/png"

    async def account_info(self) -> dict[str, Any]:
        return {"email": "checked@example.com", "plan": "plus", "default_model": "gpt-test"}

    async def quota(self):
        import time
        return {"checked": int(time.time()), "windows": [], "astra": True}

    async def models(self) -> list[dict[str, Any]]:
        return [{"slug": "gpt-test", "title": "GPT Test"}, {"slug": "auto", "title": "Auto"}]

    async def close(self) -> None:
        self.closed = True


@dataclass
class Harness:
    client: TestClient
    store: Store
    upstream: FakeUpstream
    settings: Settings

    def add_account(self, email: str = "a@example.com", **values: Any) -> dict[str, Any]:
        return self.store.add_account({"access_token": access_token(email), "email": email, "label": email,
                                       "expires_at": 4_102_444_800, **values})

    def api_key(self, name: str = "测试") -> str:
        _, secret = self.store.create_key(name)
        return secret

    def login(self) -> None:
        response = self.client.post("/admin/api/login", json={"key": ADMIN_KEY})
        assert response.status_code == 200, response.text

    def admin(self, method: str, path: str, **kwargs: Any):
        headers = kwargs.pop("headers", {})
        headers.setdefault("X-CRA-Admin", "1")
        return self.client.request(method, "/admin/api" + path, headers=headers, **kwargs)


@pytest.fixture
def harness(tmp_path):
    settings = Settings(data_dir=tmp_path, admin_key=ADMIN_KEY, static_api_keys=["env-key-abcdefghijklmnop"])
    store = Store(":memory:")
    upstream = FakeUpstream()
    app = create_app(settings, store=store, client_factory=lambda account, proxy, profile, tz: FakeClient(upstream, account, proxy),
                     background=False)
    with TestClient(app) as client:
        yield Harness(client=client, store=store, upstream=upstream, settings=settings)
