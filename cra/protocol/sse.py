"""Server-Sent Events 解码：把上游一块块到来的文字切成完整的事件。

规则照 HTML 标准：行以 LF、CRLF 或单独的 CR 结束；空行表示一个事件结束；
`data:` 可以有多行（用换行连起来）；冒号开头的是注释；字段值前面的一个空格去掉。
"""
from __future__ import annotations

import codecs
from dataclasses import dataclass


@dataclass(frozen=True)
class SSEEvent:
    event: str
    data: str


class SSEDecoder:
    def __init__(self) -> None:
        self._text = ""
        self._event = ""
        self._data: list[str] = []
        self._bytes = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def feed_bytes(self, chunk: bytes) -> list[SSEEvent]:
        return self.feed(self._bytes.decode(chunk))

    def feed(self, chunk: str) -> list[SSEEvent]:
        self._text += chunk
        events: list[SSEEvent] = []
        while True:
            line, rest = self._split_line(self._text)
            if line is None:
                break
            self._text = rest
            event = self._take_line(line)
            if event is not None:
                events.append(event)
        return events

    def close(self) -> list[SSEEvent]:
        """流结束：没以空行收尾的最后一个事件也交出去。"""
        tail = self._bytes.decode(b"", final=True)
        events = self.feed(tail)
        if self._text:
            event = self._take_line(self._text)
            self._text = ""
            if event is not None:
                events.append(event)
        if self._data:
            events.append(self._dispatch())
        return events

    @staticmethod
    def _split_line(text: str) -> tuple[str | None, str]:
        for index, ch in enumerate(text):
            if ch == "\n":
                return text[:index], text[index + 1:]
            if ch == "\r":
                if index + 1 == len(text):
                    return None, text   # 可能是被切开的 CRLF，等下一块
                skip = 2 if text[index + 1] == "\n" else 1
                return text[:index], text[index + skip:]
        return None, text

    def _take_line(self, line: str) -> SSEEvent | None:
        if line == "":
            return self._dispatch() if self._data else self._reset()
        if line.startswith(":"):
            return None
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value
        return None

    def _dispatch(self) -> SSEEvent:
        event = SSEEvent(self._event or "message", "\n".join(self._data))
        self._event, self._data = "", []
        return event

    def _reset(self) -> None:
        self._event = ""
        return None
