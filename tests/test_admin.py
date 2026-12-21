"""管理后台接口：登录、防跨站、账号导入不回显令牌、密钥只显示一次、代理、调用记录和用量。"""
from __future__ import annotations

import json

from conftest import ADMIN_KEY
from samples import access_token


def test_login_required_and_csrf(harness):
    assert harness.client.get("/admin/api/overview").status_code == 401
    r = harness.client.post("/admin/api/login", json={"key": "wrong"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "wrong_key"
    harness.login()
    cookie = harness.client.cookies.get("cra_admin")
    assert cookie and ADMIN_KEY not in cookie
    assert harness.client.get("/admin/api/overview").status_code == 200
    # 改东西的请求没带后台请求头：拒绝
    r = harness.client.post("/admin/api/keys", json={"name": "x"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf"
    assert harness.admin("POST", "/keys", json={"name": "x"}).status_code == 200
    harness.admin("POST", "/logout")
    assert harness.client.get("/admin/api/overview").status_code == 401


def test_login_rate_limit(harness):
    for _ in range(10):
        harness.client.post("/admin/api/login", json={"key": "wrong"})
    r = harness.client.post("/admin/api/login", json={"key": ADMIN_KEY})
    assert r.status_code == 429


def test_import_account_never_echoes_tokens(harness):
    harness.login()
    token = access_token("import@example.com", plan="team")
    session = json.dumps({"user": {"email": "import@example.com"}, "accessToken": token, "sessionToken": "secret-session-value"})
    r = harness.admin("POST", "/accounts", json={"kind": "session", "payload": session, "label": "我的号"})
    assert r.status_code == 200, r.text
    body = r.text
    assert token not in body and "secret-session-value" not in body
    view = r.json()["account"]
    assert view["label"] == "我的号" and view["email"] == "import@example.com" and view["plan"] == "team"
    assert view["has_access_token"] and view["has_session_token"] and view["can_refresh"] and view["usable"]
    assert "access_token" not in view and "session_token" not in view and "device_id" not in view
    # 同一个邮箱再导入：更新原来那个，不新建
    r = harness.admin("POST", "/accounts", json={"kind": "auto", "payload": token})
    assert r.json()["updated"] is True and len(harness.store.accounts()) == 1
    listing = harness.admin("GET", "/accounts").text
    assert token not in listing and "secret-session-value" not in listing
    r = harness.admin("POST", "/accounts", json={"kind": "access_token", "payload": "not-a-token"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_credentials"


def test_relogin_replaces_tokens_and_keeps_the_account(harness):
    harness.login()
    old_token = access_token("re@example.com", exp=1_000_000_000)
    account = harness.add_account("re@example.com", access_token=old_token, refresh_token="dead-refresh", client_id="app_old",
                                  expires_at=1_000_000_000, status="invalid", status_note="refresh token 续期失败", label="老号",
                                  proxy="direct", model_choice='["gpt-6", "thinking"]')
    harness.store.count_use(account["id"], True)
    harness.store.count_use(account["id"], False)
    other = harness.add_account("other@example.com")
    # 登录成了别的账号：不换，原来的令牌也不动
    r = harness.admin("POST", "/accounts", json={"kind": "auto", "payload": access_token("stranger@example.com"), "account": account["id"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "account_mismatch"
    assert harness.store.account(account["id"])["access_token"] == old_token
    r = harness.admin("POST", "/accounts", json={"kind": "auto", "payload": access_token("re@example.com"), "account": "acc_missing"})
    assert r.status_code == 404
    # 用同一个账号的新凭证重新登录：编号、名字、出口、默认模型、次数都留着，令牌整套换掉
    new_token = access_token("RE@example.com", plan="go")
    session = json.dumps({"user": {"email": "RE@example.com"}, "accessToken": new_token, "sessionToken": "fresh-session"})
    r = harness.admin("POST", "/accounts", json={"kind": "session", "payload": session, "account": account["id"], "label": "不该改", "proxy": ""})
    assert r.status_code == 200, r.text
    assert new_token not in r.text and "fresh-session" not in r.text
    data = r.json()
    assert data["relogin"] is True and data["account"]["id"] == account["id"]
    view = data["account"]
    assert view["label"] == "老号" and view["proxy"] == "direct" and view["model_choice"] == ["gpt-6", "thinking"]
    assert view["status"] == "ok" and view["status_note"] == "" and view["usable"] and view["plan"] == "go"
    assert view["success"] == 1 and view["failure"] == 1
    saved = harness.store.account(account["id"])
    assert saved["access_token"] == new_token and saved["session_token"] == "fresh-session"
    assert saved["refresh_token"] == "" and saved["client_id"] != "app_old" and saved["expires_at"] == 4_102_444_800
    assert len(harness.store.accounts()) == 2 and harness.store.account(other["id"])["access_token"] == other["access_token"]
    # OAuth 这条路也认 account：登录过期时照常报错，账号不存在是 404
    flow = harness.admin("POST", "/oauth/start", json={"client": "platform"}).json()["flow"]
    r = harness.admin("POST", "/oauth/finish", json={"flow": flow, "callback": "http://localhost/cb?code=x&state=wrong", "account": account["id"]})
    assert r.status_code == 400
    r = harness.admin("POST", "/oauth/finish", json={"flow": flow, "callback": "http://localhost/cb?code=x", "account": "acc_missing"})
    assert r.status_code == 404


def test_account_edit_check_delete(harness):
    harness.login()
    account = harness.add_account()
    r = harness.admin("PATCH", "/accounts/" + account["id"], json={"label": "新名字", "enabled": False, "proxy": "direct"})
    assert r.json()["account"]["label"] == "新名字" and r.json()["account"]["enabled"] == 0
    assert r.json()["account"]["proxy"] == "direct"
    r = harness.admin("PATCH", "/accounts/" + account["id"], json={"proxy": "ftp://bad"})
    assert r.status_code == 400
    harness.admin("PATCH", "/accounts/" + account["id"], json={"enabled": True})
    r = harness.admin("POST", "/accounts/%s/check" % account["id"])
    assert r.status_code == 200 and r.json()["info"]["default_model"] == "gpt-test"
    assert harness.store.account(account["id"])["default_model"] == "gpt-test"
    # 只有 access token 的账号不能续期
    r = harness.admin("POST", "/accounts/%s/refresh" % account["id"])
    assert r.status_code == 400 and r.json()["error"]["code"] == "cannot_refresh"
    assert harness.store.account(account["id"])["status"] == "ok"
    assert harness.admin("DELETE", "/accounts/" + account["id"]).json() == {"ok": True}
    assert harness.admin("DELETE", "/accounts/" + account["id"]).status_code == 404


def test_keys_show_secret_once(harness):
    harness.login()
    r = harness.admin("POST", "/keys", json={"name": "网站"})
    secret = r.json()["secret"]
    key_id = r.json()["key"]["id"]
    assert secret.startswith("sk-cra-")
    listing = harness.admin("GET", "/keys").json()
    assert listing["env_keys"] == 1
    assert secret not in json.dumps(listing) and listing["keys"][0]["preview"].endswith(secret[-4:])
    assert harness.client.get("/v1/models", headers={"Authorization": "Bearer " + secret}).status_code in (200, 503)
    harness.admin("PATCH", "/keys/" + key_id, json={"enabled": False, "name": "改名"})
    assert harness.admin("GET", "/keys").json()["keys"][0]["name"] == "改名"
    assert harness.client.get("/v1/models", headers={"Authorization": "Bearer " + secret}).status_code == 401
    assert harness.admin("DELETE", "/keys/" + key_id).json() == {"ok": True}


def test_proxies_and_default(harness):
    harness.login()
    assert harness.admin("POST", "/proxies", json={"name": "坏的", "url": "not a url"}).status_code == 400
    r = harness.admin("POST", "/proxies", json={"name": "台湾", "url": "socks5://user:pass@127.0.0.1:7895"})
    proxy = r.json()["proxy"]
    assert proxy["url"] == "socks5://user:****@127.0.0.1:7895"
    assert "pass" not in harness.admin("GET", "/proxies").text
    account = harness.add_account(proxy="id:" + proxy["id"])
    assert harness.client.app.state.ctx.pool.proxy_for(harness.store.account(account["id"])) == "socks5://user:pass@127.0.0.1:7895"
    r = harness.admin("PUT", "/settings", json={"default_proxy": "http://127.0.0.1:7890"})
    assert r.json()["default_proxy"] == "http://127.0.0.1:7890"
    other = harness.add_account("b@example.com")
    assert harness.client.app.state.ctx.pool.proxy_for(other) == "http://127.0.0.1:7890"
    assert harness.admin("PUT", "/settings", json={"default_proxy": "id:missing"}).status_code == 400
    # 删掉代理：用它的账号改走默认出口
    assert harness.admin("DELETE", "/proxies/" + proxy["id"]).json() == {"ok": True}
    assert harness.store.account(account["id"])["proxy"] == ""


def test_overview_calls_usage(harness):
    harness.login()
    account = harness.add_account()
    secret = harness.api_key("网站")
    harness.client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + secret},
                        json={"messages": [{"role": "user", "content": "x"}]})
    overview = harness.admin("GET", "/overview").json()
    assert overview["accounts"]["usable"] == 1 and overview["today"]["calls"] == 1 and overview["today"]["ok"] == 1
    assert overview["tz_offset"] == 480
    calls = harness.admin("GET", "/calls").json()
    assert calls["total"] == 1 and calls["calls"][0]["account_id"] == account["id"]
    assert harness.admin("GET", "/calls", params={"ok": "0"}).json()["total"] == 0
    usage = harness.admin("GET", "/usage", params={"days": 7}).json()
    assert usage["days"] == 7 and usage["by_key"][0]["calls"] == 1 and usage["by_model"][0]["model"] == "auto"
    settings = harness.admin("GET", "/settings").json()
    assert settings["impersonate"] == "chrome146" and "admin_key" not in settings


def test_oauth_start_makes_pkce_link(harness):
    harness.login()
    r = harness.admin("POST", "/oauth/start", json={"client": "platform", "email": "x@example.com"})
    data = r.json()
    assert data["url"].startswith("https://auth.openai.com/") and "code_challenge=" in data["url"]
    assert "code_challenge_method=S256" in data["url"] and data["flow"]
    r = harness.admin("POST", "/oauth/finish", json={"flow": data["flow"], "callback": "http://localhost/cb?code=x&state=wrong"})
    assert r.status_code == 400
    assert harness.admin("POST", "/oauth/start", json={"client": "nope"}).status_code == 400


def test_console_page_and_headers(harness):
    r = harness.client.get("/admin/")
    assert r.status_code == 200 and "app.js" in r.text
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert harness.client.get("/admin/static/app.js").status_code == 200
    assert harness.client.get("/admin/static/style.css").status_code == 200
    assert harness.client.get("/", follow_redirects=False).headers["location"] == "/admin/"
