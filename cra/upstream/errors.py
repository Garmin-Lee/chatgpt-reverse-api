"""上游出错时统一抛 UpstreamError，code 决定怎么处理（换账号、刷新令牌、直接报给调用方）。"""
from __future__ import annotations

import json
from typing import Any

# code → 给调用方的 HTTP 状态
STATUS = {
    "unauthorized": 401,       # 账号令牌失效（刷新后还不行）
    "forbidden": 403,
    "challenge": 403,          # 被 Cloudflare 拦了（多半是出口 IP 或指纹的问题）
    "not_found": 404,
    "gone": 410,               # 会话、文件已经不在了
    "rate_limited": 429,
    "model_quota": 429,
    "bad_request": 400,
    "file_not_found": 400,     # 发消息时带的文件不在这个账号上
    "no_account": 503,
    "account_unavailable": 409,
    "upstream": 502,
    "network": 502,
    "timeout": 504,
    "content_blocked": 451,
}


class UpstreamError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 0, retry_after: int | None = None, detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.upstream_status = status
        self.retry_after = retry_after
        self.detail = detail

    @property
    def http_status(self) -> int:
        return STATUS.get(self.code, 502)

    @property
    def switchable(self) -> bool:
        """换一个账号可能就好了。"""
        return self.code in ("unauthorized", "rate_limited", "challenge", "forbidden")

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.retry_after:
            out["retry_after"] = self.retry_after
        return out


def _detail_text(body: Any) -> str:
    if isinstance(body, dict):
        detail = body.get("detail", body.get("error", body.get("message", "")))
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("code") or json.dumps(detail, ensure_ascii=False))[:300]
        return str(detail)[:300]
    return str(body)[:300]


def from_response(status: int, text: str, headers: dict[str, str] | None = None, where: str = "") -> UpstreamError:
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    body: Any = text
    try:
        body = json.loads(text)
    except (ValueError, TypeError):
        pass
    detail = _detail_text(body)
    lowered = (text or "")[:3000].lower()
    retry_after = None
    raw_retry = headers.get("retry-after", "")
    if raw_retry.isdigit():
        retry_after = int(raw_retry)
    if isinstance(body, dict) and isinstance(body.get("detail"), dict):
        clears = body["detail"].get("clears_in")
        if isinstance(clears, (int, float)) and clears > 0:
            retry_after = int(clears)
    prefix = (where + "：") if where else ""
    if status == 401:
        return UpstreamError("unauthorized", prefix + "账号令牌无效或已过期", status=status, detail=detail)
    if status == 403 and ("just a moment" in lowered or "cf-chl" in lowered or "challenge-platform" in lowered or "cf_chl" in lowered):
        return UpstreamError("challenge", prefix + "被 Cloudflare 拦截（检查出口代理）", status=status)
    if status == 403 and ("token" in lowered and ("expired" in lowered or "invalid" in lowered)):
        return UpstreamError("unauthorized", prefix + "账号令牌无效或已过期", status=status, detail=detail)
    if status == 403:
        return UpstreamError("forbidden", prefix + "被拒绝：" + detail, status=status, detail=detail)
    if status == 404:
        return UpstreamError("not_found", prefix + "找不到：" + detail, status=status, detail=detail)
    if status in (410,):
        return UpstreamError("gone", prefix + "已经不在了", status=status)
    code = ""
    if isinstance(body, dict) and isinstance(body.get("detail"), dict):
        code = str(body["detail"].get("code") or "")
    if isinstance(body, dict):
        inner = body.get("error") or body
        if isinstance(inner, dict):
            code = code or str(inner.get("code") or "")
    if code in MODEL_CAP_CODES:
        return UpstreamError("model_quota", prefix + detail, status=status, retry_after=retry_after)
    if status == 429 or code.endswith("cap_exceeded") or "rate_limit" in code:
        return UpstreamError("rate_limited", prefix + "额度用完或请求太频繁：" + detail, status=status, retry_after=retry_after, detail=detail)
    if 400 <= status < 500:
        return UpstreamError("bad_request", prefix + "请求不被接受（HTTP %d）：%s" % (status, detail), status=status, detail=detail)
    return UpstreamError("upstream", prefix + "上游出错（HTTP %d）：%s" % (status, detail), status=status, detail=detail)


MODEL_CAP_CODES = {"model_cap_exceeded", "model_quota_exceeded", "model_usage_limit_exceeded"}
