"""OpenAI Responses 接口：流式事件、输出项、取回、接着问、会话、文件、代码解释器的文件、后台和取消，以及官方 SDK 直接调用。"""
from __future__ import annotations

import json
import time

import pytest

from cra.protocol.items import container_file_id, project, split_summary
from cra.upstream.errors import UpstreamError
from samples import CID, add, build_document, done_patch, frames, head_events, message, png_bytes, simple_turn, tail_events

A1, A2 = "00000000-0000-4000-8000-0000000000a1", "00000000-0000-4000-8000-0000000000a2"
B1, B2 = "00000000-0000-4000-8000-0000000000b1", "00000000-0000-4000-8000-0000000000b2"


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + key}


def sse_events(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        event, data = "", []
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data.append(line[6:])
        if data:
            out.append((event, json.loads("\n".join(data))))
    return out


def post(harness, key, body, status=200):
    r = harness.client.post("/v1/responses", headers=bearer(key), json=body)
    assert r.status_code == status, r.text
    return r.json()


def stream(harness, key, body):
    with harness.client.stream("POST", "/v1/responses", headers=bearer(key), json={**body, "stream": True}) as r:
        assert r.status_code == 200, r.read()
        return sse_events(r.read().decode())


def wait(harness, key, rid, status="completed"):
    for _ in range(100):
        data = harness.client.get("/v1/responses/" + rid, headers=bearer(key)).json()
        if data["status"] == status:
            return data
        time.sleep(0.03)
    raise AssertionError(data)


def simple(*chunks):
    return lambda payload, client: frames(simple_turn(list(chunks)))


# ---- 流式事件和存下来的回答 ----


def test_stream_events_and_store(harness):
    account = harness.add_account()
    harness.upstream.scripts = [simple("你好", "，", "世界")]
    key = harness.api_key()
    events = stream(harness, key, {"model": "gpt-test", "input": "打个招呼"})
    types = [t for t, _ in events]
    assert types[:2] == ["response.created", "response.in_progress"] and types[-1] == "response.completed"
    assert [d["sequence_number"] for _, d in events] == list(range(len(events)))
    created = events[0][1]["response"]
    assert created["id"].startswith("resp_") and created["status"] == "in_progress"
    assert created["conversation"] == {"id": CID}
    assert created["chatgpt"]["account"] == account["id"] and created["chatgpt"]["question_id"]
    assert "".join(d["delta"] for t, d in events if t == "response.output_text.delta") == "你好，世界"
    order = [t for t in types if t.startswith("response.output_item") or t.startswith("response.content_part")]
    assert order == ["response.output_item.added", "response.content_part.added", "response.content_part.done",
                     "response.output_item.done"]
    final = events[-1][1]["response"]
    assert final["status"] == "completed" and final["completed_at"]
    assert final["output"][0]["id"] == "msg_reply-1" and final["output"][0]["phase"] == "final_answer"
    assert final["output"][0]["content"][0]["text"] == "你好，世界"
    assert final["chatgpt"]["message_id"] == "reply-1" and final["chatgpt"]["title"] == "测试标题"
    assert final["usage"]["output_tokens"] > 0
    _, payload = harness.upstream.payloads[0]
    assert payload["history_and_training_disabled"] is False      # 默认 store=true：正常会话
    got = harness.client.get("/v1/responses/" + final["id"], headers=bearer(key)).json()
    assert got["output"] == final["output"] and got["status"] == "completed"
    calls, _ = harness.store.calls()
    assert calls[0]["endpoint"] == "responses" and calls[0]["ok"] == 1 and calls[0]["out_chars"] == 5


def test_official_sdk(harness):
    from openai import OpenAI
    harness.add_account()
    harness.upstream.scripts = [simple("你好", "，", "世界")]
    client = OpenAI(api_key=harness.api_key(), base_url="http://testserver/v1", http_client=harness.client, max_retries=0)
    first = client.responses.create(model="gpt-test", input="打个招呼")
    assert first.status == "completed" and first.output_text == "你好，世界"
    assert first.model_extra["chatgpt"]["message_id"] == "reply-1"
    kinds = [event.type for event in client.responses.create(model="gpt-test", input="再来", stream=True)]
    assert kinds[0] == "response.created" and kinds[-1] == "response.completed"
    with client.responses.stream(model="gpt-test", input="三", previous_response_id=first.id) as events:
        for _ in events:
            pass
        final = events.get_final_response()
    assert final.output_text == "你好，世界" and final.previous_response_id == first.id
    assert client.responses.retrieve(first.id).id == first.id
    assert client.responses.input_items.list(first.id).data[0].content[0].text == "打个招呼"
    conversation = client.conversations.create(metadata={"topic": "数学"})
    assert conversation.id.startswith("conv_") and conversation.metadata == {"topic": "数学"}
    uploaded = client.files.create(file=("a.png", png_bytes(2, 2), "image/png"), purpose="vision")
    assert uploaded.bytes == len(png_bytes(2, 2)) and client.files.content(uploaded.id).content == png_bytes(2, 2)
    assert client.responses.delete(first.id) is None


def test_non_stream_and_store_false(harness):
    harness.add_account()
    harness.upstream.scripts = [simple("临时", "回答")]
    key = harness.api_key()
    data = post(harness, key, {"input": "x", "store": False})
    assert data["status"] == "completed" and data["store"] is False and data["output"][0]["content"][0]["text"] == "临时回答"
    assert harness.upstream.payloads[0][1]["history_and_training_disabled"] is True
    assert harness.client.get("/v1/responses/" + data["id"], headers=bearer(key)).status_code == 404
    assert harness.store.response(data["id"]) is None


def test_rewrite_is_marked_with_back(harness):
    harness.add_account()
    events = head_events()
    events.append(add(1, message("reply-1", parts=["草稿 [1"])))
    events.append({"p": "/message/content/parts/0", "o": "replace", "v": "草稿定稿"})
    events.append(done_patch())
    harness.upstream.scripts = [lambda payload, client: frames(events + tail_events())]
    got = stream(harness, harness.api_key(), {"input": "x"})
    deltas = [d for t, d in got if t == "response.output_text.delta"]
    assert deltas[0]["delta"] == "草稿 [1" and deltas[1]["delta"] == "定稿" and deltas[1]["chatgpt"] == {"back": 3}
    assert [d["text"] for t, d in got if t == "response.output_text.done"] == ["草稿定稿"]


# ---- 思考、工具、来源 ----

SOURCES = [{"domain": "a.com", "entries": [{"url": "https://a.com/1", "title": "标题一", "attribution": "a.com", "pub_date": 1790208000,
                                            "ref_id": {"turn_index": 0, "ref_type": "search", "ref_index": 0}}]}]
REPLY = "结论如下。<Cite refs={[\"turn0search0\"]}/>"


def rich_turn(payload, client):
    events = head_events()
    events.append(add(1, message("think-1", ctype="thoughts", thoughts=[{"summary": "理解题意", "content": "先看条件"}],
                                 status="finished_successfully")))
    events.append(add(2, message("pre-1", parts=["我先查一下"], status="finished_successfully",
                                 metadata={"is_thinking_preamble_message": True})))
    events.append(add(3, message("ws-call", ctype="code", text='{"search_query":[{"q":"2027 大纲"}]}', recipient="web.run",
                                 status="finished_successfully")))
    events.append(add(4, message("ws-out", "tool", name="web.run", parts=[""], status="finished_successfully", metadata={
        "reasoning_status": "is_reasoning", "reasoning_title": "已搜索 2 个网站", "search_result_groups": SOURCES})))
    events.append(add(5, message("py-call", ctype="code", text="print(1)", recipient="python", status="finished_successfully",
                                 metadata={"reasoning_status": "is_reasoning"})))
    events.append(add(6, message("py-out", "tool", name="python", ctype="execution_output", text="1", status="finished_successfully",
                                 metadata={"reasoning_status": "is_reasoning", "aggregate_result": {"status": "success", "code": "print(1)",
                                           "messages": [{"message_type": "stream", "text": "1\n"},
                                                        {"message_type": "image", "image_url": "sediment://file_00000000abcdefgh",
                                                         "width": 10, "height": 20}]}})))
    events.append(add(7, message("recap", ctype="reasoning_recap", parts=[""], status="finished_successfully",
                                 metadata={"finished_duration_sec": 12})))
    events.append(add(8, message("reply-1", parts=["结论如下。"], metadata={"search_result_groups": SOURCES})))
    events.append({"p": "/message/content/parts/0", "o": "append", "v": "<Cite refs={[\"turn0search0\"]}/>"})
    events.append(done_patch())
    return frames(events + tail_events())


def test_reasoning_tools_and_citations(harness):
    harness.add_account()
    harness.upstream.scripts = [rich_turn]
    key = harness.api_key()
    events = stream(harness, key, {"input": "2027 大纲变了吗", "reasoning": {"summary": "auto"}})
    types = {t for t, _ in events}
    for name in ("response.reasoning_summary_part.added", "response.reasoning_summary_text.delta",
                 "response.web_search_call.completed", "response.code_interpreter_call_code.delta",
                 "response.code_interpreter_call.completed", "response.output_text.annotation.added"):
        assert name in types, name
    final = events[-1][1]["response"]
    output = final["output"]
    assert [i["type"] for i in output] == ["reasoning", "message", "web_search_call", "code_interpreter_call", "message"]
    reasoning, preamble, search, code, reply = output
    assert reasoning["summary"] == [{"type": "summary_text", "text": "**理解题意**\n\n先看条件"}]
    assert split_summary(reasoning["summary"][0]["text"]) == ("理解题意", "先看条件")
    assert reasoning["chatgpt"]["duration_seconds"] == 12 and final["chatgpt"]["thinking_seconds"] == 12
    assert preamble["phase"] == "commentary" and preamble["content"][0]["text"] == "我先查一下"
    assert search["action"]["query"] == "2027 大纲" and search["action"]["sources"] == [{"type": "url", "url": "https://a.com/1"}]
    assert search["results"][0]["title"] == "标题一" and search["chatgpt"]["count"] == 2 and search["chatgpt"]["reasoning"] is True
    assert code["code"] == "print(1)" and code["container_id"] == "cntr_" + CID and code["status"] == "completed"
    assert code["outputs"][0] == {"type": "logs", "logs": "1"}
    assert code["outputs"][1]["url"].endswith("/v1/files/file_00000000abcdefgh/content")
    assert code["chatgpt"]["images"] == [{"file_id": "file_00000000abcdefgh", "width": 10, "height": 20}]
    text = reply["content"][0]["text"]
    assert text == REPLY
    note = reply["content"][0]["annotations"][0]
    assert note["type"] == "url_citation" and note["url"] == "https://a.com/1" and note["title"] == "标题一"
    assert text[note["start_index"]:note["end_index"]].startswith("<Cite")
    assert note["chatgpt"] == {"ref": "turn0search0", "site": "a.com", "date": 1790208000}
    assert final["chatgpt"]["tool_calls"] == 2
    # 代码画的图记下来了：不用指明账号就能取
    harness.upstream.files["file_00000000abcdefgh"] = (png_bytes(10, 20), "image/png")
    assert harness.client.get("/v1/files/file_00000000abcdefgh", headers=bearer(key)).json()["purpose"] == "assistants_output"
    assert harness.client.get("/v1/files/file_00000000abcdefgh/content", headers=bearer(key)).content == png_bytes(10, 20)


def test_projection_details():
    live = [message("t", ctype="thoughts", thoughts=[{"summary": "第一段", "content": "内容"}, {"summary": "写到一半的标", "content": ""}])]
    items = project(live).items
    assert [p["text"] for p in items[0]["summary"]] == ["**第一段**\n\n内容"]     # 只有标题的最后一段先不给
    assert [p["text"] for p in project(live, final=True).items[0]["summary"]][-1] == "**写到一半的标**"
    gen = [message("g-call", recipient="t2uay3k.sj1i4kz", ctype="code", text="{}"),
           message("g-out", "tool", name="t2uay3k.sj1i4kz", ctype="multimodal_text", status="finished_successfully",
                   parts=[{"content_type": "image_asset_pointer", "asset_pointer": "sediment://file_00000000genimage1", "width": 8, "height": 9}],
                   metadata={"image_gen_title": "信息图"}),
           message("x-call", recipient="bio", ctype="code", text="记住"),
           message("empty", parts=[""])]
    out = project(gen, final=True)
    assert [i["type"] for i in out.items] == ["image_generation_call", "chatgpt_tool_call"]
    assert out.items[0]["status"] == "completed" and out.items[0]["chatgpt"] == {
        "images": [{"file_id": "file_00000000genimage1", "width": 8, "height": 9}], "title": "信息图"}
    assert out.items[1]["name"] == "bio" and out.tool_calls == 2
    assert container_file_id("/mnt/data/a.csv").startswith("cfile_")


def test_handoff_is_read_back(harness):
    harness.add_account()

    def answer(payload, client):
        q = payload["messages"][-1]["id"]
        harness.upstream.conversations[CID] = build_document([
            (q, message(q, "user", parts=["问题"], status="finished_successfully")),
            ("reply", message("reply", parts=["17"], status="finished_successfully", end_turn=True))])
        return frames([{"type": "stream_handoff", "conversation_id": CID}])
    harness.upstream.scripts = [answer]
    data = post(harness, harness.api_key(), {"input": "问题", "model": "gpt-6.3-astra-wm", "reasoning": {"effort": "max"}})
    assert data["output"][0]["content"][0]["text"] == "17" and data["chatgpt"]["message_id"] == "reply"


# ---- 接着问 ----


def test_previous_response_id(harness):
    harness.add_account()
    harness.add_account("b@example.com")
    key = harness.api_key()
    first = post(harness, key, {"input": "第一问"})
    second = post(harness, key, {"input": "第二问", "previous_response_id": first["id"]})
    account_id, payload = harness.upstream.payloads[-1]
    assert account_id == first["chatgpt"]["account"]
    assert payload["conversation_id"] == CID and payload["parent_message_id"] == "reply-1"
    assert second["previous_response_id"] == first["id"] and second["chatgpt"]["parent_message_id"] == "reply-1"
    other = harness.api_key("别人")
    assert harness.client.get("/v1/responses/" + first["id"], headers=bearer(other)).status_code == 404
    post(harness, other, {"input": "x", "previous_response_id": first["id"]}, status=404)
    post(harness, key, {"input": "x", "previous_response_id": first["id"], "store": False}, status=400)
    post(harness, key, {"input": "x", "previous_response_id": first["id"], "conversation": "conv_" + "0" * 32}, status=400)


def test_conversation_object(harness):
    harness.add_account()
    key = harness.api_key()
    conversation = harness.client.post("/v1/conversations", headers=bearer(key), json={"metadata": {"topic": "数学"}}).json()
    cid = conversation["id"]
    assert cid.startswith("conv_") and conversation["object"] == "conversation"
    first = post(harness, key, {"input": "问一", "conversation": cid})
    assert first["conversation"] == {"id": cid} and "conversation_id" not in harness.upstream.payloads[-1][1]
    harness.upstream.conversations[CID] = build_document([
        ("root", None),
        ("q", message("q", "user", parts=["问一"], status="finished_successfully", create_time=1)),
        ("reply-1", message("reply-1", parts=["默认回答"], status="finished_successfully", end_turn=True, create_time=2))])
    post(harness, key, {"input": "问二", "conversation": {"id": cid}})
    payload = harness.upstream.payloads[-1][1]
    assert payload["conversation_id"] == CID and payload["parent_message_id"] == "reply-1"
    updated = harness.client.post("/v1/conversations/" + cid, headers=bearer(key), json={"metadata": {"topic": "英语"}}).json()
    assert updated["metadata"] == {"topic": "英语"}
    items = harness.client.get("/v1/conversations/%s/items" % cid, headers=bearer(key), params={"order": "asc"}).json()
    assert [i["id"] for i in items["data"]] == ["msg_q", "msg_reply-1"] and items["chatgpt"]["title"] == "会话"
    assert harness.client.post("/v1/conversations/%s/items" % cid, headers=bearer(key), json={"items": []}).status_code == 400
    gone = harness.client.delete("/v1/conversations/" + cid, headers=bearer(key)).json()
    assert gone == {"id": cid, "object": "conversation.deleted", "deleted": True} and harness.upstream.hidden == [CID]
    assert harness.client.get("/v1/conversations/" + cid, headers=bearer(key)).status_code == 404


def test_chatgpt_extension_and_regenerate(harness):
    account = harness.add_account()
    key = harness.api_key()
    harness.upstream.conversations[CID] = build_document([
        ("root", None),
        (B1, message(B1, "user", parts=["问一"], create_time=1)), (A1, message(A1, parts=["答一"], end_turn=True, create_time=2)),
        (B2, message(B2, "user", parts=["问二"], create_time=3)), (A2, message(A2, parts=["答二"], end_turn=True, create_time=4))])
    post(harness, key, {"input": "x", "chatgpt": {"conversation_id": CID}}, status=400)
    post(harness, key, {"input": "再问", "chatgpt": {"conversation_id": CID, "parent_message_id": A2, "account": account["id"]}})
    assert harness.upstream.payloads[-1][1]["parent_message_id"] == A2
    data = post(harness, key, {"input": "问二", "chatgpt": {"conversation_id": CID, "parent_message_id": A2, "regenerate": True}})
    assert harness.upstream.payloads[-1][1]["parent_message_id"] == A1 and data["chatgpt"]["parent_message_id"] == A1


# ---- 取回、后台、取消 ----


def test_failed_response_is_read_back_later(harness):
    harness.add_account()
    asked = {}

    def broken(payload, client):
        asked["q"] = payload["messages"][-1]["id"]
        for event in head_events() + [add(1, message("reply-1", parts=["写了一半"]))]:
            yield json.dumps(event, ensure_ascii=False)
        raise UpstreamError("network", "连接断了")
    harness.upstream.scripts = [broken]
    key = harness.api_key()
    events = stream(harness, key, {"input": "x"})
    assert events[-1][0] == "response.failed" and events[-1][1]["response"]["error"]["code"] == "network"
    rid = events[0][1]["response"]["id"]
    q = asked["q"]
    harness.upstream.conversations[CID] = build_document([
        ("root", None), (q, message(q, "user", parts=["x"], status="finished_successfully", create_time=1)),
        ("reply-1", message("reply-1", parts=["完整的回答"], status="finished_successfully", end_turn=True, create_time=2))])
    data = harness.client.get("/v1/responses/" + rid, headers=bearer(key)).json()
    assert data["status"] == "completed" and data["error"] is None
    assert data["output"][0]["content"][0]["text"] == "完整的回答" and data["chatgpt"]["message_id"] == "reply-1"
    # 答完了以后网页版那边暂时还像没答完（刚答完时常见）：仍然是答完的样子
    import cra.responses as responses_module
    harness.upstream.conversations[CID] = build_document([
        ("root", None), (q, message(q, "user", parts=["x"], status="finished_successfully", create_time=1)),
        ("reply-1", message("reply-1", parts=["完整"], status="in_progress", create_time=2))])
    responses_module.REFRESH_GAP, gap = 0, responses_module.REFRESH_GAP
    try:
        again = harness.client.get("/v1/responses/" + rid, headers=bearer(key)).json()
    finally:
        responses_module.REFRESH_GAP = gap
    assert again["status"] == "completed" and again["output"][0]["content"][0]["text"] == "完整的回答"


def test_background_resume_and_cancel(harness):
    harness.add_account()
    key = harness.api_key()
    harness.upstream.scripts = [lambda payload, client: [0.05] + frames(simple_turn(["后台", "回答"])),
                                lambda payload, client: frames(head_events()) [:-1] + [5] + frames(simple_turn(["不会", "来"]))]
    data = post(harness, key, {"input": "x", "background": True})
    assert data["status"] == "queued" and data["background"] is True
    done = wait(harness, key, data["id"])
    assert done["output"][0]["content"][0]["text"] == "后台回答"
    with harness.client.stream("GET", "/v1/responses/" + data["id"], headers=bearer(key),
                               params={"stream": "true", "starting_after": 1}) as r:
        replayed = sse_events(r.read().decode())
    assert replayed[0][1]["sequence_number"] == 2 and replayed[-1][0] == "response.completed"
    slow = post(harness, key, {"input": "y", "background": True})
    time.sleep(0.1)
    cancelled = harness.client.post("/v1/responses/%s/cancel" % slow["id"], headers=bearer(key)).json()
    assert cancelled["status"] == "cancelled"
    assert harness.client.get("/v1/responses/" + slow["id"], headers=bearer(key)).json()["status"] == "cancelled"
    post(harness, key, {"input": "x", "background": True, "store": False}, status=400)


def test_requests_that_are_refused(harness):
    key = harness.api_key()
    r = harness.client.post("/v1/responses", headers=bearer(key), json={"input": "x"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "no_account"
    harness.add_account()
    post(harness, key, {"input": "x", "tools": [{"type": "function", "name": "f", "parameters": {}}]}, status=400)
    post(harness, key, {"input": "x", "tools": [{"type": "web_search"}]})
    post(harness, key, {"input": ""}, status=400)
    post(harness, key, {"input": [{"role": "user", "content": [{"type": "input_image", "file_id": "bad id"}]}]}, status=400)
    count = harness.client.post("/v1/responses/input_tokens", headers=bearer(key), json={"input": "abcd"}).json()
    assert count["object"] == "response.input_tokens" and count["input_tokens"] > 0
    data = post(harness, key, {"input": "删掉我"})
    assert harness.client.delete("/v1/responses/" + data["id"], headers=bearer(key)).json()["deleted"] is True
    assert harness.client.get("/v1/responses/" + data["id"], headers=bearer(key)).status_code == 404
    assert harness.client.get("/v1/responses/not-a-response", headers=bearer(key)).status_code == 404


# ---- 文件、会话内容、代码解释器的文件 ----


def test_files(harness):
    account = harness.add_account()
    key = harness.api_key()
    png = png_bytes(2, 3)
    r = harness.client.post("/v1/files", headers=bearer(key), files={"file": ("图.png", png, "image/png")}, data={"purpose": "vision"})
    assert r.status_code == 200, r.text
    info = r.json()
    assert info["object"] == "file" and info["filename"] == "图.png" and info["bytes"] == len(png) and info["purpose"] == "vision"
    assert info["chatgpt"] == {"account": account["id"], "mime": "image/png", "width": 2, "height": 3}
    assert harness.client.get("/v1/files/%s/content" % info["id"], headers=bearer(key)).content == png
    assert harness.client.get("/v1/files", headers=bearer(key)).json()["data"][0]["id"] == info["id"]
    post(harness, key, {"input": [{"role": "user", "content": [{"type": "input_text", "text": "看图"},
                                                              {"type": "input_image", "file_id": info["id"]}]}]})
    parts = harness.upstream.payloads[-1][1]["messages"][-1]["content"]["parts"]
    assert parts[0]["asset_pointer"] == "file-service://" + info["id"] and parts[0]["width"] == 2 and parts[-1] == "看图"
    # 不是经过这个接口传的文件：用选中的账号取回来量一下大小，不重新上传
    harness.upstream.files["file-unknown000001"] = (png_bytes(4, 5), "image/png")
    post(harness, key, {"input": [{"role": "user", "content": [{"type": "input_image", "file_id": "file-unknown000001"}]}]})
    parts = harness.upstream.payloads[-1][1]["messages"][-1]["content"]["parts"]
    assert parts[0]["width"] == 4 and parts[0]["height"] == 5
    # 调用方带上尺寸提示（chatgpt 扩展）：直接用，不再下载
    harness.upstream.files.pop("file-unknown000001")
    post(harness, key, {"input": [{"role": "user", "content": [{"type": "input_image", "file_id": "file-unknown000001",
                                                              "chatgpt": {"mime": "image/jpeg", "width": 7, "height": 8, "size": 99}}]}]})
    parts = harness.upstream.payloads[-1][1]["messages"][-1]["content"]["parts"]
    assert parts[0]["width"] == 7 and parts[0]["height"] == 8 and parts[0]["size_bytes"] == 99
    # 直接给图片内容：发送前传上去
    import base64
    post(harness, key, {"input": [{"role": "user", "content": [
        {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(png).decode()}]}]})
    assert harness.upstream.payloads[-1][1]["messages"][-1]["content"]["parts"][0]["width"] == 2
    assert harness.client.delete("/v1/files/" + info["id"], headers=bearer(key)).json()["deleted"] is True
    assert harness.client.get("/v1/files/" + info["id"], headers=bearer(key)).status_code == 404
    assert harness.client.post("/v1/files", headers=bearer(key), json={"x": 1}).status_code == 400


def test_conversation_items_of_an_existing_conversation(harness):
    account = harness.add_account()
    key = harness.api_key()
    attach = {"attachments": [{"id": "file-photo0000001", "name": "a.jpg", "mimeType": "image/jpeg"}]}
    harness.upstream.conversations[CID] = build_document([
        ("root", None),
        ("q1", message("q1", "user", ctype="multimodal_text", status="finished_successfully", metadata=attach,
                       parts=[{"content_type": "image_asset_pointer", "asset_pointer": "file-service://file-photo0000001"}, "看这张"])),
        ("a1", message("a1", parts=["看到了"], status="finished_successfully", end_turn=True)),
        ("q2", message("q2", "user", parts=["再问"], status="finished_successfully")),
        ("t2", message("t2", ctype="thoughts", thoughts=[{"summary": "想一想", "content": "嗯"}], status="finished_successfully")),
        ("a2", message("a2", parts=["[下载](sandbox:/mnt/data/%E8%A1%A8.csv)"], status="finished_successfully", end_turn=True))])
    base = "/v1/conversations/%s/items" % CID
    data = harness.client.get(base, headers=bearer(key), params={"account": account["id"], "order": "asc"}).json()
    assert [i["id"] for i in data["data"]] == ["msg_q1", "msg_a1", "msg_q2", "rs_t2", "msg_a2"]
    q1 = data["data"][0]
    assert q1["role"] == "user" and q1["content"][0] == {"type": "input_text", "text": "看这张"}
    assert q1["content"][1]["file_id"] == "file-photo0000001"
    note = data["data"][-1]["content"][0]["annotations"][0]
    assert note["type"] == "container_file_citation" and note["container_id"] == "cntr_" + CID
    assert note["file_id"] == container_file_id("/mnt/data/%E8%A1%A8.csv") and note["filename"] == "表.csv"
    page = harness.client.get(base, headers=bearer(key), params={"limit": 2}).json()
    assert [i["id"] for i in page["data"]] == ["msg_a2", "rs_t2"] and page["has_more"] is True
    page = harness.client.get(base, headers=bearer(key), params={"limit": 2, "after": page["last_id"]}).json()
    assert [i["id"] for i in page["data"]] == ["msg_q2", "msg_a1"]
    assert harness.client.get(base + "/rs_t2", headers=bearer(key)).json()["summary"][0]["text"] == "**想一想**\n\n嗯"
    # 代码解释器生成的文件
    harness.upstream.sandbox[(CID, "a2", "/mnt/data/表.csv")] = (b"x,y\n1,2\n", "text/csv", "表.csv")
    files = harness.client.get("/v1/containers/cntr_%s/files" % CID, headers=bearer(key)).json()
    assert files["data"][0]["path"] == "/mnt/data/表.csv" and files["data"][0]["id"] == note["file_id"]
    r = harness.client.get("/v1/containers/cntr_%s/files/%s/content" % (CID, note["file_id"]), headers=bearer(key))
    assert r.status_code == 200 and r.content == b"x,y\n1,2\n"
    assert "filename*=UTF-8''%E8%A1%A8.csv" in r.headers["content-disposition"]
    bad = container_file_id("/etc/passwd")
    assert harness.client.get("/v1/containers/cntr_%s/files/%s/content" % (CID, bad), headers=bearer(key)).status_code == 400
    assert harness.client.get("/v1/conversations/not-there-123/items", headers=bearer(key)).status_code == 404
