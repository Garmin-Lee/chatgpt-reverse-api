"""OpenAI 兼容接口：密钥校验、流式与非流式、图片、换账号、模型；配图和图标转取。Responses 接口见 test_responses.py。"""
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


def _efforts(default="min"):
    names = [("min", "轻度"), ("standard", "标准"), ("extended", "深度"), ("xhigh", "极高"), ("max", "深入")]
    return [{"thinking_effort": e, "short_label": n} for e, n in names]


def _wm(slug, title, priority, default="min"):
    return {"slug": slug, "title": title, "priority": priority, "default_thinking_effort": default,
            "thinking_efforts": _efforts()}


def _version(id_, slug):
    titles = [("min", "轻度"), ("standard", "中"), ("extended", "高"), ("xhigh", "极高"), ("max", "最高")]
    return {"id": id_, "enabled": True, "short_display_text_for_intelligence": id_, "slugs": [slug],
            "intelligence_presets": [{"id": i, "title": t, "model_slug": slug, "thinking_effort": e,
                                      "preset_type": "available"} for i, (e, t) in enumerate(titles)]}


NEW_CATALOG = {
    "default_model_slug": "gpt-6.3-astra-wm",
    "models": [_wm("gpt-5.6-sol-wm", "GPT-5.6 Sol", 10), _wm("gpt-6-astra-wm", "GPT-6 Astra", 7),
               _wm("gpt-6.1-terra-wm", "GPT-6.1 Terra", 5), _wm("gpt-6.3-astra-wm", "GPT-6.3 Astra", 2),
               _wm("gpt-6.2-astra-wm", "GPT-6.2 Astra", 4), _wm("gpt-6.2-sol-wm", "GPT-6.2 Sol", 4),
               _wm("gpt-6-2-thinking-wm", "GPT-6.2", 2, "standard"), _wm("gpt-6-luna-wm", "GPT-6 Luna", 9, "standard")],
    "versions": [_version("6.3 Astra", "gpt-6.3-astra-wm"), _version("6.2 Sol", "gpt-6.2-sol-wm"),
                 _version("6 Luna", "gpt-6-luna-wm")],
    "categories": [{"default_model": "gpt-5.6-sol-wm", "supported_models": ["gpt-5.6-sol-wm"], "date_updated": "2026-06-14",
                    "is_soft_deprecated": True, "hard_deprecation_date": "2026-12-23T00:00:00"},
                   {"default_model": "gpt-6.2-astra-wm", "date_updated": "2026-11-02"},
                   {"default_model": "gpt-6-2-thinking-wm", "date_updated": "2026-12-01"}],
    "slider_settings": [{"model_slug": "gpt-6-luna-wm", "thinking_effort": "extended"},
                        {"model_slug": "gpt-6.2-sol-wm", "thinking_effort": "min"},
                        {"model_slug": "gpt-6.2-sol-wm", "thinking_effort": "standard"},
                        {"model_slug": "gpt-6.3-astra-wm", "thinking_effort": "min"},
                        {"model_slug": "gpt-6.3-astra-wm", "thinking_effort": "standard"}],
}
OLD_CATALOG = {
    "default_model_slug": "gpt-6-2",
    "models": [{"slug": "gpt-6-2-instant"}, {"slug": "gpt-6-thinking"}, {"slug": "research"}],
    "versions": [
        {"id": "latest", "enabled": True, "display_text_for_intelligence": "GPT-6.2", "intelligence_presets": [
            {"id": 0, "title": "即时", "model_slug": "gpt-6-2-instant", "preset_type": "available"},
            {"id": 1, "title": "中", "model_slug": "gpt-6-2-thinking", "thinking_effort": "standard", "preset_type": "available"},
            {"id": 2, "title": "高", "model_slug": "gpt-6-2-thinking", "thinking_effort": "extended", "preset_type": "available"}]},
        {"id": "6", "enabled": True, "display_text_for_intelligence": "GPT-6", "short_display_text_for_intelligence": "GPT-6",
         "slugs": ["gpt-6-instant", "gpt-6-thinking"], "intelligence_presets": [
            {"id": 0, "title": "即时", "model_slug": "gpt-6-instant", "preset_type": "available"},
            {"id": 1, "title": "中", "model_slug": "gpt-6-thinking", "thinking_effort": "standard", "preset_type": "available"},
            {"id": 2, "title": "高", "model_slug": "gpt-6-thinking", "thinking_effort": "extended", "preset_type": "available"},
            {"id": 3, "title": "未开放", "model_slug": "gpt-6-thinking", "preset_type": "unavailable"}]}],
}


def test_model_picker_like_web(harness, monkeypatch):
    from conftest import FakeClient
    from cra.upstream.client import ChatGPTClient
    async def catalog(self, method, path, **kwargs):
        return NEW_CATALOG if "/tpp/" in path else OLD_CATALOG
    harness.add_account()
    monkeypatch.setattr(FakeClient, "_json", catalog, raising=False)
    monkeypatch.setattr(FakeClient, "models", ChatGPTClient.models)
    body = harness.client.get("/v1/models", headers=bearer(harness.api_key())).json()
    data = body["data"]
    # 和网页一样：Auto，主列表是每个系列最新的一个，旧版按版本号从新到旧，将下线的有日期
    assert [m["id"] for m in data if not m["legacy"]] == ["auto", "gpt-6.3-astra-wm", "gpt-6.2-sol-wm",
                                                         "gpt-6.1-terra-wm", "gpt-6-luna-wm"]
    assert [m["title"] for m in data if m["legacy"]] == ["GPT-6.2 Astra", "GPT-6.2", "GPT-6 Astra", "GPT-6", "GPT-5.6 Sol"]
    sol56 = next(m for m in data if m["id"] == "gpt-5.6-sol-wm")
    assert sol56["retires"] == "2026-12-23"
    # 档位：网页滑杆上的名字，5 档
    astra = next(m for m in data if m["id"] == "gpt-6.3-astra-wm")
    assert astra["thinking_efforts"] == ["min", "standard", "extended", "xhigh", "max"]
    assert list(astra["effort_labels"].values()) == ["轻度", "中", "高", "极高", "最高"]
    assert astra["default_effort"] == "min" and astra["short_title"] == "6.3 Astra"
    # 没有预设名字的模型用通用的档位名，不用目录里的“标准 / 深度”
    assert next(m for m in data if m["id"] == "gpt-6.2-astra-wm")["effort_labels"]["standard"] == "中"
    # 旧目录的版本：滑杆是“即时 / 中 / 高”，跨两个模型；没开放的预设不算
    old6 = next(m for m in data if m["title"] == "GPT-6")
    assert old6["id"] == "gpt-6-thinking" and old6["thinking_efforts"] == ["standard", "extended"]
    assert [(o["model"], o["effort"], o["label"]) for o in old6["options"]] == [
        ("gpt-6-instant", "", "即时"), ("gpt-6-thinking", "standard", "中"), ("gpt-6-thinking", "extended", "高")]
    # “默认”滑杆：前三档沿用旧目录 latest 的名字，模型名写 6.2 Sol；后两档是 6.3 Astra 自己的名字
    assert [(o["model"], o["effort"], o["caption"], o["label"]) for o in body["slider"]] == [
        ("gpt-6-luna-wm", "extended", "6.2 Sol", "即时"), ("gpt-6.2-sol-wm", "min", "6.2 Sol", "中"),
        ("gpt-6.2-sol-wm", "standard", "6.2 Sol", "高"), ("gpt-6.3-astra-wm", "min", "6.3 Astra", "轻度"),
        ("gpt-6.3-astra-wm", "standard", "6.3 Astra", "中")]
    assert body["default"] == {"model": "gpt-6.3-astra-wm", "effort": "min"}
    # 后台只能保存选择器里有的（模型、档位）
    harness.login()
    assert harness.admin("PUT", "/settings", json={"model_choice": ["gpt-6-instant", ""]}).status_code == 200
    assert harness.admin("PUT", "/settings", json={"model_choice": ["gpt-6-thinking", "max"]}).status_code == 400
    assert harness.admin("GET", "/models").json()["slider"][0]["label"] == "即时"
    # 档位调到这个模型有的档位上：OpenAI 的 high 是“高”，xhigh 是“极高”，旧模型没有“极高”就用“高”
    seen = []
    harness.upstream.scripts = [lambda payload, client: (seen.append(payload.get("thinking_effort")),
                                                         frames(simple_turn(["好"])))[1]] * 3
    for model, effort in (("gpt-6.3-astra-wm", "xhigh"), ("gpt-6.2-sol-wm", "high"), ("gpt-6-thinking", "xhigh")):
        harness.client.post("/v1/chat/completions", headers=bearer(harness.api_key()), json={
            "model": model, "reasoning_effort": effort, "messages": [{"role": "user", "content": "hi"}]})
    assert seen == ["xhigh", "extended", "extended"]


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
    harness.client.post("/v1/responses", headers=headers, json={"input": "x", "chatgpt": {"fallback_model": sol}})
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
    harness.client.post("/v1/responses", headers=headers, json={"model": body["model"], "input": "x", "chatgpt": {"account": accounts[0]["id"]}})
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
    harness.client.post("/v1/responses", headers=headers, json={"input": "x"})
    body = {"messages": [{"role": "user", "content": "x"}]}
    harness.client.post("/v1/chat/completions", headers=headers, json=body)
    harness.client.post("/v1/chat/completions", headers=headers, json={**body, "model": "auto"})
    assert [p["model"] for _, p in harness.upstream.payloads] == ["gpt-test", "gpt-test", "auto"]


def test_models(harness):
    harness.add_account()
    r = harness.client.get("/v1/models", headers=bearer(harness.api_key()))
    ids = [m["id"] for m in r.json()["data"]]
    assert ids == ["auto", "gpt-test"]


# ---- 配图、图标、账号 ----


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
