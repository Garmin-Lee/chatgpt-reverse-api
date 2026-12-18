"""OpenAI 兼容接口和原生接口：密钥校验、流式与非流式、图片、换账号、接着问、文件、接回回答。"""
from __future__ import annotations

import base64
import json

from cra.upstream.errors import UpstreamError
from samples import CID, add, done_patch, frames, head_events, message, png_bytes, simple_turn, tail_events


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + key}


def sse_events(text: str) -> list[tuple[str, str]]:
    out = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        event, data = "", []
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data.append(line[6:])
        if data:
            out.append((event, "\n".join(data)))
    return out


# ---- 密钥 ----


def test_key_required(harness):
    harness.add_account()
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    r = harness.client.post("/v1/chat/completions", json=body)
    assert r.status_code == 401 and r.json()["error"]["code"] == "missing_key"
    r = harness.client.post("/v1/chat/completions", json=body, headers=bearer("sk-wrong"))
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_key"
    assert set(r.json()["error"]) == {"code", "message", "type"}
    # 环境变量里的密钥、后台建的密钥（也可以放在 X-API-Key 里）都能用
    assert harness.client.get("/v1/models", headers=bearer("env-key-abcdefghijklmnop")).status_code == 200
    secret = harness.api_key()
    assert harness.client.get("/v1/models", headers={"X-API-Key": secret}).status_code == 200
    key_id = harness.store.keys()[0]["id"]
    harness.store.update_key(key_id, enabled=False)
    assert harness.client.get("/v1/models", headers=bearer(secret)).status_code == 401


def test_keys_are_stored_hashed(harness):
    secret = harness.api_key()
    rows = harness.store._rows("SELECT * FROM api_keys")
    assert secret not in json.dumps(rows)


# ---- /v1/chat/completions ----


def test_chat_non_stream(harness):
    harness.add_account()
    harness.upstream.scripts = [lambda payload, client: frames(simple_turn(["你好", "，", "世界"]))]
    secret = harness.api_key()
    r = harness.client.post("/v1/chat/completions", headers=bearer(secret), json={
        "model": "gpt-test", "messages": [{"role": "system", "content": "简短回答"}, {"role": "user", "content": "打个招呼"}]})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["object"] == "chat.completion"
    assert data["choices"][0]["message"] == {"role": "assistant", "content": "你好，世界"}
    assert data["choices"][0]["finish_reason"] == "stop"
    assert data["usage"]["completion_tokens"] > 0
    _, payload = harness.upstream.payloads[0]
    assert payload["history_and_training_disabled"] is True       # 默认临时会话
    assert [m["author"]["role"] for m in payload["messages"]] == ["system", "user"]
    assert payload["model"] == "gpt-test"
    calls, total = harness.store.calls()
    assert total == 1 and calls[0]["ok"] == 1 and calls[0]["out_chars"] == 5 and calls[0]["endpoint"] == "chat.completions"


def test_chat_non_stream_applies_rewrites(harness):
    harness.add_account()
    events = head_events()
    events.append(add(1, message("reply-1", parts=["草稿 [1"])))
    events.append({"p": "/message/content/parts/0", "o": "replace", "v": "草稿定稿"})
    events.append(done_patch())
    harness.upstream.scripts = [lambda payload, client: frames(events)]
    r = harness.client.post("/v1/chat/completions", headers=bearer(harness.api_key()),
                            json={"messages": [{"role": "user", "content": "x"}], "store": True})
    assert r.json()["choices"][0]["message"]["content"] == "草稿定稿"
    assert harness.upstream.payloads[0][1]["history_and_training_disabled"] is False


def test_chat_stream(harness):
    harness.add_account()
    harness.upstream.scripts = [lambda payload, client: frames(simple_turn(["流", "式", "回答"]))]
    with harness.client.stream("POST", "/v1/chat/completions", headers=bearer(harness.api_key()),
                               json={"messages": [{"role": "user", "content": "x"}], "stream": True,
                                     "stream_options": {"include_usage": True}}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        body = r.read().decode()
    events = sse_events(body)
    assert events[-1][1] == "[DONE]"
    chunks = [json.loads(d) for _, d in events[:-1]]
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
    assert text == "流式回答"
    finals = [c for c in chunks if c["choices"] and c["choices"][0]["finish_reason"] == "stop"]
    assert len(finals) == 1
    assert chunks[-1]["usage"]["total_tokens"] > 0
    calls, _ = harness.store.calls()
    assert calls[0]["ok"] == 1 and calls[0]["stream"] == 1


def test_chat_image_is_uploaded_to_the_same_account(harness):
    account = harness.add_account()
    png = png_bytes(4, 3)
    url = "data:image/png;base64," + base64.b64encode(png).decode()
    r = harness.client.post("/v1/chat/completions", headers=bearer(harness.api_key()), json={"messages": [
        {"role": "user", "content": [{"type": "text", "text": "这是什么"}, {"type": "image_url", "image_url": {"url": url}}]}]})
    assert r.status_code == 200, r.text
    account_id, payload = harness.upstream.payloads[0]
    assert account_id == account["id"]
    content = payload["messages"][0]["content"]
    assert content["content_type"] == "multimodal_text"
    pointer = content["parts"][0]
    assert pointer["width"] == 4 and pointer["height"] == 3
    file_id = pointer["asset_pointer"].removeprefix("file-service://")
    assert harness.upstream.files[file_id][0] == png
    r = harness.client.post("/v1/chat/completions", headers=bearer(harness.api_key()), json={"messages": [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_image"


def test_no_account(harness):
    r = harness.client.post("/v1/chat/completions", headers=bearer(harness.api_key()),
                            json={"messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 503 and r.json()["error"]["code"] == "no_account"
    calls, _ = harness.store.calls()
    assert calls[0]["ok"] == 0 and calls[0]["error_code"] == "no_account"


def test_switches_account_when_rate_limited(harness):
    first = harness.add_account("first@example.com")
    second = harness.add_account("second@example.com")

    def limited(payload, client):
        raise UpstreamError("rate_limited", "额度用完", status=429, retry_after=600)

    harness.upstream.scripts = [limited, lambda payload, client: frames(simple_turn(["换了", "账号"]))]
    r = harness.client.post("/v1/chat/completions", headers=bearer(harness.api_key()),
                            json={"messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == "换了账号"
    used = [account_id for account_id, _ in harness.upstream.payloads]
    assert used == [first["id"], second["id"]]
    cooled = harness.store.account(first["id"])
    assert cooled["status"] == "cooling" and cooled["cooldown_until"] > 0 and cooled["failure"] == 1
    assert harness.store.account(second["id"])["success"] == 1


def test_model_picker_presets(harness, monkeypatch):
    from conftest import FakeClient
    from cra.upstream.client import ChatGPTClient
    async def catalog(self, *args, **kwargs):
        return {"versions": [{"id": "latest", "enabled": True, "intelligence_presets": [
            {"id": 0, "model_slug": "instant", "title": "即时", "preset_type": "available"},
            {"id": 1, "model_slug": "instant", "title": "未开放", "preset_type": "unavailable"}]}],
            "models": [{"slug": "instant"}, {"slug": "gpt-6.3-astra-wm", "thinking_efforts": [
                {"thinking_effort": "standard", "short_label": "标准"}]}]}
    harness.add_account()
    monkeypatch.setattr(FakeClient, "_json", catalog, raising=False)
    monkeypatch.setattr(FakeClient, "models", ChatGPTClient.models)
    data = harness.client.get("/v1/models", headers=bearer(harness.api_key())).json()["data"]
    assert data[0]["id"] == "auto" and data[0]["title"] == "Auto"
    assert [p["label"] for p in data[1]["presets"]] == ["即时"]
    assert data[2]["thinking_efforts"] == ["min", "standard", "max"]
    assert data[2]["effort_labels"]["max"] == "最高"


def test_max_handoff(harness):
    harness.add_account()
    def answer(payload, client):
        assert payload["thinking_effort"] == "max"
        q = payload["messages"][-1]["id"]
        harness.upstream.conversations[CID] = {"current_node": "reply", "mapping": {
            q: {"id": q, "children": ["reply"], "message": message(q, "user", parts=["问题"])},
            "reply": {"id": "reply", "parent": q, "children": [], "message": message(
                "reply", parts=["17"], status="finished_successfully", end_turn=True)}}}
        return frames([{"type": "stream_handoff", "conversation_id": CID}])
    harness.upstream.scripts = [answer]
    result = harness.client.post("/v1/chat/completions", headers=bearer(harness.api_key()), json={
        "messages": [{"role": "user", "content": "问题"}], "store": True,
        "model": "gpt-6.3-astra-wm", "reasoning_effort": "max"})
    assert result.json()["choices"][0]["message"]["content"] == "17"


def test_account_quota_and_sol(harness, monkeypatch):
    from conftest import FakeClient
    from cra.upstream.client import ChatGPTClient
    calls = []
    async def usage(self, *args, **kwargs):
        calls.append(1)
        return {"email": "secret", "credits": {"balance": 0},
                "rate_limit": {"primary_window": {"limit_window_seconds": 18000, "used_percent": 21},
                               "secondary_window": {"limit_window_seconds": 604800, "used_percent": 100}},
                "model_usage": {"gpt-6-astra": {"available": False}}}
    monkeypatch.setattr(FakeClient, "_json", usage, raising=False)
    monkeypatch.setattr(FakeClient, "quota", ChatGPTClient.quota)
    account = harness.add_account()
    url = "/accounts/" + account["id"] + "/quota"
    assert harness.client.get("/admin/api" + url).status_code == 401
    harness.login()
    quota = harness.admin("GET", url).json()
    assert [w["remaining"] for w in quota["windows"]] == [79, 0]
    assert quota["balance"] == 0 and "email" not in quota
    harness.store.set_setting("model_choice", '["gpt-6.3-astra-wm","min"]')
    headers = bearer(harness.api_key())
    sol = "gpt-6.2-sol-wm"
    assert harness.client.get("/v1/models/default?fallback_model=" + sol, headers=headers).json()["model"] == sol
    harness.client.post("/api/chat", headers=headers, json={"text": "x", "fallback_model": sol})
    assert harness.upstream.payloads[-1][1]["model"] == sol
    assert len(calls) == 1


def test_astra_cap_and_recovery(harness):
    accounts = [harness.add_account(f"test{i}@example.com") for i in range(4)]
    headers = bearer(harness.api_key())
    def capped(payload, client):
        raise UpstreamError("model_quota", "cap", retry_after=600)
    def answer(payload, client):
        return frames(simple_turn(["好了"]))
    harness.upstream.scripts = [capped] * 4 + [answer] * 3
    body = {"model": "gpt-6.3-astra-wm", "reasoning_effort": "min", "messages": [{"role": "user", "content": "x"}]}
    result = harness.client.post("/v1/chat/completions", headers=headers, json=body)
    assert result.json()["model"] == "gpt-6-2-instant"
    sent = harness.upstream.payloads
    assert len({a for a, _ in sent[:4]}) == 4
    assert all(p["thinking_effort"] == "min" for _, p in sent[:4])
    assert "thinking_effort" not in sent[-1][1]
    harness.client.post("/api/chat", headers=headers, json={"model": body["model"], "text": "x", "account": accounts[0]["id"]})
    assert sent[-1][0] == accounts[0]["id"] and sent[-1][1]["model"] == "gpt-6-2-instant"
    harness.store.set_setting("astra_until:" + accounts[1]["id"], "0")
    result = harness.client.post("/v1/chat/completions", headers=headers, json=body)
    assert result.json()["model"] == body["model"] and sent[-1][0] == accounts[1]["id"]


def test_error_after_output_is_reported_in_stream(harness):
    harness.add_account()

    def broken(payload, client):
        events = head_events()
        events.append(add(1, message("reply-1", parts=["写了一点"])))
        events.append({"type": "moderation", "moderation_response": {"blocked": True}, "conversation_id": CID})
        return [json.dumps(e, ensure_ascii=False) for e in events]

    harness.upstream.scripts = [broken]
    with harness.client.stream("POST", "/v1/chat/completions", headers=bearer(harness.api_key()),
                               json={"messages": [{"role": "user", "content": "x"}], "stream": True}) as r:
        body = r.read().decode()
    events = sse_events(body)
    assert any("content_blocked" in d for _, d in events)
    assert events[-1][1] == "[DONE]"


def test_saved_model_is_shared_and_explicit_model_wins(harness):
    harness.add_account()
    harness.login()
    headers = bearer(harness.api_key())
    choice = ["gpt-test", ""]
    assert harness.admin("PUT", "/settings", json={"model_choice": choice}).json()["model_choice"] == choice
    assert harness.admin("PUT", "/settings", json={"model_choice": ["gpt-test", "min"]}).status_code == 400
    assert harness.client.get("/v1/models/default", headers=headers).json()["model"] == "gpt-test"
    assert harness.client.get("/v1/models/default?model=auto", headers=headers).json()["model"] == "auto"
    harness.client.post("/api/chat", headers=headers, json={"text": "x"})
    body = {"messages": [{"role": "user", "content": "x"}]}
    harness.client.post("/v1/chat/completions", headers=headers, json=body)
    harness.client.post("/v1/chat/completions", headers=headers, json={**body, "model": "auto"})
    assert [p["model"] for _, p in harness.upstream.payloads] == ["gpt-test", "gpt-test", "auto"]


def test_models(harness):
    harness.add_account()
    r = harness.client.get("/v1/models", headers=bearer(harness.api_key()))
    ids = [m["id"] for m in r.json()["data"]]
    assert ids == ["auto", "gpt-test"]


# ---- 原生接口 ----


def tool_turn(payload, client):
    events = head_events()
    events.append(add(1, message("call-1", ctype="code", text="print(1)", recipient="python")))
    events.append(add(2, message("reply-1", parts=["算完了"])))
    events.append({"type": "title_generation", "title": "算数", "conversation_id": CID})
    events.append(done_patch())
    return frames(events + tail_events(title="算数"))


def test_native_chat_events(harness):
    account = harness.add_account()
    harness.upstream.scripts = [tool_turn]
    with harness.client.stream("POST", "/api/chat", headers=bearer(harness.api_key()), json={"text": "算一下"}) as r:
        assert r.status_code == 200
        body = r.read().decode()
    events = sse_events(body)
    names = [e for e, _ in events]
    assert names[0] == "conversation" and names[-1] == "done"
    assert "tool" in names and "title" in names
    conversation = json.loads(events[0][1])
    assert conversation == {"conversation_id": CID, "account": account["id"]}
    text = "".join(json.loads(d)["delta"] for e, d in events if e == "text")
    assert text == "算完了"
    done = json.loads(events[-1][1])
    assert done["conversation_id"] == CID and done["message_id"] == "reply-1" and done["end_turn"] is True
    assert done["account"] == account["id"] and done["tool_calls"] == 1 and done["title"] == "算数"
    _, payload = harness.upstream.payloads[0]
    assert payload["history_and_training_disabled"] is False      # 原生接口默认正常会话


def test_native_follow_up(harness):
    account = harness.add_account()
    other = harness.add_account("b@example.com")
    key = harness.api_key()
    r = harness.client.post("/api/chat", headers=bearer(key), json={"text": "接着问", "conversation_id": CID})
    assert r.status_code == 400 and r.json()["error"]["code"] == "account_required"
    harness.upstream.conversations[CID] = {"current_node": "reply-9", "mapping": {}}
    with harness.client.stream("POST", "/api/chat", headers=bearer(key),
                               json={"text": "接着问", "conversation_id": CID, "account": other["id"]}) as r:
        r.read()
    account_id, payload = harness.upstream.payloads[0]
    assert account_id == other["id"] and account_id != account["id"]
    assert payload["conversation_id"] == CID and payload["parent_message_id"] == "reply-9"
    # 指定的账号出错时不换账号
    harness.store.update_account(other["id"], {"enabled": 0})
    r = harness.client.post("/api/chat", headers=bearer(key),
                            json={"text": "再问", "conversation_id": CID, "account": other["id"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "account_unavailable"


def test_native_turn_extras_delete(harness):
    account = harness.add_account()
    key = harness.api_key()
    harness.upstream.conversations[CID] = {
        "title": "标题", "current_node": "a",
        "mapping": {
            "q": {"id": "q", "parent": None, "children": ["a"],
                  "message": message("q", "user", parts=["问"], status="finished_successfully", create_time=1)},
            "a": {"id": "a", "parent": "q", "children": [],
                  "message": message("a", parts=["答完了"], status="finished_successfully", end_turn=True, create_time=2)},
        },
    }
    r = harness.client.get("/api/conversations/%s/turn" % CID, headers=bearer(key), params={"account": account["id"]})
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "done" and data["text"] == "答完了" and data["message_id"] == "a"
    r = harness.client.get("/api/conversations/%s/extras" % CID, headers=bearer(key),
                           params={"account": account["id"], "steps": 1})
    assert r.json()["current_node"] == "a" and r.json()["messages"][0]["message_id"] == "a"
    r = harness.client.get("/api/conversations/missing-conversation/turn", headers=bearer(key), params={"account": account["id"]})
    assert r.status_code == 410
    r = harness.client.delete("/api/conversations/%s" % CID, headers=bearer(key), params={"account": account["id"]})
    assert r.json() == {"ok": True} and harness.upstream.hidden == [CID]
    r = harness.client.get("/api/conversations/bad!id/turn", headers=bearer(key), params={"account": account["id"]})
    assert r.status_code == 400


def test_files_upload_download(harness):
    account = harness.add_account()
    key = harness.api_key()
    png = png_bytes(2, 2)
    r = harness.client.post("/api/files", headers=bearer(key), json={"data": base64.b64encode(png).decode(), "name": "a.png"})
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["account"] == account["id"] and info["width"] == 2 and info["mime"] == "image/png"
    r = harness.client.get("/api/files/" + info["file_id"], headers=bearer(key), params={"account": account["id"]})
    assert r.status_code == 200 and r.content == png and r.headers["content-type"] == "image/png"
    raw = harness.client.post("/api/files", headers={**bearer(key), "Content-Type": "application/pdf"},
                              params={"name": "x.pdf"}, content=b"%PDF-1.4 test")
    assert raw.status_code == 200 and raw.json()["mime"] == "application/pdf"
    assert harness.client.get("/api/files/not-a-file", headers=bearer(key)).status_code == 400
    # 带着文件发消息：附件进了请求体
    with harness.client.stream("POST", "/api/chat", headers=bearer(key),
                               json={"text": "看图", "files": [info], "account": account["id"]}) as r:
        r.read()
    content = harness.upstream.payloads[0][1]["messages"][0]["content"]
    assert content["parts"][0]["asset_pointer"] == "file-service://" + info["file_id"]


def test_assets(harness):
    harness.add_account()
    key = harness.api_key()
    r = harness.client.get("/api/assets/image", headers=bearer(key), params={"url": "https://evil.example/a.png"})
    assert r.status_code == 400
    r = harness.client.get("/api/assets/image", headers=bearer(key), params={"url": "https://images.openai.com/a.png"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert harness.client.get("/api/assets/favicon", headers=bearer(key), params={"domain": "example.com"}).status_code == 200
    assert harness.client.get("/api/assets/favicon", headers=bearer(key), params={"domain": "../etc"}).status_code == 400


def test_usable_accounts_hide_tokens(harness):
    harness.add_account()
    r = harness.client.get("/api/accounts", headers=bearer(harness.api_key()))
    assert set(r.json()["accounts"][0]) == {"id", "label", "plan"}


def test_healthz(harness):
    harness.add_account()
    assert harness.client.get("/healthz").json()["usable_accounts"] == 1


def test_native_sandbox_download(harness):
    account = harness.add_account()
    key = harness.api_key()
    harness.upstream.conversations[CID] = {
        "title": "标题", "current_node": "a",
        "mapping": {
            "q": {"id": "q", "parent": None, "children": ["a"],
                  "message": message("q", "user", parts=["做个文件"], status="finished_successfully", create_time=1)},
            "a": {"id": "a", "parent": "q", "children": [],
                  "message": message("a", parts=["[下载](sandbox:/mnt/data/%E8%A1%A8.csv)"], status="finished_successfully",
                                     end_turn=True, create_time=2)},
        },
    }
    harness.upstream.sandbox[(CID, "a", "/mnt/data/表.csv")] = (b"x,y\n1,2\n", "text/csv", "表.csv")
    url = "/api/conversations/%s/sandbox" % CID
    r = harness.client.get(url, headers=bearer(key), params={"account": account["id"], "path": "/mnt/data/%E8%A1%A8.csv"})
    assert r.status_code == 200, r.text
    assert r.content == b"x,y\n1,2\n" and r.headers["content-type"].startswith("text/csv")
    assert "filename*=UTF-8''%E8%A1%A8.csv" in r.headers["content-disposition"]
    r = harness.client.get(url, headers=bearer(key), params={"account": account["id"], "path": "/mnt/data/别的.csv"})
    assert r.status_code == 404
    for bad in ["/etc/passwd", "/mnt/data/../x", "mnt/data/a"]:
        assert harness.client.get(url, headers=bearer(key), params={"account": account["id"], "path": bad}).status_code == 400
    r = harness.client.get(url, headers=bearer(key), params={"account": account["id"], "path": "/mnt/data/%E8%A1%A8.csv", "message_id": "zz"})
    assert r.status_code == 400


def test_native_regenerate(harness):
    """重新回答：传要重答的那条回答，接在它的提问前面那条消息下面重新问（2026-12-13）。"""
    account = harness.add_account()
    key = harness.api_key()
    from samples import build_document, message
    chain = [("root", None), ("00000000-0000-4000-8000-0000000000b1", message("00000000-0000-4000-8000-0000000000b1", "user", parts=["问一"], create_time=1)),
             ("00000000-0000-4000-8000-0000000000a1", message("00000000-0000-4000-8000-0000000000a1", parts=["答一"], end_turn=True, create_time=2)),
             ("00000000-0000-4000-8000-0000000000b2", message("00000000-0000-4000-8000-0000000000b2", "user", parts=["问二"], create_time=3)),
             ("00000000-0000-4000-8000-0000000000a2", message("00000000-0000-4000-8000-0000000000a2", parts=["答二"], end_turn=True, create_time=4))]
    harness.upstream.conversations[CID] = build_document(chain)
    with harness.client.stream("POST", "/api/chat", headers=bearer(key),
                               json={"text": "问二", "conversation_id": CID, "parent_message_id": "00000000-0000-4000-8000-0000000000a2", "account": account["id"], "regenerate": True}) as r:
        body = r.read().decode()
    assert harness.upstream.payloads, body
    _, payload = harness.upstream.payloads[-1]
    assert payload["parent_message_id"] == "00000000-0000-4000-8000-0000000000a1"
    assert '"parent": "00000000-0000-4000-8000-0000000000a1"' in body or '"parent":"00000000-0000-4000-8000-0000000000a1"' in body
    # 不带 regenerate 照旧接在 a2 后面
    with harness.client.stream("POST", "/api/chat", headers=bearer(key),
                               json={"text": "再问", "conversation_id": CID, "parent_message_id": "00000000-0000-4000-8000-0000000000a2", "account": account["id"]}) as r:
        r.read()
    assert harness.upstream.payloads[-1][1]["parent_message_id"] == "00000000-0000-4000-8000-0000000000a2"
