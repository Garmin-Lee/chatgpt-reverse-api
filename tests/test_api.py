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


LEVELS = [("min", "轻度"), ("standard", "中"), ("extended", "高"), ("xhigh", "极高"), ("max", "最高")]
FAST = [{"service_tier": "standard", "title": "标准"}, {"service_tier": "fast", "title": "快速", "subtitle": "用量更高"}]


def _preset(i, slug, effort, title, version="", tiers=None):
    p = {"id": i, "title": title, "model_slug": slug, "preset_type": "available", "selected_display_version": version}
    if effort:
        p["thinking_effort"] = effort
    if tiers:
        p["service_tier_options"] = tiers
    return p


def _wm_version(id_, slug, title, group=None, tiers=None):
    v = {"id": id_, "enabled": True, "display_text": id_, "display_text_for_intelligence": title,
         "short_display_text_for_intelligence": id_, "slugs": [slug],
         "intelligence_presets": [_preset(i, slug, e, t, id_, tiers) for i, (e, t) in enumerate(LEVELS)]}
    if group:
        v["picker_group"] = group
    return v


# 网页版选择器读的那份合并目录（/backend-api/models?…&merged=true）的样子
MERGED = {
    "default_model_slug": "gpt-6-2",
    "models": [{"slug": "gpt-6-2"}, {"slug": "gpt-6-2-instant"}, {"slug": "gpt-6-instant"},
               {"slug": "gpt-6-thinking", "thinking_efforts": [{"thinking_effort": "standard"}, {"thinking_effort": "extended"}]},
               *({"slug": s, "thinking_efforts": [{"thinking_effort": e} for e, _ in LEVELS]}
                 for s in ("gpt-6-2-thinking-wm", "gpt-6.3-astra-wm", "gpt-6.1-terra-wm", "gpt-6.2-sol-wm", "gpt-5.6-sol-wm"))],
    "picker_groups": [{"id": "older", "title": "旧版模型", "presentation": "nested"}],
    "versions": [
        {"id": "latest", "is_model_range": True, "enabled": True, "display_text_for_intelligence": "默认",
         "slugs": ["gpt-6-2", "gpt-6-2-thinking-wm", "gpt-6.3-astra-wm"], "intelligence_presets": [
            {"id": 0, "title": "即时", "model_slug": "gpt-6-2", "lane": "auto", "preset_type": "available", "subtitle": "6.2 Sol"},
            _preset(1, "gpt-6-2-thinking-wm", "standard", "中", "6.2 Sol"),
            _preset(2, "gpt-6-2-thinking-wm", "extended", "高", "6.2 Sol"),
            _preset(3, "gpt-6.3-astra-wm", "min", "轻度", "6.3 Astra", FAST),
            _preset(4, "gpt-6.3-astra-wm", "standard", "中", "6.3 Astra", FAST)]},
        _wm_version("6.3 Astra", "gpt-6.3-astra-wm", "GPT-6.3 Astra", tiers=FAST),
        {"id": "6.2", "enabled": True, "display_text": "6.2 Sol", "display_text_for_intelligence": "GPT-6.2 Sol",
         "short_display_text_for_intelligence": "6.2 Sol", "slugs": ["gpt-6-2-instant", "gpt-6-2-thinking-wm", "gpt-6-2"],
         "intelligence_presets": [
            _preset(0, "gpt-6-2-instant", "", "即时", "6.2 Sol"), _preset(1, "gpt-6-2-thinking-wm", "standard", "中", "6.2 Sol"),
            _preset(2, "gpt-6-2-thinking-wm", "extended", "高", "6.2 Sol"), _preset(3, "gpt-6-2-thinking-wm", "xhigh", "极高", "6.2 Sol"),
            {"id": 4, "title": "未开放", "model_slug": "gpt-6-2-thinking-wm", "thinking_effort": "max", "preset_type": "unavailable"}]},
        _wm_version("6.1 Terra", "gpt-6.1-terra-wm", "GPT-6.1 Terra"),
        _wm_version("6.2 Sol", "gpt-6.2-sol-wm", "GPT-6.2 Sol Work", group="older"),
        {"id": "6", "enabled": True, "display_text": "GPT-6", "display_text_for_intelligence": "GPT-6", "picker_group": "older",
         "slugs": ["gpt-6-instant", "gpt-6-thinking"], "intelligence_presets": [
            _preset(0, "gpt-6-instant", "", "即时", "GPT-6"), _preset(1, "gpt-6-thinking", "standard", "中", "GPT-6"),
            _preset(2, "gpt-6-thinking", "extended", "高", "GPT-6")]},
        _wm_version("5.6 Sol", "gpt-5.6-sol-wm", "GPT-5.6 Sol", group="older"),
        {"id": "off", "enabled": False, "intelligence_presets": [_preset(0, "gpt-x", "", "关")]}],
    "categories": [{"default_model": "gpt-5.6-sol-wm", "supported_models": ["gpt-5.6-sol-wm"],
                    "is_soft_deprecated": True, "hard_deprecation_date": "2026-12-23T00:00:00"}],
}


def test_model_picker_like_web(harness, monkeypatch):
    from conftest import FakeClient
    from cra.upstream.client import ChatGPTClient
    paths = []
    async def catalog(self, method, path, **kwargs):
        paths.append(path)
        return MERGED
    harness.add_account()
    monkeypatch.setattr(FakeClient, "_json", catalog, raising=False)
    monkeypatch.setattr(FakeClient, "models", ChatGPTClient.models)
    body = harness.client.get("/v1/models", headers=bearer(harness.api_key())).json()
    assert paths == ["/backend-api/models?iim=false&include_icons=false&is_gizmo=false&merged=true"]
    data = body["data"]
    # 和网页一样：主列表是“默认”和每个系列最新的，旧版模型照网页的顺序，将下线的有日期
    assert [(m["id"], m["title"]) for m in data if not m["legacy"]] == [
        ("auto", "默认"), ("gpt-6.3-astra-wm", "GPT-6.3 Astra"), ("gpt-6-2-instant", "GPT-6.2 Sol"), ("gpt-6.1-terra-wm", "GPT-6.1 Terra")]
    assert [m["title"] for m in data if m["legacy"]] == ["GPT-6.2 Sol Work", "GPT-6", "GPT-5.6 Sol"]
    assert next(m for m in data if m["id"] == "gpt-5.6-sol-wm")["retires"] == "2026-12-23"
    # “默认”：几个模型混在一条滑杆上，每一档上方写的是哪个模型
    home = data[0]
    assert home["range"] and body["slider"] == home["options"]
    assert [(o["model"], o["effort"], o["caption"], o["label"]) for o in home["options"]] == [
        ("gpt-6-2", "", "6.2 Sol", "即时"), ("gpt-6-2-thinking-wm", "standard", "6.2 Sol", "中"),
        ("gpt-6-2-thinking-wm", "extended", "6.2 Sol", "高"), ("gpt-6.3-astra-wm", "min", "6.3 Astra", "轻度"),
        ("gpt-6.3-astra-wm", "standard", "6.3 Astra", "中")]
    # 单独选 GPT-6.2 Sol：即时 / 中 / 高 / 极高 四档，没开放的那档不算
    sol = next(m for m in data if m["title"] == "GPT-6.2 Sol")
    assert [(o["model"], o["effort"], o["label"]) for o in sol["options"]] == [
        ("gpt-6-2-instant", "", "即时"), ("gpt-6-2-thinking-wm", "standard", "中"),
        ("gpt-6-2-thinking-wm", "extended", "高"), ("gpt-6-2-thinking-wm", "xhigh", "极高")]
    # 6.3 Astra：五档，每一档都能选“快速”
    astra = next(m for m in data if m["id"] == "gpt-6.3-astra-wm")
    assert list(astra["effort_labels"].values()) == ["轻度", "中", "高", "极高", "最高"] and astra["short_title"] == "6.3 Astra"
    assert astra["options"][0]["tiers"] == [{"id": "fast", "name": "快速", "description": "用量更高"}]
    assert body["default"] == {"model": "gpt-6-2", "effort": ""}
    # 后台只能保存选择器里有的（模型、档位）；快速只在能选的档位上
    harness.login()
    assert harness.admin("PUT", "/settings", json={"model_choice": ["gpt-6-instant", ""]}).status_code == 200
    assert harness.admin("PUT", "/settings", json={"model_choice": ["gpt-6-thinking", "max"]}).status_code == 400
    assert harness.admin("PUT", "/settings", json={"model_choice": ["gpt-6-2-thinking-wm", "xhigh", "fast"]}).status_code == 400
    saved = harness.admin("PUT", "/settings", json={"model_choice": ["gpt-6.3-astra-wm", "min", "fast"]}).json()
    assert saved["model_choice"] == ["gpt-6.3-astra-wm", "min", "fast"]
    assert harness.admin("GET", "/models").json()["slider"][0]["label"] == "即时"
    # 请求：档位调到这个模型有的档位上；写选择器一项的编号带档位时换成那一档的模型；快速只在能选的档位上
    seen = []
    cases = (("gpt-6.3-astra-wm", "xhigh", None), ("gpt-6-thinking", "xhigh", None), ("gpt-6-2-instant", "high", None),
             ("auto", "min", "priority"), ("gpt-6-2-instant", "", "fast"), (None, None, None))
    harness.upstream.scripts = [lambda payload, client: (seen.append((payload["model"], payload.get("thinking_effort"),
                                                                       payload.get("service_tier"))),
                                                         frames(simple_turn(["好"])))[1]] * len(cases)
    for model, effort, tier in cases:
        harness.client.post("/v1/chat/completions", headers=bearer(harness.api_key()), json={
            "messages": [{"role": "user", "content": "hi"}],
            **({"model": model} if model else {}), **({"reasoning_effort": effort} if effort else {}),
            **({"service_tier": tier} if tier else {})})
    assert seen == [("gpt-6.3-astra-wm", "xhigh", None), ("gpt-6-thinking", "extended", None),
                    ("gpt-6-2-thinking-wm", "extended", None), ("gpt-6.3-astra-wm", "min", "fast"),
                    ("gpt-6-2-instant", None, None), ("gpt-6.3-astra-wm", "min", "fast")]


# 只有“思考”开关的套餐（Go）的目录：选择器里只有“即时”一档，思考用的模型写在 categories 里
GO = {
    "default_model_slug": "gpt-6",
    "models": [{"slug": "gpt-6", "title": "GPT-6", "thinking_efforts": []}, {"slug": "gpt-6-t-mini", "title": "GPT-6", "thinking_efforts": []},
               {"slug": "gpt-5-6-t-mini", "title": "GPT-5.6 Luna", "thinking_efforts": []}],
    "versions": [{"id": "6", "enabled": True, "display_text": "最新 • 6", "display_text_for_intelligence": "6",
                  "short_display_text_for_intelligence": "6", "slugs": ["gpt-6", "gpt-6-t-mini"], "intelligence_presets": [
                      {"id": 0, "title": "即时", "model_slug": "gpt-6", "lane": "instant", "preset_type": "available"}]}],
    "categories": [{"category": "gpt_6_reasoning_mini", "default_model": "gpt-6-t-mini", "model_lane": "thinking_mini", "model_version": "6"},
                   {"category": "gpt_5_auto", "default_model": "gpt-6", "model_lane": "auto", "model_version": "6"}],
}


def test_thinking_switch_plan():
    from cra.protocol.models import build_catalog, fit_tier, resolve, supports
    catalog = build_catalog(GO)
    assert [(m["slug"], m["title"]) for m in catalog["models"]] == [("gpt-6", "GPT-6")]
    assert [(o["model"], o["effort"], o["label"], o["caption"], bool(o.get("think"))) for o in catalog["models"][0]["options"]] == [
        ("gpt-6", "", "即时", "GPT-6", False), ("gpt-6-t-mini", "", "思考", "GPT-6", True)]
    assert supports(catalog, "gpt-6-t-mini", "") and not supports(catalog, "gpt-6.3-astra-wm", "min")
    # 请求里带了档位就是开思考（最低档是不开）；思考的模型自己没有档位，速度也没得选
    assert resolve(catalog, "gpt-6", "") == ("gpt-6", "")
    assert resolve(catalog, "gpt-6", "min") == ("gpt-6", "")
    assert resolve(catalog, "gpt-6", "extended") == ("gpt-6-t-mini", "")
    assert resolve(catalog, "gpt-6-t-mini", "standard") == ("gpt-6-t-mini", "")
    assert fit_tier(catalog, "gpt-6-t-mini", "", "fast") == ""
    # 有滑杆的套餐不多出“思考”这一档
    assert not any(o.get("think") for m in build_catalog(MERGED)["models"] for o in m["options"])


def test_account_has_its_own_default_model(harness, monkeypatch):
    from conftest import FakeClient
    from cra.upstream.client import ChatGPTClient
    plus, go = harness.add_account("plus@example.com"), harness.add_account("go@example.com")
    async def catalog(self, method, path, **kwargs):
        return GO if self.account_id == go["id"] else MERGED
    monkeypatch.setattr(FakeClient, "_json", catalog, raising=False)
    monkeypatch.setattr(FakeClient, "models", ChatGPTClient.models)
    harness.login()
    headers = bearer(harness.api_key())
    # 每个账号有自己的目录；只能存这个账号的选择器里有的
    assert [m["slug"] for m in harness.admin("GET", "/accounts/%s/models" % go["id"]).json()["models"]] == ["gpt-6"]
    assert harness.admin("GET", "/accounts/%s/models" % plus["id"]).json()["models"][0]["slug"] == "auto"
    assert harness.admin("PATCH", "/accounts/" + go["id"], json={"model_choice": ["gpt-6.3-astra-wm", "min"]}).status_code == 400
    saved = harness.admin("PATCH", "/accounts/" + go["id"], json={"model_choice": ["gpt-6-t-mini", ""]}).json()["account"]
    assert saved["model_choice"] == ["gpt-6-t-mini", ""]
    views = {a["id"]: a["model_choice"] for a in harness.admin("GET", "/accounts").json()["accounts"]}
    assert views == {plus["id"]: None, go["id"]: ["gpt-6-t-mini", ""]}
    assert harness.admin("PUT", "/settings", json={"model_choice": ["gpt-6.3-astra-wm", "min", "fast"]}).status_code == 200

    def ask(only, **body):
        for account in (plus, go):
            harness.admin("PATCH", "/accounts/" + account["id"], json={"enabled": account is only})
        harness.client.post("/v1/responses", headers=headers, json={"input": "x", **body})
        account_id, payload = harness.upstream.payloads[-1]
        assert account_id == only["id"]
        return payload["model"], payload.get("thinking_effort", ""), payload.get("service_tier", "")

    # 没指定模型：分到哪个账号就用哪个账号的默认；没单独设的用总的默认
    assert ask(go) == ("gpt-6-t-mini", "", "")
    assert ask(plus) == ("gpt-6.3-astra-wm", "min", "fast")
    assert ask(go, model="default") == ("gpt-6-t-mini", "", "")
    # 指定了模型的照请求里的来
    assert ask(go, model="gpt-6") == ("gpt-6", "", "")
    assert ask(go, model="gpt-6", reasoning={"effort": "high"}) == ("gpt-6-t-mini", "", "")
    # 账号默认是“即时”时，请求里单独带档位就是这一次开思考
    harness.admin("PATCH", "/accounts/" + go["id"], json={"model_choice": ["gpt-6", ""]})
    assert ask(go) == ("gpt-6", "", "")
    assert ask(go, reasoning={"effort": "medium"}) == ("gpt-6-t-mini", "", "")
    # 改回跟随总的默认
    assert harness.admin("PATCH", "/accounts/" + go["id"], json={"model_choice": None}).json()["account"]["model_choice"] is None
    # 没单独设、总的默认模型这个套餐里又没有：用这个账号自己目录里的默认模型
    assert ask(go) == ("gpt-6", "", "")
    assert ask(plus) == ("gpt-6.3-astra-wm", "min", "fast")


def test_old_database_gets_new_columns(tmp_path):
    from cra.store import Store
    old = Store(tmp_path / "cra.db")
    old._db.execute("ALTER TABLE accounts DROP COLUMN model_choice")
    old.close()
    store = Store(tmp_path / "cra.db")
    account = store.add_account({"access_token": "t", "model_choice": '["gpt-6", ""]'})
    assert store.account(account["id"])["model_choice"] == '["gpt-6", ""]'
    store.close()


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
