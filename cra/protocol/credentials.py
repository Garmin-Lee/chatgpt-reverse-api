"""账号凭证的解析：access token（JWT）、网页版的 session JSON、Codex 的 auth.json。

只做解析，不联网。解析结果是一个 dict，交给账号池去存。
"""
from __future__ import annotations

import base64
import json
from typing import Any

PLATFORM_CLIENT_ID = "app_2SKx67EdpoN0G6j64rFvigXD"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_PROFILE_CLAIM = "https://api.openai.com/profile"
_AUTH_CLAIM = "https://api.openai.com/auth"


class CredentialError(ValueError):
    pass


def jwt_claims(token: str) -> dict[str, Any]:
    """不验签，只读 JWT 里的内容（过期时间、邮箱、套餐）。不是 JWT 返回空 dict。"""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def token_facts(access_token: str) -> dict[str, Any]:
    claims = jwt_claims(access_token)
    profile = claims.get(_PROFILE_CLAIM) if isinstance(claims.get(_PROFILE_CLAIM), dict) else {}
    auth = claims.get(_AUTH_CLAIM) if isinstance(claims.get(_AUTH_CLAIM), dict) else {}
    facts: dict[str, Any] = {}
    if isinstance(claims.get("exp"), (int, float)):
        facts["expires_at"] = int(claims["exp"])
    email = profile.get("email") or claims.get("email")
    if email:
        facts["email"] = str(email)
    if auth.get("chatgpt_plan_type"):
        facts["plan"] = str(auth["chatgpt_plan_type"])
    if auth.get("chatgpt_account_id"):
        facts["chatgpt_account_id"] = str(auth["chatgpt_account_id"])
    if isinstance(claims.get("client_id"), str):
        facts["client_id"] = claims["client_id"]
    return facts


def _looks_like_token(value: str) -> bool:
    return len(jwt_claims(value)) > 0


def parse_import(kind: str, payload: str) -> dict[str, Any]:
    """管理后台“添加账号”的几种写法，统一成 {access_token, refresh_token, session_token, client_id, email, plan, expires_at}。

    kind：
      session       chatgpt.com/api/auth/session 返回的整段 JSON（含 accessToken，可能含 sessionToken）
      access_token  只有 access token（过期后不能自动续期，除非另给 refresh token）
      refresh_token 只有 refresh token（加进来时先换一次 access token）
      codex         Codex 的 auth.json（tokens.access_token / refresh_token）
      auto          自动认
    """
    text = str(payload or "").strip()
    if not text:
        raise CredentialError("内容是空的")
    if kind == "auto":
        kind = _guess_kind(text)
    if kind == "session":
        return _from_session(_load_json(text))
    if kind == "codex":
        return _from_codex(_load_json(text))
    if kind == "access_token":
        token = text.removeprefix("Bearer ").strip()
        if not _looks_like_token(token):
            raise CredentialError("这不像是 access token（应当是三段的 JWT）")
        return {"access_token": token, **token_facts(token)}
    if kind == "refresh_token":
        if len(text) < 20 or " " in text:
            raise CredentialError("这不像是 refresh token")
        return {"refresh_token": text, "client_id": PLATFORM_CLIENT_ID}
    raise CredentialError("不认识的导入方式：" + kind)


def _guess_kind(text: str) -> str:
    if text.startswith("{"):
        data = _load_json(text)
        if isinstance(data.get("tokens"), dict):
            return "codex"
        return "session"
    if _looks_like_token(text.removeprefix("Bearer ").strip()):
        return "access_token"
    return "refresh_token"


def _load_json(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise CredentialError("不是合法的 JSON：" + str(exc)) from exc
    if not isinstance(data, dict):
        raise CredentialError("JSON 应当是一个对象")
    return data


def _from_session(data: dict[str, Any]) -> dict[str, Any]:
    token = str(data.get("accessToken") or data.get("access_token") or "").strip()
    session_token = str(data.get("sessionToken") or data.get("session_token") or "").strip()
    refresh = str(data.get("refreshToken") or data.get("refresh_token") or "").strip()
    if not token and not session_token:
        raise CredentialError("session JSON 里没有 accessToken 或 sessionToken")
    result: dict[str, Any] = {}
    if token:
        result["access_token"] = token
        result.update(token_facts(token))
    if session_token:
        result["session_token"] = session_token
    if refresh:
        result["refresh_token"] = refresh
        result.setdefault("client_id", PLATFORM_CLIENT_ID)
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    if user.get("email"):
        result["email"] = str(user["email"])
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    if account.get("planType"):
        result["plan"] = str(account["planType"])
    return result


def _from_codex(data: dict[str, Any]) -> dict[str, Any]:
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else data
    token = str(tokens.get("access_token") or "").strip()
    refresh = str(tokens.get("refresh_token") or "").strip()
    if not token and not refresh:
        raise CredentialError("auth.json 里没有 access_token 或 refresh_token")
    result: dict[str, Any] = {"client_id": CODEX_CLIENT_ID}
    if token:
        result["access_token"] = token
        result.update(token_facts(token))
        result["client_id"] = CODEX_CLIENT_ID
    if refresh:
        result["refresh_token"] = refresh
    id_token = str(tokens.get("id_token") or "")
    claims = jwt_claims(id_token)
    if claims.get("email") and "email" not in result:
        result["email"] = str(claims["email"])
    return result
