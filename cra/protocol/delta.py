"""把 ChatGPT 网页版对话流里的补丁打回成完整的消息。

网页版的流（delta_encoding 为 "v1"）大多不是整条消息，而是一条条 JSON 补丁：

    {"p": "", "o": "add", "v": {"message": {...}, "conversation_id": "..."}, "c": 2}   新的一条消息，c 是它在这一轮里的序号
    {"p": "/message/content/parts/0", "o": "append", "v": "字"}                       在某个位置追加
    {"v": "字"}                                                                       省略 p 和 o：沿用上一次的
    {"p": "", "o": "patch", "v": [{"p": ..., "o": ..., "v": ...}, ...]}               一次改几处
    {"p": "/message/status", "o": "replace", "v": "finished_successfully"}

中间还夹着 {"type": "title_generation", ...}、{"type": "message_stream_complete"} 这类不属于消息的事件，
较老的格式则每次都发整条消息 {"message": {...}, "conversation_id": ..., "error": null}。

`DeltaDecoder.feed` 每收到一个对象就更新自己记着的消息，返回这一次动过哪些消息、新出现了哪些消息，
以及顺带的非消息事件。调用方任何时候都能读到每条消息现在完整的样子。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

_MISSING = object()


@dataclass
class Slot:
    """流里的一条消息。root 是上游 add 时给的整个对象，消息本身在 root["message"]。"""

    key: str
    root: dict[str, Any]
    arrival: int
    born_status: str = ""

    @property
    def message(self) -> dict[str, Any]:
        msg = self.root.get("message")
        return msg if isinstance(msg, dict) else {}


@dataclass
class Step:
    touched: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)

    def touch(self, key: str) -> None:
        if key not in self.touched:
            self.touched.append(key)


class DeltaDecoder:
    def __init__(self) -> None:
        self.slots: dict[str, Slot] = {}
        self.order: list[str] = []
        self.conversation_id = ""
        self._current: str | None = None
        self._c: str | None = None              # 上游给的序号
        self._alias: dict[str, str] = {}        # 序号被新消息复用后，这个序号现在指哪一条
        self._last_path: str | None = None
        self._last_op: str | None = None

    # ---- 对外 ----

    def feed(self, obj: Any) -> Step:
        step = Step()
        if not isinstance(obj, dict):
            return step   # 例如版本标记 "v1"
        self._note_conversation(obj)
        if self._is_patch(obj):
            self._apply_top(obj, step)
        elif isinstance(obj.get("message"), dict):
            self._apply_whole_message(obj, step)
        else:
            step.events.append(obj)
        error = obj.get("error")
        if error and not obj.get("type"):
            step.events.append({"type": "error", "error": error})
        return step

    def message(self, key: str) -> dict[str, Any]:
        slot = self.slots.get(key)
        return slot.message if slot else {}

    def messages(self) -> list[Slot]:
        return [self.slots[k] for k in self.order]

    # ---- 内部 ----

    @staticmethod
    def _is_patch(obj: dict[str, Any]) -> bool:
        if "o" in obj or "p" in obj:
            return True
        # 只有 v（可能带 c）的是“沿用上一次”的简写；带 type 或 message 的不是
        return "v" in obj and "type" not in obj and "message" not in obj

    def _note_conversation(self, obj: dict[str, Any]) -> None:
        for candidate in (obj, obj.get("v")):
            if isinstance(candidate, dict):
                cid = candidate.get("conversation_id")
                if isinstance(cid, str) and cid and not self.conversation_id:
                    self.conversation_id = cid

    def _apply_top(self, obj: dict[str, Any], step: Step) -> None:
        if obj.get("c") is not None:
            self._c = str(obj["c"])
            self._current = self._alias.get(self._c, self._c)
        # 省略了哪一项就沿用上一次（最外层）的那一项。只有 v 的简写最常见：
        #   {"v": "字"}                 接着往上次的位置追加
        #   {"v": [{"p":…, "o":…}, …]}  再来一次 patch（打完第一个 patch 以后正文都是这样来的）
        #   {"v": {"message": {…}}}     新的一条消息（相当于 p="" 的 add）
        value = obj.get("v")
        op = obj["o"] if "o" in obj else self._last_op
        path = obj["p"] if "p" in obj else self._last_path
        if "o" not in obj and "p" not in obj:
            if isinstance(value, dict) and isinstance(value.get("message"), dict):
                op, path = "add", ""
            elif isinstance(value, list) and value and all(isinstance(x, dict) and ("p" in x or "o" in x) for x in value):
                op = "patch"
        # 只记最外层的：patch 里面的几处改动不算“上一次”
        self._last_op = op
        if path is not None:
            self._last_path = path
        self._apply(op, path, value, step)

    def _apply(self, op: str | None, path: str | None, value: Any, step: Step) -> None:
        if op == "patch":
            for item in value if isinstance(value, list) else []:
                if isinstance(item, dict):
                    inner_op = item.get("o") or "append"
                    inner_path = item.get("p") or ""
                    self._apply(inner_op, inner_path, item.get("v"), step)
            return
        if op is None or path is None:
            return
        if path == "" and op in ("add", "replace"):
            self._new_slot(value, step)
            return
        slot = self._slot_for_patch(step)
        if slot is None:
            return
        if _apply_pointer(slot.root, path, op, value):
            step.touch(slot.key)

    def _new_slot(self, value: Any, step: Step) -> None:
        if not isinstance(value, dict):
            return
        mid = _message_id(value)
        if self._c is None:
            # 没有序号：同一条消息（id 相同）整条换掉，否则是新的一条
            key = next((k for k in self.order if mid and _message_id(self.slots[k].root) == mid), str(len(self.order)))
        else:
            key = self._alias.get(self._c, self._c)
            if key in self.slots and _message_id(self.slots[key].root) not in ("", mid):
                # 序号被新的一条消息复用了：新的另起一个名字，旧的原样留着
                key = self._c + "#" + str(len(self.order))
                self._alias[self._c] = key
        if key not in self.slots:
            msg = value.get("message") if isinstance(value.get("message"), dict) else {}
            self.slots[key] = Slot(key=key, root=value, arrival=len(self.order), born_status=str(msg.get("status") or ""))
            self.order.append(key)
            step.created.append(key)
        else:
            self.slots[key].root = value
        self._current = key
        step.touch(key)
        self._note_conversation(value)

    def _slot_for_patch(self, step: Step) -> Slot | None:
        if self._current is not None and self._current in self.slots:
            return self.slots[self._current]
        if self.order:
            return self.slots[self.order[-1]]
        return None

    def _apply_whole_message(self, obj: dict[str, Any], step: Step) -> None:
        """旧格式：每次都是整条消息。按消息 id 记。"""
        mid = _message_id(obj) or str(len(self.order))
        key = "id:" + mid
        if key not in self.slots:
            status = str(obj["message"].get("status") or "")
            self.slots[key] = Slot(key=key, root=dict(obj), arrival=len(self.order), born_status=status)
            self.order.append(key)
            step.created.append(key)
        else:
            self.slots[key].root = dict(obj)
        self._current = key
        step.touch(key)


def _message_id(root: dict[str, Any]) -> str:
    msg = root.get("message")
    return str(msg.get("id") or "") if isinstance(msg, dict) else ""


def _tokens(path: str) -> list[str]:
    if not path:
        return []
    parts = path.split("/")
    if parts and parts[0] == "":
        parts = parts[1:]
    return [p.replace("~1", "/").replace("~0", "~") for p in parts]


def _child(container: Any, token: str) -> Any:
    if isinstance(container, dict):
        return container.get(token, _MISSING)
    if isinstance(container, list) and token.isdigit() and int(token) < len(container):
        return container[int(token)]
    return _MISSING


def _apply_pointer(root: dict[str, Any], path: str, op: str, value: Any) -> bool:
    """在 root 上按 JSON 指针改一处，改了返回 True。"""
    tokens = _tokens(path)
    if not tokens:
        return False
    parent: Any = root
    for index, token in enumerate(tokens[:-1]):
        nxt = _child(parent, token)
        if nxt is _MISSING or nxt is None:
            if not isinstance(parent, dict):
                return False
            nxt = [] if tokens[index + 1].isdigit() else {}
            parent[token] = nxt
        parent = nxt
    last = tokens[-1]
    current = _child(parent, last)

    if op == "append":
        if current is _MISSING or current is None:
            return _put(parent, last, value)
        if isinstance(current, str):
            return _put(parent, last, current + (value if isinstance(value, str) else str(value or "")))
        if isinstance(current, list):
            if isinstance(value, list):
                current.extend(value)
            else:
                current.append(value)
            return True
        if isinstance(current, dict) and isinstance(value, dict):
            current.update(value)
            return True
        return _put(parent, last, value)
    if op in ("replace", "add"):
        return _put(parent, last, value)
    if op == "remove":
        if isinstance(parent, dict) and last in parent:
            del parent[last]
            return True
        if isinstance(parent, list) and last.isdigit() and int(last) < len(parent):
            del parent[int(last)]
            return True
        return False
    if op == "truncate":
        if isinstance(current, (str, list)) and isinstance(value, int):
            return _put(parent, last, current[:value])
        return False
    return False


def _put(parent: Any, token: str, value: Any) -> bool:
    if isinstance(parent, dict):
        parent[token] = value
        return True
    if isinstance(parent, list):
        if token == "-":
            parent.append(value)
            return True
        if token.isdigit():
            index = int(token)
            if index < len(parent):
                parent[index] = value
                return True
            if index == len(parent):
                parent.append(value)
                return True
    return False
