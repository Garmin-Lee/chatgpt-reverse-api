"""协议层的零件：SSE 解码、正文整理、会话文档读回、工作量证明、turnstile、凭证、图片、请求体、错误。"""
from __future__ import annotations

import base64
import hashlib
import json

import pytest

from cra.protocol import credentials, dx, media, proof
from cra.protocol.document import ConversationDocument, async_images, steps_of
from cra.protocol.sse import SSEDecoder
from cra.protocol.text import clean_text
from cra.upstream.errors import from_response
from cra.upstream.payload import Attachment, OutgoingMessage, conversation_payload, normalize_effort
from samples import access_token, build_document, fake_jwt, message, node, png_bytes

# ---- SSE ----


def test_sse_split_anywhere():
    raw = ("event: delta\r\ndata: {\"a\": 1}\r\n\r\n: 注释\n\ndata: 第一行\ndata: 第二行\n\n"
           "data: 中文\rdata: 跨\r\r").encode("utf-8")
    for size in (1, 2, 3, 7, len(raw)):
        decoder = SSEDecoder()
        events = []
        for i in range(0, len(raw), size):
            events += decoder.feed_bytes(raw[i:i + size])
        events += decoder.close()
        assert [(e.event, e.data) for e in events] == [
            ("delta", '{"a": 1}'), ("message", "第一行\n第二行"), ("message", "中文\n跨")]


def test_sse_close_flushes_last_event():
    decoder = SSEDecoder()
    assert decoder.feed("data: 没有空行结尾") == []
    assert [e.data for e in decoder.close()] == ["没有空行结尾"]


# ---- 正文整理 ----


def test_clean_text_annotations():
    assert clean_text("见 url官网https://example.com。") == "见 [官网](https://example.com)。"
    assert clean_text("结论 citeturn0search1。") == "结论。"
    assert clean_text("城市 entity[\"city\",\"上海\"] 很大") == "城市 上海 很大"
    assert clean_text("还没写完 citetu") == "还没写完 "
    assert clean_text("坏链接 url字javascript:alert(1)") == "坏链接 字"
    assert clean_text("普通文字") == "普通文字"


# ---- 会话文档 ----


def _doc():
    t0 = 1_700_000_000.0
    python_meta = {"reasoning_status": "is_reasoning"}
    output_meta = {
        "reasoning_status": "is_reasoning",
        "aggregate_result": {
            "status": "success", "code": "crop(img)",
            "messages": [{"message_type": "stream", "text": "裁好了\n"},
                         {"message_type": "image", "image_url": "sediment://file_00000000abcdef0123456789", "width": 300,
                          "height": 200}],
        },
    }
    search_meta = {
        "reasoning_status": "is_reasoning", "reasoning_title": "已搜索 2 个网站",
        "search_result_groups": [{"domain": "example.com", "entries": [
            {"url": "https://example.com/a", "title": "甲", "attribution": "Example"},
            {"url": "https://example.com/a", "title": "重复的", "attribution": "Example"},
            {"url": "javascript:alert(1)", "title": "坏的"},
            {"url": "https://example.org/b", "title": "乙"},
        ]}],
    }
    reply_meta = {
        "search_result_groups": [{"domain": "example.com", "entries": [
            {"url": "https://example.com/a", "title": "甲", "attribution": "Example",
             "ref_id": {"turn_index": 3, "ref_type": "search", "ref_index": 0}},
        ]}],
        "model_dil_v2": {
            "code": 'x(AsyncImage, {query: "cat", "__resolutionId": __dilConstants["7"]}); y(AsyncImage, {"__resolutionId": "r2"})',
            "constants": {"7": "r1"},
            "appData": {"opGenui": {"componentResults": {
                "r1": {"status": "resolved", "state": {"images": [
                    {"thumbnail_url": "https://images.openai.com/thumb.jpg", "content_url": "https://images.openai.com/full.jpg",
                     "content_size": {"width": 640, "height": 480}, "title": "猫", "url": "https://example.com/cat"},
                    {"thumbnail_url": "https://evil.example/x.jpg"},
                ]}},
            }}},
        },
    }
    chain = [
        ("root", None),
        ("sys", message("sys", "system", parts=[""], status="finished_successfully", create_time=t0)),
        ("q1", message("q1", "user", parts=["第一问"], status="finished_successfully", create_time=t0 + 1)),
        ("pre", message("pre", parts=["我先查一下。"], status="finished_successfully",
                        metadata={"is_thinking_preamble_message": True}, create_time=t0 + 2)),
        ("th", message("th", ctype="thoughts", thoughts=[{"summary": "看图", "content": "先把图裁一下"},
                                                         {"summary": "已搜索 2 个网站", "content": ""}],
                       status="finished_successfully", create_time=t0 + 3)),
        ("code", message("code", ctype="code", text="crop(img)", recipient="python", status="finished_successfully",
                         metadata=python_meta, create_time=t0 + 4)),
        ("out", message("out", "tool", ctype="execution_output", text="裁好了", name="python",
                        status="finished_successfully", metadata=output_meta, create_time=t0 + 5)),
        ("web", message("web", "tool", ctype="text", parts=[""], name="web.run", status="finished_successfully",
                        metadata=search_meta, create_time=t0 + 6)),
        ("recap", message("recap", ctype="reasoning_recap", text="思考了 12 秒", status="finished_successfully",
                          metadata={"finished_duration_sec": 12}, create_time=t0 + 7)),
        ("a1", message("a1", parts=['答案在这 <Cite refs={["turn3search0"]}/> citeturn3search0。'],
                       status="finished_successfully", end_turn=True, metadata=reply_meta, create_time=t0 + 8)),
        ("hid", message("hid", parts=["藏起来的"], status="finished_successfully",
                        metadata={"is_visually_hidden_from_conversation": True}, create_time=t0 + 9)),
        ("q2", message("q2", "user", parts=["第二问"], status="finished_successfully", create_time=t0 + 10)),
        ("a2", message("a2", parts=["写到一半"], status="in_progress", create_time=t0 + 11)),
    ]
    return build_document(chain, title="测试会话"), t0


def test_turn_after_done_and_pending():
    raw, t0 = _doc()
    doc = ConversationDocument(raw)
    first = doc.turn_after("")
    assert first.state == "done"
    assert first.text == "答案在这 <Cite refs={[\"turn3search0\"]}/>。"
    assert first.tool_calls == 1
    assert first.title == "测试会话"
    second = doc.turn_after("hid")
    assert second.state == "pending" and second.text == "写到一半"
    # after 记错了：退回到当前这一支上 since 之后的最后一句提问
    fallback = doc.turn_after("not-in-mapping", since=t0 + 10)
    assert fallback.state == "pending" and fallback.text == "写到一半"
    assert doc.turn_after("not-in-mapping", since=t0 + 99).state == "none"
    assert ConversationDocument({}).turn_after("").as_dict() == {"state": "none", "title": ""}


def test_turn_stops_at_next_question():
    raw, _ = _doc()
    doc = ConversationDocument(raw)
    result = doc.turn_after("")
    assert "写到一半" not in result.text
    assert result.message_id == "hid"


def test_steps_of_turn():
    raw, _ = _doc()
    steps = ConversationDocument(raw).turn_after("").steps
    assert steps["seconds"] == 12
    types = [s["type"] for s in steps["reasoning"]]
    assert types == ["preamble", "thought", "python", "search"]   # 只有“已搜索 n 个网站”的摘要被并掉了
    python = steps["reasoning"][2]
    assert python["code"] == "crop(img)" and python["output"] == "裁好了"
    assert python["images"] == [{"file_id": "file_00000000abcdef0123456789", "width": 300, "height": 200}]
    search = steps["reasoning"][3]
    assert search["count"] == 2
    assert [s["url"] for s in search["sources"]] == ["https://example.com/a", "https://example.org/b"]
    assert steps["visible"] == []


def test_visible_python_step():
    code = message("c", ctype="code", text="print(1)", recipient="python", status="finished_successfully")
    out = message("o", "tool", ctype="execution_output", text="1", name="python", status="finished_successfully",
                  metadata={"aggregate_result": {"status": "failed_with_in_kernel_exception", "messages": []}})
    steps = steps_of([code, out])
    assert steps["reasoning"] == []
    assert steps["visible"] == [{"type": "python", "code": "print(1)", "output": "1", "images": [], "failed": True}]


def test_extras_images_citations_and_steps():
    raw, _ = _doc()
    extras = ConversationDocument(raw).extras(with_steps=True)
    first = next(e for e in extras if e["message_id"] == "a1")
    assert first["head"].startswith("答案在这")
    assert first["citations"] == {"turn3search0": {"url": "https://example.com/a", "title": "甲", "site": "Example"}}
    assert first["images"][0]["status"] == "resolved"
    assert first["images"][0]["items"] == [{"thumb": "https://images.openai.com/thumb.jpg",
                                            "full": "https://images.openai.com/full.jpg", "width": 640, "height": 480,
                                            "title": "猫", "page": "https://example.com/cat"}]
    assert first["images"][1] == {"status": "pending", "items": []}
    assert first["steps"]["seconds"] == 12
    second = next(e for e in extras if e["message_id"] == "a2")
    assert second["steps"]["reasoning"] == []
    assert ConversationDocument(raw).extras() and all("steps" not in e for e in ConversationDocument(raw).extras())


def test_branch_follows_current_node():
    chain = [("root", None), ("q", message("q", "user", parts=["问"], status="finished_successfully", create_time=1)),
             ("a", message("a", parts=["旧回答"], status="finished_successfully", end_turn=True, create_time=2))]
    newer = message("b", parts=["新回答"], status="finished_successfully", end_turn=True, create_time=3)
    raw = build_document(chain, extra={"b": node("b", newer, "q", [])}, current="b")
    doc = ConversationDocument(raw)
    assert doc.branch() == ["root", "q", "b"]
    assert doc.turn_after("").text == "新回答"


def test_async_images_without_dil():
    assert async_images(message("x", parts=["无"])) == []


# ---- 工作量证明 ----


def test_requirements_and_proof_token():
    env = proof.BrowserEnv(user_agent="Mozilla/5.0 test", build="prod-test")
    token = proof.requirements_token(env)
    assert token.startswith("gAAAAAC")
    snapshot = json.loads(base64.b64decode(token[7:]))
    assert snapshot[4] == "Mozilla/5.0 test" and len(snapshot) == 25

    seed, difficulty = "0.123456", "0fffff"
    answer = proof.proof_token(seed, difficulty, env)
    assert answer.startswith("gAAAAAB")
    encoded = answer[7:]
    digest = hashlib.sha3_512((seed + encoded).encode()).digest()
    assert digest[:3] <= bytes.fromhex(difficulty)
    fields = json.loads(base64.b64decode(encoded))
    assert fields[9] == fields[3] >> 1
    with pytest.raises(ValueError):
        proof.proof_token(seed, "000000", env, limit=5)


def test_js_date_string():
    text = proof.js_date_string("Asia/Shanghai", now=0)
    assert text == "Thu Jan 01 1970 08:00:00 GMT+0800 (China Standard Time)"


# ---- turnstile ----


def _encode(program, key):
    return base64.b64encode(dx.xor_text(json.dumps(program), key).encode()).decode()


def test_dx_program_runs():
    key = "secret-p"
    program = [
        [2, 50, "abc"], [2, 51, "def"], [5, 50, 51],          # 50 = "abcdef"
        [2, 52, 2], [2, 53, 3], [5, 52, 53],                  # 52 = 5
        [6, 54, 10, 55], [2, 55, "Math"],                     # 取 window 上的属性（55 还没定义）
        [8, 56, 16],                                          # 56 = 密钥
        [7, 3, 50],                                           # 输出 50
    ]
    assert dx.solve_dx(_encode(program, key), key) == base64.b64encode(b"abcdef").decode()


def test_dx_functions_and_bad_input():
    key = "k"
    program = [
        [2, 60, "x"],
        [30, 61, "f", [62], [[5, 60, 62], [7, 3, 60]]],      # 定义 f(62)：60 += 62 再输出
        [2, 63, "yz"],
        [17, 64, 61, 63],
    ]
    assert base64.b64decode(dx.solve_dx(_encode(program, key), key)).decode() == "xyz"
    assert dx.solve_dx("不是base64", key) == ""
    assert dx.solve_dx(_encode({"a": 1}, key), key) == ""
    assert dx.js_string(1.0) == "1" and dx.js_string([1, None, "a"]) == "1,,a" and dx.js_string(True) == "true"


# ---- 凭证 ----


def test_token_facts_and_imports():
    token = access_token("a@example.com", exp=2_000_000_000, plan="pro")
    facts = credentials.token_facts(token)
    assert facts["expires_at"] == 2_000_000_000 and facts["email"] == "a@example.com" and facts["plan"] == "pro"

    session = json.dumps({"user": {"email": "b@example.com"}, "accessToken": token, "sessionToken": "sess-xyz",
                          "account": {"planType": "plus"}})
    parsed = credentials.parse_import("auto", session)
    assert parsed["access_token"] == token and parsed["session_token"] == "sess-xyz"
    assert parsed["email"] == "b@example.com" and parsed["plan"] == "plus"

    codex = json.dumps({"tokens": {"access_token": token, "refresh_token": "rt_" + "x" * 30,
                                   "id_token": fake_jwt({"email": "c@example.com"})}})
    parsed = credentials.parse_import("auto", codex)
    assert parsed["client_id"] == credentials.CODEX_CLIENT_ID and parsed["refresh_token"].startswith("rt_")

    assert credentials.parse_import("auto", "Bearer " + token)["access_token"] == token
    assert credentials.parse_import("auto", "rt_" + "y" * 40)["refresh_token"].startswith("rt_")
    for bad_kind, bad in (("access_token", "abc"), ("session", "{}"), ("session", "[1]"), ("auto", "   ")):
        with pytest.raises(credentials.CredentialError):
            credentials.parse_import(bad_kind, bad)


# ---- 图片 ----


def test_media_sizes():
    png = png_bytes(5, 4)
    assert media.sniff_mime(png) == "image/png" and media.image_size(png) == (5, 4)
    gif = b"GIF89a" + (7).to_bytes(2, "little") + (9).to_bytes(2, "little") + b"\x00" * 10
    assert media.sniff_mime(gif) == "image/gif" and media.image_size(gif) == (7, 9)
    jpeg = (b"\xff\xd8\xff\xe0\x00\x04ab" + b"\xff\xc0\x00\x0b\x08" + (12).to_bytes(2, "big") + (34).to_bytes(2, "big")
            + b"\x01\x01\x11\x00")
    assert media.sniff_mime(jpeg) == "image/jpeg" and media.image_size(jpeg) == (34, 12)
    assert media.image_size(b"not an image") == (0, 0)


# ---- 请求体 ----


def test_conversation_payload():
    image = Attachment(file_id="file-abc12345", name="a.png", mime="image/png", size=10, width=3, height=2)
    doc = Attachment(file_id="file-def67890", name="b.pdf", mime="application/pdf", size=20)
    msg = OutgoingMessage(role="user", text="看图", attachments=[image, doc])
    payload = conversation_payload([msg], model="gpt-x", conversation_id="conv-1", parent_message_id="p-1",
                                   effort="xhigh", temporary=False)
    sent = payload["messages"][0]
    assert sent["content"]["content_type"] == "multimodal_text"
    assert sent["content"]["parts"][0]["asset_pointer"] == "file-service://file-abc12345"
    assert sent["content"]["parts"][-1] == "看图"
    assert [a["id"] for a in sent["metadata"]["attachments"]] == ["file-abc12345", "file-def67890"]
    assert payload["conversation_id"] == "conv-1" and payload["parent_message_id"] == "p-1"
    assert payload["history_and_training_disabled"] is False and payload["thinking_effort"] == "xhigh"
    assert payload["timezone_offset_min"] == -480
    plain = conversation_payload([OutgoingMessage(role="user", text="hi")], temporary=True)
    assert plain["history_and_training_disabled"] is True and "conversation_id" not in plain
    assert plain["messages"][0]["content"] == {"content_type": "text", "parts": ["hi"]}
    assert normalize_effort("low") == "min" and normalize_effort("medium") == "standard"
    assert normalize_effort("high") == "extended" and normalize_effort("XHigh") == "xhigh" and normalize_effort("max") == "max"
    assert normalize_effort("turbo") == ""


# ---- 错误 ----


def test_error_mapping():
    assert from_response(401, "{}").code == "unauthorized"
    assert from_response(403, "<html>Just a moment...</html>").code == "challenge"
    limited = from_response(429, json.dumps({"detail": {"code": "x", "message": "slow down", "clears_in": 120}}))
    assert limited.code == "rate_limited" and limited.retry_after == 120 and limited.switchable
    capped = from_response(400, json.dumps({"detail": {"code": "model_cap_exceeded", "message": "cap"}}))
    assert capped.code == "model_quota" and capped.http_status == 429
    assert from_response(404, "").http_status == 404
    assert from_response(500, "oops").code == "upstream"
    assert from_response(418, "teapot").code == "bad_request"


def test_image_gen_and_container_exec_steps():
    from cra.protocol.messages import tool_name
    call = message("g", ctype="code", text="{}", recipient="t2uay3k.sj1i4kz", status="finished_successfully",
                   metadata={"image_gen_estimated_duration_ms": 30000})
    assert tool_name(call) == "image_gen"
    pic = {"content_type": "image_asset_pointer", "asset_pointer": "sediment://file_00000000a2308209a178b009e84024de",
           "width": 1024, "height": 1536, "metadata": {"generation": {"gen_id": "x"}}}
    out = message("go", "tool", ctype="multimodal_text", parts=[pic], name="t2uay3k.sj1i4kz", status="finished_successfully",
                  metadata={"image_gen_title": "信息图"})
    code = message("c", ctype="code", text="ls /mnt/data", recipient="container.exec", status="finished_successfully")
    run = message("o", "tool", ctype="execution_output", text="a.png", name="container.exec", status="finished_successfully")
    steps = steps_of([call, out, code, run])
    assert steps["visible"][0] == {"type": "image_gen", "title": "信息图",
                                   "images": [{"file_id": "file_00000000a2308209a178b009e84024de", "width": 1024, "height": 1536}]}
    assert steps["visible"][1]["type"] == "python" and steps["visible"][1]["code"] == "ls /mnt/data" and steps["visible"][1]["output"] == "a.png"
    # 用户自己发的照片不算生成的图片
    user_pic = message("u", "user", ctype="multimodal_text", parts=[pic], status="finished_successfully")
    assert steps_of([user_pic])["visible"] == []


def test_sandbox_message():
    raw = build_document([
        ("q", message("q", "user", parts=["做个文件"], status="finished_successfully", create_time=1)),
        ("a", message("a", parts=["[下载](sandbox:/mnt/data/表.csv)"], status="finished_successfully", end_turn=True, create_time=2)),
    ])
    doc = ConversationDocument(raw)
    assert doc.sandbox_message("/mnt/data/表.csv") == "a"
    assert doc.sandbox_message("/mnt/data/别的.csv") == ""


def test_citations_turn_numbers_and_dates():
    """正文里的 turn 编号是这一轮的编号（turn386948search1），来源列表里是 turn_index 0：按序号对上，带发布日期（2026-12-13）。"""
    meta = {"search_result_groups": [{"domain": "moe.gov.cn", "entries": [
        {"url": "https://moe.gov.cn/a", "title": "教育部", "attribution": "moe.gov.cn", "pub_date": 1790208000.0,
         "ref_id": {"turn_index": 0, "ref_type": "search", "ref_index": 1}},
        {"url": "https://yz.chsi.com.cn/", "title": "研招网", "attribution": "yz.chsi.com.cn", "pub_date": None,
         "ref_id": {"turn_index": 0, "ref_type": "search", "ref_index": 0}},
    ]}]}
    from cra.protocol.document import citations_of
    msg = message("a", parts=["x"], metadata=meta)
    text = '考试时间。<Cite refs={["turn386948search1","turn386948search0","turn386948search9"]}/>'
    got = citations_of(msg, text)
    assert list(got) == ["turn386948search1", "turn386948search0"]
    assert got["turn386948search1"] == {"url": "https://moe.gov.cn/a", "title": "教育部", "site": "moe.gov.cn", "date": 1790208000}
    assert "date" not in got["turn386948search0"]
    # 原样对得上的照旧
    assert list(citations_of(msg, '<Cite refs={["turn0search0"]}/>')) == ["turn0search0"]


def test_question_parent():
    chain = [("root", None), ("q1", message("q1", "user", parts=["问一"], create_time=1)),
             ("a1", message("a1", parts=["答一"], end_turn=True, create_time=2)),
             ("q2", message("q2", "user", parts=["问二"], create_time=3)),
             ("t2", message("t2", parts=["想"], create_time=4)),
             ("a2", message("a2", parts=["答二"], end_turn=True, create_time=5))]
    doc = ConversationDocument(build_document(chain))
    assert doc.question_parent("a2") == "a1"
    assert doc.question_parent("a1") == "root"
    assert doc.question_parent("nope") == ""
