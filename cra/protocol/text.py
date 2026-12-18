"""回答正文的整理。

网页版在正文里用私有区字符写标注：\\ue200 种类 \\ue202 参数 \\ue202 参数 … \\ue201。
常见的有引用来源（cite）、链接（url）、实体（entity）、图片组（image_group）。
接口调用方显示不了这些，这里换成能读的文字：链接写成 Markdown 链接，实体留下名字，其余去掉。
"""
from __future__ import annotations

import json
import re

OPEN, SEP, CLOSE = "\ue200", "\ue202", "\ue201"
_MARK = re.compile(OPEN + "([^" + OPEN + CLOSE + "]*)" + CLOSE)
_UNFINISHED = re.compile(OPEN + "[^" + CLOSE + "]*$")
_PUNCT_AFTER = set(".,;:!?)]}，。；：！？、）】」』")


def _render(body: str) -> str:
    kind, *args = body.split(SEP)
    kind = kind.strip().lower()
    args = [a.strip() for a in args]
    if kind == "url":
        label = args[0] if args else ""
        url = args[1] if len(args) > 1 else ""
        if url.startswith(("http://", "https://")):
            return "[" + (label or url) + "](" + url + ")"
        return label
    if kind == "entity" and args:
        try:
            value = json.loads(args[0])
        except ValueError:
            return args[0]
        if isinstance(value, list):
            names = [str(v) for v in value if isinstance(v, (str, int, float))]
            return names[1] if len(names) > 1 else (names[0] if names else "")
        return str(value)
    return ""


def clean_text(text: str) -> str:
    """去掉/换掉正文里的标注；写到一半的标注先藏起来。"""
    if OPEN not in text:
        return text
    pieces: list[str] = []
    pos = 0
    for match in _MARK.finditer(text):
        before = text[pos:match.start()]
        replacement = _render(match.group(1))
        nxt = text[match.end():match.end() + 1]
        if not replacement and before.endswith((" ", "\t")) and (nxt in _PUNCT_AFTER or nxt in (" ", "\t")):
            before = before.rstrip(" \t")   # “文字 [引用].” 去掉引用后不留“文字 .”
        pieces.append(before)
        pieces.append(replacement)
        pos = match.end()
    pieces.append(_UNFINISHED.sub("", text[pos:]))
    return "".join(pieces)


def common_prefix(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


class TextDiff:
    """记着已经发给调用方的文字，算出下一次要发的：在末尾追加多少，要不要先退回几个字。

    上游的文字不总是只往后长：引用标注补全后会变成别的字或被删掉，也会整条重写。
    这时只退回到两版相同的地方再发新的，不把整段重发一遍。
    """

    def __init__(self) -> None:
        self.sent = ""

    def update(self, target: str) -> tuple[int, str]:
        if target == self.sent:
            return 0, ""
        if target.startswith(self.sent):
            delta = target[len(self.sent):]
            self.sent = target
            return 0, delta
        keep = common_prefix(self.sent, target)
        back = len(self.sent) - keep
        self.sent = target
        return back, target[keep:]


def estimate_tokens(text: str) -> int:
    """粗略估计 token 数（不装分词器）：ASCII 约 4 个字符 1 个，其余 1 个字 1 个。"""
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return -(-ascii_chars // 4) + (len(text) - ascii_chars)
