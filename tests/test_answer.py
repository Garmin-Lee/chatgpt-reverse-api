"""一轮回答流 → 事件：拼字、改写时只发变化的部分、工具和思考单独给、写完立刻结束。"""
from __future__ import annotations

import json
import random

from cra.protocol.answer import AnswerAssembler
from cra.protocol.text import TextDiff
from samples import (CID, add, append, done_patch, frames, head_events, message, more, simple_turn, tail_events)


def run(events, **kwargs):
    assembler = AnswerAssembler(**kwargs)
    out = []
    for data in frames(events):
        out += assembler.feed_data(data)
    out += assembler.close()
    return assembler, out


def replay(out, kind="text"):
    """照调用方的做法把 back / delta 拼起来。"""
    text = ""
    for event in out:
        if event.kind == kind:
            if event.data["back"]:
                text = text[:-event.data["back"]]
            text += event.data["delta"]
    return text


def kinds(out):
    return [e.kind for e in out]


def test_simple_answer():
    assembler, out = run(simple_turn(["你", "好，", "世界", "。"]))
    assert replay(out) == "你好，世界。"
    assert assembler.text == "你好，世界。"
    assert out[0].kind == "conversation" and out[0].data["conversation_id"] == CID
    finish = [e for e in out if e.kind == "finish"]
    assert len(finish) == 1 and finish[0].data == {"message_id": "reply-1", "end_turn": True}
    assert assembler.title == "测试标题"
    # 只往后长的时候从不退回
    assert all(e.data["back"] == 0 for e in out if e.kind == "text")


def test_finishes_on_end_turn_without_waiting_for_tail():
    events = simple_turn(["一", "二"])
    cut = next(i for i, e in enumerate(events) if isinstance(e, dict) and e.get("o") == "patch")
    assembler = AnswerAssembler()
    for data in frames(events)[:cut + 1]:
        assembler.feed_data(data)
    assert assembler.finished and assembler.end_message_id == "reply-1"
    # 写完以后再来的事件都不处理
    assert assembler.feed_data(json.dumps({"type": "title_generation", "title": "晚到"})) == []


def test_rewrite_sends_only_the_changed_part():
    """上游把已经写出来的正文整段改写（引用标注换成文字）时，只退回变了的那一点，不把整段重发。"""
    long_text = "这是很长的一段回答，" * 50
    events = head_events()
    events.append(add(1, message("reply-1", parts=[long_text])))
    events.append(append("最后一句 citeturn0search0"))
    # 上游用 replace 把整段换成整理后的文字：前面一模一样，只有结尾变了
    events.append({"p": "/message/content/parts/0", "o": "replace", "v": long_text + "最后一句[1]。"})
    events.append(done_patch())
    events += tail_events()
    assembler, out = run(events)
    final = long_text + "最后一句[1]。"
    assert replay(out) == final == assembler.text
    texts = [e for e in out if e.kind == "text"]
    sent = sum(len(e.data["delta"]) for e in texts)
    # 总共发出去的字只比最终正文多一点点（整段重发会是两倍多）
    assert sent < len(final) + 10
    assert max(e.data["back"] for e in texts) < 10


def test_unfinished_annotation_is_held_back():
    events = head_events()
    events.append(add(1, message("reply-1", parts=["看这里 "])))
    events.append(append("url示例"))
    events.append(more("https://example.com/a 就行"))
    events.append(done_patch())
    assembler, out = run(events)
    assert replay(out) == "看这里 [示例](https://example.com/a) 就行"
    # 标注写到一半时，私有区字符从没发出去过
    assert all("" not in e.data["delta"] for e in out if e.kind == "text")


def test_tool_call_is_not_mixed_into_text():
    events = head_events()
    events.append(add(1, message("call-1", parts=None, ctype="code", text="import math\n", recipient="python")))
    events.append(append("print(math.pi)", "/message/content/text"))
    events.append({"p": "/message/status", "o": "replace", "v": "finished_successfully"})
    events.append(add(2, message("out-1", "tool", ctype="execution_output", text="3.14159", name="python",
                                 status="finished_successfully")))
    events.append(add(3, message("reply-1", parts=["结果是 "])))
    events.append(append("3.14。"))
    events.append(done_patch())
    assembler, out = run(events)
    assert replay(out) == "结果是 3.14。"
    tools = [e for e in out if e.kind == "tool"]
    assert len(tools) == 1 and tools[0].data == {"name": "python", "message_id": "call-1"}
    assert "print" not in assembler.text and "3.14159" not in assembler.text
    assert assembler.tool_calls == 1


def test_thinking_again_after_text_and_second_reply():
    events = head_events()
    events.append(add(1, message("think-1", ctype="thoughts", thoughts=[{"summary": "先想", "content": "想一想"}])))
    events.append({"p": "/message/status", "o": "replace", "v": "finished_successfully"})
    events.append(add(2, message("reply-1", parts=["第一段"])))
    events.append({"p": "/message/status", "o": "replace", "v": "finished_successfully"})
    events.append(add(3, message("think-2", ctype="thoughts", thoughts=[{"summary": "再想", "content": "又想了想"}])))
    events.append(add(4, message("reply-2", parts=["第二段"])))
    events.append(done_patch())
    assembler, out = run(events, reasoning=True)
    thinking = [e.data["after_text"] for e in out if e.kind == "thinking"]
    assert thinking == [False, True]
    assert replay(out) == "第一段\n\n第二段"
    assert replay(out, "reasoning") == "先想\n想一想\n\n再想\n又想了想"
    titles = [e.data["title"] for e in out if e.kind == "reasoning"]
    assert titles[0] == "先想" and titles[-1] == "再想"
    assert [e for e in out if e.kind == "finish"][0].data["message_id"] == "reply-2"


def test_reasoning_not_sent_unless_asked():
    events = head_events()
    events.append(add(1, message("think-1", ctype="thoughts", thoughts=[{"summary": "想", "content": "内容"}])))
    events.append(add(2, message("reply-1", parts=["答"])))
    events.append(done_patch())
    _, out = run(events)
    assert "reasoning" not in kinds(out)
    assert "thinking" in kinds(out)


def test_history_replayed_before_question_is_ignored():
    """接着问时上游可能先把以前的消息再发一遍：这些不算这一轮的回答。"""
    events = ["v1"]
    events.append(add(0, message("old-reply", parts=["以前的回答"], status="finished_successfully", end_turn=True)))
    events.append(add(1, message("user-2", "user", parts=["新问题"], status="finished_successfully")))
    events.append(add(2, message("reply-2", parts=["新的回答"])))
    events.append(done_patch())
    assembler, out = run(events)
    assert replay(out) == "新的回答"
    assert [e for e in out if e.kind == "finish"][0].data["message_id"] == "reply-2"


def test_hidden_and_preamble_are_not_answer_text():
    events = head_events()
    events.append(add(1, message("pre-1", parts=["我先查一下资料。"], metadata={"is_thinking_preamble_message": True})))
    events.append(add(2, message("hidden-1", parts=["看不见的字"], metadata={"is_visually_hidden_from_conversation": True})))
    events.append(add(3, message("reply-1", parts=["正文"])))
    events.append(done_patch())
    assembler, out = run(events)
    assert replay(out) == "正文"


def test_reused_slot_number_keeps_both_messages():
    events = head_events()
    events.append(add(1, message("reply-1", parts=["第一条"], status="in_progress")))
    events.append({"p": "/message/status", "o": "replace", "v": "finished_successfully"})
    events.append(add(1, message("reply-2", parts=["第二条"])))
    events.append(done_patch())
    _, out = run(events)
    assert replay(out) == "第一条\n\n第二条"


def test_legacy_whole_message_format():
    events = []
    for status, text in (("in_progress", "旧"), ("in_progress", "旧格式"), ("finished_successfully", "旧格式的回答")):
        msg = message("reply-1", parts=[text], status=status, end_turn=True if status.startswith("finished") else None)
        events.append({"message": msg, "conversation_id": CID, "error": None})
    assembler, out = run(events)
    assert replay(out) == "旧格式的回答"
    assert assembler.end_message_id == "reply-1"


def test_closed_stream_without_end_turn():
    events = head_events()
    events.append(add(1, message("reply-1", parts=["写到一半"])))
    assembler = AnswerAssembler()
    out = []
    for data in [json.dumps(e, ensure_ascii=False) for e in events]:
        out += assembler.feed_data(data)
    out += assembler.close()
    finish = [e for e in out if e.kind == "finish"]
    assert finish[0].data == {"message_id": "reply-1", "end_turn": False}
    assert replay(out) == "写到一半"


def test_moderation_block_and_error_event():
    events = head_events()
    events.append({"type": "moderation", "moderation_response": {"blocked": True}, "conversation_id": CID})
    _, out = run(events)
    assert any(e.kind == "error" and e.data["code"] == "content_blocked" for e in out)
    _, out = run(["v1", {"error": "Something went wrong"}])
    assert any(e.kind == "error" and e.data["code"] == "upstream" for e in out)


def test_patch_ops_truncate_and_remove():
    events = head_events()
    events.append(add(1, message("reply-1", parts=["abcdef"], metadata={"tmp": 1})))
    events.append({"p": "", "o": "patch", "v": [
        {"p": "/message/content/parts/0", "o": "truncate", "v": 3},
        {"p": "/message/metadata/tmp", "o": "remove"},
        {"p": "/message/content/parts/0", "o": "append", "v": "XYZ"},
    ]})
    events.append(done_patch())
    assembler, out = run(events)
    assert replay(out) == "abcXYZ"
    assert "tmp" not in assembler.decoder.message("1")["metadata"]


def test_text_diff_property():
    """任意改写序列：按 (back, delta) 拼回来的总是和目标一样，而且退回的不多于必要。"""
    rnd = random.Random(7)
    alphabet = "甲乙丙丁ab \n。"
    for _ in range(300):
        diff, shown, target = TextDiff(), "", ""
        for _ in range(30):
            action = rnd.random()
            if action < 0.6:
                target += "".join(rnd.choice(alphabet) for _ in range(rnd.randint(1, 5)))
            elif action < 0.85 and target:
                cut = rnd.randint(0, len(target))
                target = target[:cut] + "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 4)))
            else:
                target = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 20)))
            before = shown
            back, delta = diff.update(target)
            shown = (shown[:-back] if back else shown) + delta
            assert shown == target
            keep = len(before) - back
            assert before[:keep] == target[:keep]
            assert keep == len(before) or keep == len(target) or before[keep] != target[keep]


def test_web_v1_shorthand_format():
    """网页版现在的实际格式：新消息用 {"v": {"message": …}} 简写，第一个 patch 之后正文全是 {"v": [ … ]}，
    每次除了正文还顺带改 metadata。正文不能因为 patch 里最后一处改的是 metadata 就写错地方。"""
    def system(mid):
        return message(mid, "system", parts=[""], status="finished_successfully", end_turn=True,
                       metadata={"is_visually_hidden_from_conversation": True})

    events = ["v1", {"type": "resume_conversation_token", "token": "x", "conversation_id": CID}]
    events.append({"p": "", "o": "add", "v": {"message": message("u1", "user", parts=["介绍长江"], status="finished_successfully"),
                                              "conversation_id": CID}})
    events.append({"v": {"message": system("s1"), "conversation_id": CID}})
    events.append({"v": {"message": system("s2"), "conversation_id": CID}})
    reply = message("r1", parts=["长"], metadata={"model_dil_v2": {"constants": {"0": "长"}, "fallbackMarkdown": "长"}})
    events.append({"v": {"message": reply, "conversation_id": CID}})

    def piece(text, total):
        return [{"p": "/message/content/parts/0", "o": "append", "v": text},
                {"p": "/message/metadata/model_dil_v2/constants", "o": "append", "v": {"0": total}},
                {"p": "/message/metadata/model_dil_v2/fallbackMarkdown", "o": "append", "v": text}]

    total = "长"
    for index, text in enumerate(["江是中国第一大", "河，也是世界", "第三长河。"]):
        total += text
        events.append({"o": "patch", "v": piece(text, total)} if index == 0 else {"v": piece(text, total)})
    events.append({"v": [{"p": "/message/status", "o": "replace", "v": "finished_successfully"},
                         {"p": "/message/end_turn", "o": "replace", "v": True},
                         {"p": "/message/metadata", "o": "append", "v": {"is_complete": True}}]})
    events.append({"type": "message_marker", "conversation_id": CID, "message_id": "r1", "marker": "last_token"})
    assembler, out = run(events)
    assert replay(out) == "长江是中国第一大河，也是世界第三长河。"
    assert assembler.end_message_id == "r1"
    metadata = assembler.decoder.message(next(k for k in assembler.decoder.order
                                              if assembler.decoder.message(k).get("id") == "r1"))["metadata"]
    assert metadata["model_dil_v2"]["fallbackMarkdown"] == "长江是中国第一大河，也是世界第三长河。"
