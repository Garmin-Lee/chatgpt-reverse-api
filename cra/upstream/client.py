"""chatgpt.com 网页版后端的客户端。一个账号一个实例，复用同一个浏览器会话（cookie、连接、指纹）。

发一句话的流程：
  1. GET /                                    像浏览器打开首页：拿 cookie、页面脚本地址、构建号（缓存 15 分钟）
  2. POST /backend-api/sentinel/chat-requirements/prepare   交浏览器环境快照 p，拿到要做的题
  3. 按要求做工作量证明、解 turnstile
  4. POST /backend-api/sentinel/chat-requirements/finalize  换到 chat-requirements 令牌
  5. POST /backend-api/conversation           带上令牌，SSE 边答边回
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, AsyncIterator
from urllib.parse import quote, urljoin, urlparse

from curl_cffi.requests import AsyncSession, RequestsError

from ..protocol.dx import solve_dx
from ..protocol.media import image_size, sniff_mime
from ..protocol.proof import BrowserEnv, proof_token, requirements_token, timezone_info
from ..protocol.sse import SSEDecoder
from .errors import UpstreamError, from_response
from .profile import BrowserProfile

log = logging.getLogger("cra.upstream")
BASE = "https://chatgpt.com"
FALLBACK_CLIENT_VERSION = "prod-a194cd50d4416d3c0b47c740f206b12ce60f5887"
FALLBACK_BUILD_NUMBER = "6708908"
PAGE_TTL = 900
STREAM_TIMEOUT = 900
MAX_DOWNLOAD = 64 * 1024 * 1024
_SCRIPT_SRC = re.compile(r"<script[^>]*\ssrc=\"([^\"]+)\"", re.I)
_DATA_BUILD = re.compile(r"<html[^>]*\sdata-build=\"([^\"]*)\"", re.I)
_BUILD_IN_PATH = re.compile(r"c/[^/]+/_")
_BUILD_NUMBER = re.compile(r"\"buildNumber\"\s*:\s*\"?(\d+)")


@dataclass
class SentinelTokens:
    chat: str
    proof: str = ""
    turnstile: str = ""
    so: str = ""

    def headers(self) -> dict[str, str]:
        out = {"OpenAI-Sentinel-Chat-Requirements-Token": self.chat}
        if self.proof:
            out["OpenAI-Sentinel-Proof-Token"] = self.proof
        if self.turnstile:
            out["OpenAI-Sentinel-Turnstile-Token"] = self.turnstile
        if self.so:
            out["OpenAI-Sentinel-SO-Token"] = self.so
        return out


def same_origin(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return host in ("", "chatgpt.com")


class ChatGPTClient:
    def __init__(
        self,
        access_token: str,
        *,
        profile: BrowserProfile,
        device_id: str,
        proxy: str = "",
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.access_token = access_token
        self.profile = profile
        self.device_id = device_id
        self.proxy = proxy
        self.timezone_name = timezone_name
        self.page_session = str(uuid.uuid4())
        self.client_version = FALLBACK_CLIENT_VERSION
        self.build_number = FALLBACK_BUILD_NUMBER
        self.env = BrowserEnv(user_agent=profile.user_agent, timezone_name=timezone_name)
        self._page_at = 0.0
        self._page_lock = asyncio.Lock()
        self.session = AsyncSession(impersonate=profile.impersonate, proxy=proxy or None, timeout=60, verify=True)
        self.session.cookies.set("oai-did", device_id, domain=".chatgpt.com")
        self.created_at = time.monotonic()
        self.last_used = time.monotonic()

    async def close(self) -> None:
        try:
            await self.session.close()
        except Exception:
            pass

    # ---- 请求 ----

    def _headers(self, path: str, extra: dict[str, str] | None = None, *, route: str = "") -> dict[str, str]:
        headers = {
            "Accept": "*/*",
            "Accept-Language": self.profile.accept_language,
            "Authorization": "Bearer " + self.access_token,
            "Origin": BASE,
            "Referer": BASE + "/",
            "User-Agent": self.profile.user_agent,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "Priority": "u=1, i",
            "OAI-Device-Id": self.device_id,
            "OAI-Session-Id": self.page_session,
            "OAI-Language": "zh-CN",
            "OAI-Client-Version": self.client_version,
            "OAI-Client-Build-Number": self.build_number,
            "X-OpenAI-Target-Path": path.split("?")[0],
            "X-OpenAI-Target-Route": route or path.split("?")[0],
            **self.profile.client_hints(),
        }
        if extra:
            headers.update(extra)
        return headers

    async def _call(self, method: str, path: str, *, json: Any = None, data: Any = None, headers: dict[str, str] | None = None,
                    timeout: float = 60, where: str = "", route: str = "") -> Any:
        self.last_used = time.monotonic()
        url = path if path.startswith("http") else BASE + path
        try:
            resp = await self.session.request(method, url, json=json, data=data,
                                              headers=self._headers(path, headers, route=route), timeout=timeout)
        except RequestsError as exc:
            raise UpstreamError("network", (where or path) + "：连接失败（" + str(exc)[:200] + "）") from exc
        if not 200 <= resp.status_code < 300:
            raise from_response(resp.status_code, resp.text, dict(resp.headers), where or path)
        return resp

    async def _json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        resp = await self._call(method, path, **kwargs)
        try:
            data = resp.json()
        except ValueError as exc:
            raise UpstreamError("upstream", (kwargs.get("where") or path) + "：返回的不是 JSON") from exc
        return data if isinstance(data, dict) else {"data": data}

    # ---- 首页和 sentinel ----

    async def ensure_page(self) -> None:
        if time.monotonic() - self._page_at < PAGE_TTL:
            return
        async with self._page_lock:
            if time.monotonic() - self._page_at < PAGE_TTL:
                return
            headers = {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": self.profile.accept_language,
                "User-Agent": self.profile.user_agent,
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Sec-Fetch-User": "?1",
                "Upgrade-Insecure-Requests": "1",
                **self.profile.client_hints(),
            }
            try:
                resp = await self.session.get(BASE + "/", headers=headers, timeout=30)
            except RequestsError as exc:
                raise UpstreamError("network", "打开 chatgpt.com 失败（" + str(exc)[:200] + "）") from exc
            if resp.status_code >= 400:
                # 首页打不开不一定影响接口：先用默认的版本号接着走，一分钟后再试
                log.warning("打开 chatgpt.com 首页返回 HTTP %d，先用默认的页面信息", resp.status_code)
                self._page_at = time.monotonic() - PAGE_TTL + 60
                return
            self.learn_page(resp.text)
            self._page_at = time.monotonic()

    def learn_page(self, html: str) -> None:
        scripts = [urljoin(BASE + "/", src) for src in _SCRIPT_SRC.findall(html)]
        if scripts:
            self.env.scripts = scripts
        build = ""
        found = _DATA_BUILD.search(html)
        if found:
            build = found.group(1)
        if not build:
            for src in scripts:
                match = _BUILD_IN_PATH.search(src)
                if match:
                    build = match.group(0)
                    break
        self.env.build = build
        if build.startswith("prod-"):
            self.client_version = build
        number = _BUILD_NUMBER.search(html)
        if number:
            self.build_number = number.group(1)

    async def sentinel(self) -> SentinelTokens:
        await self.ensure_page()
        p = requirements_token(self.env)
        try:
            prep = await self._json("POST", "/backend-api/sentinel/chat-requirements/prepare", json={"p": p},
                                    where="sentinel prepare")
            two_step = True
        except UpstreamError as exc:
            if exc.code != "not_found":
                raise
            prep = await self._json("POST", "/backend-api/sentinel/chat-requirements", json={"p": p}, where="sentinel")
            two_step = False
        if (prep.get("arkose") or {}).get("required"):
            raise UpstreamError("challenge", "上游要求 Arkose 验证，暂不支持（换个出口或账号试试）")
        proof = ""
        pow_info = prep.get("proofofwork") or {}
        if pow_info.get("required"):
            try:
                proof = await asyncio.to_thread(proof_token, str(pow_info.get("seed") or ""),
                                                str(pow_info.get("difficulty") or ""), self.env)
            except ValueError as exc:
                raise UpstreamError("upstream", str(exc)) from exc
        turnstile = ""
        ts_info = prep.get("turnstile") or {}
        if ts_info.get("required") and ts_info.get("dx"):
            turnstile = await asyncio.to_thread(solve_dx, str(ts_info["dx"]), p)
        if not two_step:
            token = str(prep.get("token") or "")
            if not token:
                raise UpstreamError("upstream", "sentinel 没有给令牌")
            return SentinelTokens(chat=token, proof=proof, turnstile=turnstile, so=str(prep.get("so_token") or ""))
        fin = await self._json("POST", "/backend-api/sentinel/chat-requirements/finalize", where="sentinel finalize", json={
            "prepare_token": prep.get("prepare_token", ""),
            "proof_token": proof,
            "turnstile_token": turnstile,
        })
        token = str(fin.get("token") or "")
        if not token:
            raise UpstreamError("upstream", "sentinel 没有给令牌")
        return SentinelTokens(chat=token, proof=proof, turnstile=turnstile, so=str(fin.get("so_token") or ""))

    # ---- 对话 ----

    async def stream_conversation(self, payload: dict[str, Any]) -> AsyncIterator[str]:
        """发一轮对话，逐个交出 SSE 的 data。调用方提前停下（比如已经答完）时连接随之关闭。"""
        tokens = await self.sentinel()
        path = "/backend-api/conversation"
        headers = self._headers(path, {"Accept": "text/event-stream", "Content-Type": "application/json", **tokens.headers()})
        self.last_used = time.monotonic()
        try:
            async with self.session.stream("POST", BASE + path, json=payload, headers=headers, timeout=STREAM_TIMEOUT) as resp:
                if resp.status_code != 200:
                    body = await resp.atext()
                    raise from_response(resp.status_code, body, dict(resp.headers), "发送消息")
                decoder = SSEDecoder()
                async for chunk in resp.aiter_content():
                    for event in decoder.feed_bytes(chunk):
                        yield event.data
                for event in decoder.close():
                    yield event.data
        except RequestsError as exc:
            raise UpstreamError("network", "对话流中断（" + str(exc)[:200] + "）") from exc

    async def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        try:
            return await self._json("GET", "/backend-api/conversation/" + conversation_id,
                                    headers={"Accept": "application/json"}, where="读取会话",
                                    route="/backend-api/conversation/{conversation_id}")
        except UpstreamError as exc:
            if exc.code == "not_found":
                raise UpstreamError("gone", "ChatGPT 上找不到这个会话了", status=404) from exc
            raise

    async def hide_conversation(self, conversation_id: str) -> None:
        """和网页上删除会话一样：设成不可见。"""
        try:
            await self._call("PATCH", "/backend-api/conversation/" + conversation_id, json={"is_visible": False},
                             headers={"Content-Type": "application/json", "Referer": BASE + "/c/" + conversation_id},
                             where="删除会话", route="/backend-api/conversation/{conversation_id}")
        except UpstreamError as exc:
            if exc.code == "not_found":
                raise UpstreamError("gone", "ChatGPT 上找不到这个会话了", status=404) from exc
            raise

    # ---- 文件 ----

    async def upload(self, data: bytes, name: str, mime: str = "") -> dict[str, Any]:
        mime = mime or sniff_mime(data)
        width, height = image_size(data) if mime.startswith("image/") else (0, 0)
        is_image = width > 0 and height > 0
        body: dict[str, Any] = {"file_name": name, "file_size": len(data), "use_case": "multimodal" if is_image else "my_files"}
        if is_image:
            body.update({"width": width, "height": height})
        meta = await self._json("POST", "/backend-api/files", json=body, where="申请上传",
                                headers={"Content-Type": "application/json", "Accept": "application/json"})
        upload_url, file_id = str(meta.get("upload_url") or ""), str(meta.get("file_id") or "")
        if not upload_url or not file_id:
            raise UpstreamError("upstream", "上传没有拿到地址")
        try:
            resp = await self.session.put(upload_url, data=data, timeout=180, headers={
                "Content-Type": mime,
                "x-ms-blob-type": "BlockBlob",
                "x-ms-version": "2020-04-08",
                "Origin": BASE,
                "Referer": BASE + "/",
                "User-Agent": self.profile.user_agent,
                "Accept": "application/json, text/plain, */*",
            })
        except RequestsError as exc:
            raise UpstreamError("network", "上传文件失败（" + str(exc)[:200] + "）") from exc
        if not 200 <= resp.status_code < 300:
            raise from_response(resp.status_code, resp.text, dict(resp.headers), "上传文件")
        await self._call("POST", "/backend-api/files/" + file_id + "/uploaded", data="{}", where="确认上传",
                         headers={"Content-Type": "application/json", "Accept": "application/json"},
                         route="/backend-api/files/{file_id}/uploaded")
        return {"file_id": file_id, "name": name, "mime": mime, "size": len(data), "width": width, "height": height}

    async def download(self, file_id: str, conversation_id: str = "") -> tuple[bytes, str]:
        url = ""
        routes = ["/backend-api/files/download/" + file_id, "/backend-api/files/" + file_id + "/download"]
        if conversation_id:
            routes.append("/backend-api/conversation/%s/attachment/%s/download" % (conversation_id, file_id))
        for path in routes:
            try:
                info = await self._json("GET", path, headers={"Accept": "application/json"}, where="取下载地址")
            except UpstreamError as exc:
                if exc.code in ("not_found", "forbidden", "gone", "bad_request"):
                    continue
                raise
            url = str(info.get("download_url") or info.get("url") or "")
            if url:
                break
        if not url:
            raise UpstreamError("gone", "ChatGPT 上找不到这个文件了")
        return await self._fetch_file(url)

    async def download_sandbox(self, conversation_id: str, message_id: str, path: str) -> tuple[bytes, str, str]:
        """代码解释器生成的文件（回答正文里的 sandbox:/mnt/data/… 链接）。message_id 是写着这个链接的那条回答。"""
        api = "/backend-api/conversation/%s/interpreter/download?message_id=%s&sandbox_path=%s" % (
            conversation_id, quote(message_id, safe=""), quote(path, safe="/"))
        try:
            info = await self._json("GET", api, headers={"Accept": "application/json"}, where="取文件的下载地址",
                                    route="/backend-api/conversation/{conversation_id}/interpreter/download")
        except UpstreamError as exc:
            if exc.code in ("not_found", "forbidden", "gone", "bad_request"):
                raise UpstreamError("gone", "ChatGPT 上找不到这个文件了", status=404) from exc
            raise
        url = str(info.get("download_url") or "")
        if not url:
            raise UpstreamError("gone", "文件已经不在了（代码解释器的文件过一段时间会清掉）", status=404)
        data, mime = await self._fetch_file(url)
        return data, mime, str(info.get("file_name") or "")[:200]

    async def _fetch_file(self, url: str) -> tuple[bytes, str]:
        if same_origin(url):
            resp = await self._call("GET", urljoin(BASE + "/", url), timeout=120, where="下载文件")
        else:
            try:
                resp = await self.session.get(url, timeout=120, headers={"User-Agent": self.profile.user_agent, "Accept": "*/*"})
            except RequestsError as exc:
                raise UpstreamError("network", "下载文件失败（" + str(exc)[:200] + "）") from exc
            if resp.status_code in (403, 404, 410):
                raise UpstreamError("gone", "文件已经不在了", status=resp.status_code)
            if resp.status_code != 200:
                raise from_response(resp.status_code, resp.text, dict(resp.headers), "下载文件")
        data = bytes(resp.content or b"")
        if not data:
            raise UpstreamError("upstream", "下载到的文件是空的")
        if len(data) > MAX_DOWNLOAD:
            raise UpstreamError("upstream", "文件太大")
        mime = str(resp.headers.get("content-type") or "").split(";")[0].strip()
        if not mime or mime in ("application/octet-stream", "binary/octet-stream"):
            mime = sniff_mime(data)
        return data, mime

    async def fetch_public(self, url: str, *, accept: str = "image/*", limit: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
        """取公开资源（配图、网站图标），走这个账号的出口。"""
        try:
            resp = await self.session.get(url, timeout=40, headers={
                "User-Agent": self.profile.user_agent,
                "Accept": accept,
                "Referer": BASE + "/",
            })
        except RequestsError as exc:
            raise UpstreamError("network", "取图片失败（" + str(exc)[:200] + "）") from exc
        if resp.status_code in (403, 404, 410):
            raise UpstreamError("gone", "图片已经不在了", status=resp.status_code)
        if resp.status_code != 200:
            raise from_response(resp.status_code, resp.text[:500], dict(resp.headers), "取图片")
        data = bytes(resp.content or b"")
        mime = str(resp.headers.get("content-type") or "").split(";")[0].strip() or sniff_mime(data)
        if not data or len(data) > limit:
            raise UpstreamError("upstream", "图片是空的或太大")
        return data, mime

    # ---- 账号信息 ----

    async def account_info(self) -> dict[str, Any]:
        """邮箱、套餐、默认模型、额度。/me 失败直接抛（多半是令牌失效），另两个失败就少几项。"""
        me_task = self._json("GET", "/backend-api/me", where="账号信息")
        check_task = self._json("GET", "/backend-api/accounts/check/v4-2023-04-27", where="套餐信息",
                                route="/backend-api/accounts/check/{version}")
        init_task = self._json("POST", "/backend-api/conversation/init", where="会话初始化",
                               headers={"Content-Type": "application/json"},
                               json={"gizmo_id": None, "requested_default_model": None, "conversation_id": None,
                                     "timezone_offset_min": -timezone_info(self.timezone_name)[0]})
        me, check, init = await asyncio.gather(me_task, check_task, init_task, return_exceptions=True)
        if isinstance(me, BaseException):
            raise me
        info: dict[str, Any] = {"email": me.get("email") or "", "user_id": me.get("id") or ""}
        if isinstance(check, dict):
            default = ((check.get("accounts") or {}).get("default") or {})
            account = default.get("account") or {}
            if account.get("plan_type"):
                info["plan"] = str(account["plan_type"])
        if isinstance(init, dict):
            if init.get("default_model_slug"):
                info["default_model"] = str(init["default_model_slug"])
            limits = init.get("limits_progress")
            if isinstance(limits, list):
                info["limits"] = [
                    {"feature": str(x.get("feature_name") or ""), "remaining": x.get("remaining"), "reset_after": x.get("reset_after")}
                    for x in limits if isinstance(x, dict)
                ]
        return info

    async def quota(self) -> dict[str, Any]:
        path = "/backend-api/wham/usage"
        data = await self._json("GET", path, where="usage", route=path)
        limits = data.get("rate_limit") or {}
        windows = []
        for key in ("primary_window", "secondary_window"):
            w = limits.get(key) or {}
            if isinstance(w.get("used_percent"), (int, float)) and w.get("limit_window_seconds"):
                windows.append({"seconds": int(w["limit_window_seconds"]),
                                "remaining": max(0, min(100, 100 - w["used_percent"])),
                                "reset": int(w.get("reset_at") or 0)})
        credits = data.get("credits") or {}
        astra = (data.get("model_usage") or {}).get("gpt-6-astra") or {}
        return {"windows": windows, "balance": credits.get("balance"),
                "unlimited": bool(credits.get("unlimited")), "astra": astra.get("available"),
                "checked": int(time.time())}

    async def models(self) -> list[dict[str, Any]]:
        data = await self._json("GET", "/backend-api/models?history_and_training_disabled=false", where="模型列表",
                                route="/backend-api/models")
        out = []
        presets = {}
        for version in data.get("versions") or []:
            if not version.get("enabled"):
                continue
            for entry in version.get("intelligence_presets") or []:
                if entry.get("preset_type") == "available" and entry.get("title"):
                    presets.setdefault(entry.get("model_slug"), []).append({
                        "label": entry["title"], "effort": entry.get("thinking_effort") or "",
                        "version": version.get("id"), "order": entry.get("id", 0)})
        for item in data.get("models") or []:
            if isinstance(item, dict) and item.get("slug"):
                efforts = [e["thinking_effort"] for e in item.get("thinking_efforts") or []
                           if isinstance(e, dict) and e.get("thinking_effort")]
                slug = item["slug"]
                labels = {e["thinking_effort"]: e.get("short_label") for e in item.get("thinking_efforts") or []
                          if isinstance(e, dict) and e.get("thinking_effort")}
                for preset in presets.get(slug, []):
                    value = preset["effort"]
                    if value and value not in efforts:
                        efforts.append(value)
                    labels[value] = preset["label"]
                if slug == "gpt-6.3-astra-wm":
                    # 工作模式的目录未列这两档，均用实际消息元数据核实过。
                    efforts = list(dict.fromkeys(["min", *efforts, "max"]))
                    labels.setdefault("min", "轻度")
                    labels.setdefault("max", "最高")
                out.append({"slug": str(slug), "title": str(item.get("title") or slug),
                            "efforts": efforts, "labels": labels, "presets": presets.get(slug, [])})
        return out
