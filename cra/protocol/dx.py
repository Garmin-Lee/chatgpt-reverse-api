"""sentinel 的 turnstile 题目（dx）的解释器。

prepare 返回的 turnstile.dx 是一段字节码：base64 解开后再和 p（交上去的环境快照）逐字符异或，得到一个 JSON 数组，
每一项是一条指令 [操作码, 参数…]。指令在一组寄存器上运行，模拟浏览器里一小段脚本，最后由“输出”指令给出答案。

寄存器 9 是待执行的指令队列，10 是 window，16 是 p；其余寄存器开始时放着各操作码对应的函数，
所以“取寄存器里的函数再调用”也是常见写法。浏览器对象用字符串路径表示（"window.Math.random"），
调用时按路径识别。答案是输出字符串的 base64。
"""
from __future__ import annotations

import base64
import json
import random
import time
from typing import Any, Callable

STEP_LIMIT = 50_000
QUEUE, WINDOW, KEY = 9, 10, 16

_NATIVE_TEXT = {
    "window.Math": "[object Math]",
    "window.JSON": "[object JSON]",
    "window.Reflect": "[object Reflect]",
    "window.performance": "[object Performance]",
    "window.localStorage": "[object Storage]",
    "window.navigator": "[object Navigator]",
    "window.document": "[object HTMLDocument]",
}
_LOCAL_STORAGE_KEYS = [
    "oai-did",
    "oai/apps/hasSeenOnboarding",
    "statsig.stable_id.444584300",
    "statsig.session_id.444584300",
    "client-correlated-secret",
    "UiState.isNavigationCollapsed.1",
]


class Undefined:
    def __repr__(self) -> str:
        return "undefined"


UNDEFINED = Undefined()


def js_string(value: Any) -> str:
    """按 JavaScript 的 String(value) 规则转字符串。"""
    if value is None:
        return "null"
    if value is UNDEFINED:
        return "undefined"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float):
        if value != value:
            return "NaN"
        if value in (float("inf"), float("-inf")):
            return "Infinity" if value > 0 else "-Infinity"
        if value.is_integer() and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        if value in _NATIVE_TEXT:
            return _NATIVE_TEXT[value]
        if value.startswith("window.") and value.count(".") >= 2:
            return "function " + value.rsplit(".", 1)[1] + "() { [native code] }"
        return value
    if isinstance(value, list):
        return ",".join("" if v is None or v is UNDEFINED else js_string(v) for v in value)
    if isinstance(value, dict):
        return "[object Object]"
    if callable(value):
        return "function () { [native code] }"
    return str(value)


def xor_text(text: str, key: str) -> str:
    if not key:
        return text
    size = len(key)
    return "".join(chr(ord(ch) ^ ord(key[i % size])) for i, ch in enumerate(text))


def _number(value: Any) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(js_string(value).strip() or 0)
    except ValueError:
        return float("nan")


class DxMachine:
    def __init__(self, program: list[Any], key: str, clock: Callable[[], float] = time.perf_counter) -> None:
        self.key = key
        self.output = ""
        self._clock = clock
        self._t0 = clock()
        self._steps = 0
        self.regs: dict[Any, Any] = {
            1: self._xor, 2: self._load, 3: self._emit, 5: self._plus, 6: self._get, 7: self._call_ignore,
            8: self._copy, 11: self._clear, 12: self._self_ref, 13: self._call_catch, 14: self._json_parse,
            15: self._json_stringify, 17: self._call_store, 18: self._atob, 19: self._btoa, 20: self._if_equal,
            21: self._if_far, 22: self._try_block, 23: self._if_defined, 24: self._get, 25: self._nop,
            26: self._nop, 27: self._minus, 28: self._nop, 29: self._less, 30: self._function, 33: self._times,
            34: self._copy,
            QUEUE: list(program), WINDOW: "window", KEY: key,
        }

    # ---- 运行 ----

    def run(self) -> str:
        self._drain()
        return base64.b64encode(self.output.encode()).decode() if self.output else ""

    def _drain(self) -> None:
        while True:
            queue = self.regs.get(QUEUE)
            if not isinstance(queue, list) or not queue:
                return
            self._steps += 1
            if self._steps > STEP_LIMIT:
                raise RuntimeError("turnstile 指令太多")
            instruction = queue.pop(0)
            if not isinstance(instruction, list) or not instruction:
                continue
            handler = self._reg(instruction[0])
            if callable(handler):
                try:
                    handler(*instruction[1:])
                except Exception:   # 浏览器里单条指令出错不影响后面的
                    continue

    def _run_nested(self, program: Any) -> None:
        saved = self.regs.get(QUEUE)
        self.regs[QUEUE] = list(program) if isinstance(program, list) else []
        try:
            self._drain()
        finally:
            self.regs[QUEUE] = saved

    def _reg(self, index: Any) -> Any:
        key = int(index) if isinstance(index, float) and index.is_integer() else index
        return self.regs.get(key, UNDEFINED)

    def _set(self, index: Any, value: Any) -> None:
        key = int(index) if isinstance(index, float) and index.is_integer() else index
        self.regs[key] = value

    # ---- 浏览器对象 ----

    def _property(self, obj: Any, name: Any) -> Any:
        if isinstance(obj, dict):
            return obj.get(js_string(name), UNDEFINED)
        if isinstance(obj, list):
            if js_string(name) == "length":
                return len(obj)
            try:
                return obj[int(_number(name))]
            except (ValueError, IndexError, OverflowError):
                return UNDEFINED
        if isinstance(obj, str) and obj.startswith("window"):
            field = js_string(name)
            if obj == "window.document" and field == "location":
                return "https://chatgpt.com/"
            if obj == "window.location" and field == "href":
                return "https://chatgpt.com/"
            return obj + "." + field
        if isinstance(obj, str) and js_string(name) == "length":
            return len(obj)
        if isinstance(obj, str) and js_string(name).isdigit():
            index = int(js_string(name))
            return obj[index] if index < len(obj) else UNDEFINED
        return UNDEFINED

    def _invoke(self, target: Any, args: list[Any]) -> Any:
        if callable(target):
            return target(*args)
        if target == "window.performance.now":
            return (self._clock() - self._t0) * 1000 + random.random() / 1000
        if target == "window.Math.random":
            return random.random()
        if target == "window.Object.create":
            return {}
        if target == "window.Object.keys":
            subject = args[0] if args else None
            if subject == "window.localStorage":
                return list(_LOCAL_STORAGE_KEYS)
            if isinstance(subject, dict):
                return list(subject.keys())
            if isinstance(subject, list):
                return [str(i) for i in range(len(subject))]
            return []
        if target == "window.Reflect.set":
            if len(args) >= 3 and isinstance(args[0], dict):
                args[0][js_string(args[1])] = args[2]
                return True
            return False
        if target == "window.JSON.stringify":
            return json.dumps(args[0] if args else None, separators=(",", ":"), ensure_ascii=False)
        if target == "window.JSON.parse":
            return json.loads(js_string(args[0])) if args else UNDEFINED
        return UNDEFINED

    # ---- 指令 ----

    def _xor(self, dst: Any, key_reg: Any) -> None:
        self._set(dst, xor_text(js_string(self._reg(dst)), js_string(self._reg(key_reg))))

    def _load(self, dst: Any, value: Any) -> None:
        self._set(dst, value)

    def _emit(self, text: Any) -> None:
        self.output = js_string(text)

    def _plus(self, dst: Any, src: Any) -> None:
        left, right = self._reg(dst), self._reg(src)
        if isinstance(left, list):
            self._set(dst, left + [right])
        elif isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool) and not isinstance(right, bool):
            self._set(dst, left + right)
        else:
            self._set(dst, js_string(left) + js_string(right))

    def _get(self, dst: Any, obj: Any, name: Any) -> None:
        self._set(dst, self._property(self._reg(obj), self._reg(name)))

    def _call_ignore(self, fn: Any, *args: Any) -> None:
        self._invoke(self._reg(fn), [self._reg(a) for a in args])

    def _copy(self, dst: Any, src: Any) -> None:
        self._set(dst, self._reg(src))

    def _clear(self, dst: Any, *_: Any) -> None:
        self._set(dst, UNDEFINED)

    def _self_ref(self, dst: Any) -> None:
        self._set(dst, self.regs)

    def _call_catch(self, dst: Any, fn: Any, *args: Any) -> None:
        try:
            self._invoke(self._reg(fn), list(args))
        except Exception as exc:
            self._set(dst, js_string(str(exc)))

    def _json_parse(self, dst: Any, src: Any) -> None:
        self._set(dst, json.loads(js_string(self._reg(src))))

    def _json_stringify(self, dst: Any, src: Any) -> None:
        self._set(dst, json.dumps(self._reg(src), separators=(",", ":"), ensure_ascii=False, default=js_string))

    def _call_store(self, dst: Any, fn: Any, *args: Any) -> None:
        self._set(dst, self._invoke(self._reg(fn), [self._reg(a) for a in args]))

    def _atob(self, dst: Any) -> None:
        self._set(dst, base64.b64decode(js_string(self._reg(dst))).decode("latin-1"))

    def _btoa(self, dst: Any) -> None:
        self._set(dst, base64.b64encode(js_string(self._reg(dst)).encode("latin-1", "replace")).decode())

    def _if_equal(self, a: Any, b: Any, fn: Any, *args: Any) -> None:
        if self._reg(a) == self._reg(b):
            self._invoke(self._reg(fn), list(args))

    def _if_far(self, a: Any, b: Any, limit: Any, fn: Any, *args: Any) -> None:
        if abs(_number(self._reg(a)) - _number(self._reg(b))) > abs(_number(self._reg(limit))):
            self._invoke(self._reg(fn), list(args))

    def _try_block(self, dst: Any, program: Any) -> None:
        try:
            self._run_nested(program)
        except Exception as exc:
            self._set(dst, js_string(str(exc)))

    def _if_defined(self, probe: Any, fn: Any, *args: Any) -> None:
        if self._reg(probe) not in (None, UNDEFINED) and callable(self._reg(fn)):
            self._reg(fn)(*args)

    def _nop(self, *_: Any) -> None:
        return None

    def _minus(self, dst: Any, src: Any) -> None:
        left, right = self._reg(dst), self._reg(src)
        if isinstance(left, list):
            if right in left:
                left.remove(right)
            return
        self._set(dst, _number(left) - _number(right))

    def _less(self, dst: Any, a: Any, b: Any) -> None:
        self._set(dst, _number(self._reg(a)) < _number(self._reg(b)))

    def _function(self, dst: Any, _name: Any, params: Any, body: Any = None) -> None:
        """定义一个函数：带参数表时 [30, dst, name, 参数寄存器列表, 函数体]，不带时 [30, dst, name, 函数体]。"""
        if body is None or not isinstance(body, list):
            params, body = [], params

        def call(*values: Any) -> None:
            for reg, value in zip(params if isinstance(params, list) else [], values):
                self._set(reg, value)
            self._run_nested(body)

        self._set(dst, call)

    def _times(self, dst: Any, a: Any, b: Any) -> None:
        self._set(dst, _number(self._reg(a)) * _number(self._reg(b)))


def solve_dx(dx: str, key: str) -> str:
    """解出 turnstile 令牌；解不出来返回空串（上游多数时候并不严格校验）。"""
    try:
        program = json.loads(xor_text(base64.b64decode(dx).decode(), key))
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(program, list):
        return ""
    try:
        return DxMachine(program, key).run()
    except RuntimeError:
        return ""
