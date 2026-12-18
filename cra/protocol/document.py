"""读整段会话（GET /backend-api/conversation/<id> 返回的文档）。

文档是一棵树：mapping 里每个节点有 message、parent、children，current_node 是现在显示的那一支的末端。
这里提供：
  - turn_after：找到某一轮提问后面的回答，判断答完没有（用来接回被打断的回答）
  - steps：一轮里的思考和工具步骤（思考了几秒、思考摘要、开场白、联网搜索、Python）
  - extras：当前这一支上每条回答的配图（AsyncImage）、引用来源（Cite）
  - sandbox_message：正文里写着 sandbox:/mnt/data/… 链接的那条回答（下载代码解释器生成的文件要用它的编号）
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .messages import (
    Kind,
    author_name,
    content_type_of,
    ends_turn,
    is_hidden,
    is_image_gen,
    kind_of,
    metadata_of,
    recipient_of,
    role_of,
    text_of,
    thoughts_of,
)
from .text import clean_text

MAX_STEPS = 40
MAX_STEP_IMAGES = 8
CODE_TOOLS = ("python", "container.exec")   # 代码解释器：旧的叫 python，新的叫 container.exec
IMAGE_HOST = "https://images.openai.com/"
_FILE_REF = re.compile(r"^file[-_][A-Za-z0-9]{8,64}$")
_DIGITS = re.compile(r"(\d+)")
_SEARCHED = re.compile(r"^(已搜索|searched)\s*\d+\s*(个网站|sites?)$", re.I)
_CITE_TAG = re.compile(r"<Cite\b[^>]*?refs=\{\[([^\]]*)\]\}", re.S)
_CITE_REF = re.compile(r"[\"'](turn\d+[a-z_]+\d+)[\"']")
_REF_PARTS = re.compile(r"^turn(\d+)([a-z_]+?)(\d+)$")
_ASYNC_IMAGE = re.compile(r"AsyncImage\s*,\s*\{")
_RESOLUTION = re.compile(r'"__resolutionId"\s*:\s*(?:__dilConstants\[\s*"(\d+)"\s*\]|"([^"]{1,80})")')


@dataclass
class TurnResult:
    state: str              # done | pending | none
    text: str = ""
    tool_calls: int = 0
    message_id: str = ""
    title: str = ""
    steps: dict[str, Any] | None = None
    messages: list[dict[str, Any]] | None = None   # 这一轮回答的消息（按先后，不含提问）
    question: str = ""

    def as_dict(self) -> dict[str, Any]:
        if self.state == "none":
            return {"state": "none", "title": self.title}
        return {
            "state": self.state,
            "text": self.text,
            "tool_calls": self.tool_calls,
            "message_id": self.message_id,
            "title": self.title,
            "steps": self.steps or empty_steps(),
        }


def empty_steps() -> dict[str, Any]:
    return {"seconds": 0, "reasoning": [], "visible": []}


class ConversationDocument:
    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw if isinstance(raw, dict) else {}
        mapping = self.raw.get("mapping")
        self.mapping: dict[str, Any] = mapping if isinstance(mapping, dict) else {}
        self.current = str(self.raw.get("current_node") or "")
        self.title = str(self.raw.get("title") or "")

    # ---- 树 ----

    def message(self, node: str) -> dict[str, Any]:
        msg = (self.mapping.get(node) or {}).get("message")
        return msg if isinstance(msg, dict) else {}

    def parent(self, node: str) -> str:
        return str((self.mapping.get(node) or {}).get("parent") or "")

    def children(self, node: str) -> list[str]:
        kids = (self.mapping.get(node) or {}).get("children") or []
        return [str(k) for k in kids if str(k) in self.mapping]

    def created(self, node: str) -> float:
        try:
            return float(self.message(node).get("create_time") or 0)
        except (TypeError, ValueError):
            return 0.0

    def branch(self) -> list[str]:
        """从根到 current_node 的这一支（按先后）。"""
        chain: list[str] = []
        seen: set[str] = set()
        node = self.current
        while node and node in self.mapping and node not in seen:
            seen.add(node)
            chain.append(node)
            node = self.parent(node)
        chain.reverse()
        return chain

    def _latest(self, nodes: list[str]) -> str:
        return max(nodes, key=lambda n: (self.created(n), nodes.index(n)))

    def _is_user(self, node: str) -> bool:
        return kind_of(self.message(node)) == Kind.USER

    def question_parent(self, node: str) -> str:
        """重新回答用：从一条回答往上找到它回答的那句提问，返回提问前面的那条消息（找不到给空）。"""
        seen: set[str] = set()
        while node and node in self.mapping and node not in seen:
            seen.add(node)
            if self._is_user(node):
                return self.parent(node)
            node = self.parent(node)
        return ""

    # ---- 接回回答 ----

    def turn_after(self, after: str = "", since: float = 0.0) -> TurnResult:
        """after：提问之前会话停在的那条消息（新会话传空）。
        after 在会话里找不到时（比如记错了），退而求其次：当前这一支上最后一句 since 之后的提问。"""
        question = self._find_question(after, since)
        return self.turn_for_question(question)

    def turn_for_question(self, question: str) -> TurnResult:
        if question not in self.mapping or not self._is_user(question):
            return TurnResult("none", title=self.title)
        nodes = self._walk_answer(question)
        text_parts: list[str] = []
        tool_calls = 0
        last_assistant: dict[str, Any] = {}
        for node in nodes:
            msg = self.message(node)
            kind = kind_of(msg)
            if kind == Kind.HIDDEN:
                continue
            if role_of(msg) == "assistant":
                last_assistant = msg
            if kind == Kind.TOOL_CALL:
                tool_calls += 1
            elif kind == Kind.REPLY:
                piece = clean_text(text_of(msg)).strip("\n")
                if piece.strip():
                    text_parts.append(piece.rstrip())
        done = bool(last_assistant) and kind_of(last_assistant) == Kind.REPLY and ends_turn(last_assistant)
        return TurnResult(
            state="done" if done else "pending",
            text="\n\n".join(text_parts),
            tool_calls=tool_calls,
            message_id=nodes[-1] if nodes else question,
            title=self.title,
            steps=steps_of([self.message(n) for n in nodes]),
            messages=[self.message(n) for n in nodes],
            question=question,
        )

    def _find_question(self, after: str, since: float) -> str:
        if after and after in self.mapping:
            users = [c for c in self.children(after) if self._is_user(c)]
            return self._latest(users) if users else ""
        if after:
            for node in reversed(self.branch()):
                if self._is_user(node) and self.created(node) >= since:
                    return node
            return ""
        users = [n for n in self.mapping if self._is_user(n)]
        return min(users, key=self.created) if users else ""

    def _walk_answer(self, question: str) -> list[str]:
        """从提问往下走（每次走最新的那个孩子），走到下一句提问为止。"""
        nodes: list[str] = []
        node, seen = question, {question}
        while True:
            kids = [k for k in self.children(node) if k not in seen]
            if not kids:
                break
            nxt = self._latest(kids)
            if self._is_user(nxt):
                break
            nodes.append(nxt)
            seen.add(nxt)
            node = nxt
        return nodes

    def turns(self) -> list[tuple[str, list[str]]]:
        """当前这一支按轮分开：[(提问, [回答里的消息…])]，第一句提问之前的（系统消息）不算。"""
        out: list[tuple[str, list[str]]] = []
        for node in self.branch():
            if self._is_user(node):
                out.append((node, []))
            elif out:
                out[-1][1].append(node)
        return out

    # ---- 代码解释器生成的文件 ----

    def sandbox_message(self, path: str) -> str:
        """正文里有 sandbox:<path> 的回答（有几条取最新的）。"""
        needle = "sandbox:" + path
        found = [n for n in self.mapping if role_of(self.message(n)) == "assistant" and needle in text_of(self.message(n))]
        return self._latest(found) if found else ""

    # ---- 配图、引用、步骤 ----

    def extras(self, with_steps: bool = False) -> list[dict[str, Any]]:
        chain = self.branch()
        turn_steps = self._steps_by_first_reply(chain) if with_steps else {}
        out: list[dict[str, Any]] = []
        for node in chain:
            msg = self.message(node)
            if role_of(msg) != "assistant":
                continue
            text = text_of(msg)
            images = async_images(msg)
            citations = citations_of(msg, text) if "<Cite" in text else {}
            steps = turn_steps.get(node)
            if not images and not citations and steps is None:
                continue
            entry: dict[str, Any] = {
                "message_id": node,
                "head": re.sub(r"\s+", "", text)[:60],
                "images": images,
                "citations": citations,
            }
            if steps is not None:
                entry["steps"] = steps
            out.append(entry)
        return out

    def _steps_by_first_reply(self, chain: list[str]) -> dict[str, dict[str, Any]]:
        """每一轮第一条有字的回答 → 这一轮的步骤。"""
        result: dict[str, dict[str, Any]] = {}
        bucket: list[dict[str, Any]] = []
        first = ""
        for node in chain + [""]:
            msg = self.message(node) if node else {}
            if not node or role_of(msg) == "user":
                if first:
                    result[first] = steps_of(bucket)
                bucket, first = [], ""
                continue
            bucket.append(msg)
            if not first and kind_of(msg) == Kind.REPLY and text_of(msg).strip():
                first = node
        return result


def steps_of(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """一轮里的思考和工具步骤。思考过程中做的放 reasoning，思考完以后看得见的（ChatGPT 上的“已分析”）放 visible。

    每一步：
      {"type": "preamble", "text"}                                  思考前的开场白
      {"type": "thought", "title", "text"}                          思考摘要
      {"type": "search", "count", "sources": [{"url","title","site"}]}  联网搜索
      {"type": "python", "code", "output", "images": [{"file_id","width","height"}], "failed"}
      {"type": "image_gen", "title", "images": [{"file_id","width","height"}]}   生成的图片（一直放在看得见的那一组）
    """
    seconds = 0
    reasoning: list[dict[str, Any]] = []
    visible: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    open_code: dict[str, Any] | None = None

    def push(target: list[dict[str, Any]], step: dict[str, Any]) -> dict[str, Any]:
        if len(target) < MAX_STEPS:
            target.append(step)
        return step

    for msg in messages:
        if not msg or is_hidden(msg):
            continue
        meta = metadata_of(msg)
        role, ctype = role_of(msg), content_type_of(msg)
        target = reasoning if meta.get("reasoning_status") == "is_reasoning" else visible
        if role == "assistant" and ctype == "reasoning_recap":
            try:
                seconds = max(seconds, int(meta.get("finished_duration_sec") or 0))
            except (TypeError, ValueError):
                pass
        elif role == "assistant" and ctype == "thoughts":
            for item in thoughts_of(msg):
                if item["title"] or item["text"]:
                    push(reasoning, {"type": "thought", "title": item["title"][:120], "text": item["text"][:2000]})
        elif role == "assistant" and meta.get("is_thinking_preamble_message"):
            text = clean_text(text_of(msg)).strip()
            if text:
                push(reasoning, {"type": "preamble", "text": text[:1000]})
        elif role == "tool" and ctype == "multimodal_text" and is_image_gen(msg):
            images = _asset_images(msg)
            if images:
                push(visible, {"type": "image_gen", "title": str(meta.get("image_gen_title") or "")[:120], "images": images})
        elif role == "assistant" and ctype == "code" and recipient_of(msg) in CODE_TOOLS:
            code = str((msg.get("content") or {}).get("text") or "")
            open_code = push(target, {"type": "python", "code": code[:8000], "output": "", "images": [], "failed": False})
        elif role == "tool" and ctype == "execution_output":
            step = open_code or push(target, {"type": "python", "code": "", "output": "", "images": [], "failed": False})
            _fill_python(step, msg)
            open_code = None
        elif role == "tool" and author_name(msg) == "web.run":
            sources = _sources(meta, seen_urls)
            match = _DIGITS.search(str(meta.get("reasoning_title") or ""))
            push(target, {"type": "search", "count": int(match.group(1)) if match else len(sources), "sources": sources[:12]})
    if any(s["type"] == "search" for s in reasoning):
        # 只有一句“已搜索 n 个网站”的思考摘要和搜索那一步重复了
        reasoning = [s for s in reasoning if not (s["type"] == "thought" and not s["text"] and _SEARCHED.match(s["title"]))]
    return {"seconds": seconds, "reasoning": reasoning, "visible": visible}


def _asset_images(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """消息里的图片指针（sediment://file_… / file-service://file-…）。"""
    out: list[dict[str, Any]] = []
    for part in (msg.get("content") or {}).get("parts") or []:
        if not isinstance(part, dict) or part.get("content_type") != "image_asset_pointer" or len(out) >= MAX_STEP_IMAGES:
            continue
        ref = str(part.get("asset_pointer") or "").split("://")[-1]
        if _FILE_REF.match(ref):
            out.append({"file_id": ref, "width": _int(part.get("width")), "height": _int(part.get("height"))})
    return out


def _fill_python(step: dict[str, Any], msg: dict[str, Any]) -> None:
    result = metadata_of(msg).get("aggregate_result") or {}
    if not isinstance(result, dict):
        result = {}
    if not step["code"]:
        step["code"] = str(result.get("code") or "")[:8000]
    outputs = [x for x in result.get("messages") or [] if isinstance(x, dict)]
    if outputs:
        text = "".join(str(x.get("text") or "") for x in outputs if x.get("message_type") == "stream")
    else:
        text = str((msg.get("content") or {}).get("text") or "").replace("<<ImageDisplayed>>", "")
    step["output"] = text.strip("\n")[:4000]
    for item in outputs:
        if item.get("message_type") != "image" or len(step["images"]) >= MAX_STEP_IMAGES:
            continue
        ref = str(item.get("image_url") or "").split("://")[-1]
        if _FILE_REF.match(ref):
            step["images"].append({"file_id": ref, "width": _int(item.get("width")), "height": _int(item.get("height"))})
    status = result.get("status")
    if status and status != "success":
        step["failed"] = True


def _sources(meta: dict[str, Any], seen: set[str]) -> list[dict[str, str]]:
    expandable = meta.get("inline_cot_expandable_content") or {}
    groups = (expandable.get("search_result_groups") if isinstance(expandable, dict) else None) or meta.get("search_result_groups") or []
    out: list[dict[str, str]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        for entry in group.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "")
            if not _good_url(url) or url in seen:
                continue
            seen.add(url)
            out.append({
                "url": url,
                "title": str(entry.get("title") or "")[:200],
                "site": str(entry.get("attribution") or group.get("domain") or "")[:100],
            })
    return out


def citations_of(msg: dict[str, Any], text: str) -> dict[str, Any]:
    """正文里 <Cite refs={["turn3search0", …]}/> 用到的来源：编号 → {url, title, site[, date]}（date 是发布时间，秒）。

    正文里 turn 后面的数字现在是这一轮的编号（如 turn386948search1），来源列表里记的却是 turn_index 0、1……（2026-12-13 发现的）：
    先按原样对，对不上的，把正文里出现的轮次编号按大小排好、和来源里的 turn_index 按大小一一对应；来源里只有一轮时全都对到它。
    """
    wanted: list[str] = []
    for tag in _CITE_TAG.finditer(text):
        for key in _CITE_REF.findall(tag.group(1)):
            if key not in wanted:
                wanted.append(key)
    found: dict[str, Any] = {}
    if not wanted:
        return found
    entries: dict[tuple[int, str, int], tuple[dict[str, Any], dict[str, Any]]] = {}
    for group in metadata_of(msg).get("search_result_groups") or []:
        if not isinstance(group, dict):
            continue
        for entry in group.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("ref_id") or {}
            if not isinstance(ref, dict):
                continue
            try:
                key = (int(ref.get("turn_index")), str(ref.get("ref_type") or ""), int(ref.get("ref_index")))
            except (TypeError, ValueError):
                continue
            entries.setdefault(key, (entry, group))
    if not entries:
        return found
    turns = sorted({k[0] for k in entries})
    parsed = {}
    for key in wanted:
        m = _REF_PARTS.match(key)
        if m:
            parsed[key] = (int(m.group(1)), m.group(2), int(m.group(3)))
    unknown = sorted({p[0] for p in parsed.values() if p[0] not in turns})
    free = [t for t in turns if t not in {p[0] for p in parsed.values()}]
    if len(turns) == 1:
        remap = {t: turns[0] for t in unknown}
    elif len(unknown) == len(free):
        remap = dict(zip(unknown, free))
    else:
        remap = {}
    for key, (turn, kind, index) in parsed.items():
        hit = entries.get((turn, kind, index)) or entries.get((remap.get(turn, -1), kind, index))
        if not hit:
            continue
        entry, group = hit
        url = str(entry.get("url") or "")
        if not _good_url(url):
            continue
        item: dict[str, Any] = {
            "url": url,
            "title": str(entry.get("title") or "")[:200],
            "site": str(entry.get("attribution") or group.get("domain") or "")[:100],
        }
        date = entry.get("pub_date")
        if isinstance(date, (int, float)) and 0 < date < 1e11:
            item["date"] = int(date)
        found[key] = item
    return found


def async_images(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """回答里每个 <AsyncImage/> 配的图，按出现的顺序。

    图片不在正文里：metadata.model_dil_v2.code 是编译后的组件代码，每个 AsyncImage 带一个 __resolutionId
    （可能直接写，也可能写成 __dilConstants["n"]，到 constants 里查），
    结果在 metadata.model_dil_v2.appData.opGenui.componentResults[id]，回答写完以后才从 pending 变成 resolved。
    """
    dil = metadata_of(msg).get("model_dil_v2")
    if not isinstance(dil, dict):
        return []
    code = str(dil.get("code") or "")
    if "AsyncImage" not in code:
        return []
    constants = dil.get("constants") if isinstance(dil.get("constants"), dict) else {}
    app = dil.get("appData") if isinstance(dil.get("appData"), dict) else {}
    genui = app.get("opGenui") if isinstance(app.get("opGenui"), dict) else {}
    results = genui.get("componentResults") if isinstance(genui.get("componentResults"), dict) else {}
    starts = [m.end() for m in _ASYNC_IMAGE.finditer(code)]
    out: list[dict[str, Any]] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(code)
        found = _RESOLUTION.search(code, start, end)
        rid = ""
        if found:
            rid = str(constants.get(found.group(1)) or "") if found.group(1) else found.group(2)
        result = results.get(rid) if rid else None
        result = result if isinstance(result, dict) else {}
        state = result.get("state") if isinstance(result.get("state"), dict) else {}
        items = [x for x in (_image_item(i) for i in (state.get("images") or [])[:4] if isinstance(i, dict)) if x]
        status = str(result.get("status") or ("none" if not rid else "pending"))
        out.append({"status": status, "items": items})
    return out


def _image_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    thumb, full = str(raw.get("thumbnail_url") or ""), str(raw.get("content_url") or "")
    if not thumb.startswith(IMAGE_HOST):
        thumb = full
    if not full.startswith(IMAGE_HOST):
        full = thumb
    if not thumb.startswith(IMAGE_HOST):
        return None
    size = raw.get("content_size") or raw.get("thumbnail_size") or {}
    size = size if isinstance(size, dict) else {}
    return {
        "thumb": thumb,
        "full": full,
        "width": _int(size.get("width")),
        "height": _int(size.get("height")),
        "title": str(raw.get("title") or "")[:200],
        "page": str(raw.get("url") or "")[:500],
    }


def _good_url(url: str) -> bool:
    return url.startswith(("http://", "https://")) and len(url) <= 1000


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
