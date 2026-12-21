"""数据存在一个 SQLite 文件里（数据目录下的 cra.db）：账号、调用密钥、代理、设置、调用记录，
以及 Responses 接口记下的回答、会话、文件各在哪个账号上（responses / conversations / files）。

账号的令牌是明文存的：数据目录只应当有运行这个服务的用户能读。
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id              TEXT PRIMARY KEY,
    label           TEXT NOT NULL DEFAULT '',
    email           TEXT NOT NULL DEFAULT '',
    plan            TEXT NOT NULL DEFAULT '',
    access_token    TEXT NOT NULL DEFAULT '',
    refresh_token   TEXT NOT NULL DEFAULT '',
    session_token   TEXT NOT NULL DEFAULT '',
    client_id       TEXT NOT NULL DEFAULT '',
    expires_at      INTEGER NOT NULL DEFAULT 0,
    proxy           TEXT NOT NULL DEFAULT '',
    enabled         INTEGER NOT NULL DEFAULT 1,
    status          TEXT NOT NULL DEFAULT 'ok',
    status_note     TEXT NOT NULL DEFAULT '',
    cooldown_until  INTEGER NOT NULL DEFAULT 0,
    device_id       TEXT NOT NULL DEFAULT '',
    success         INTEGER NOT NULL DEFAULT 0,
    failure         INTEGER NOT NULL DEFAULT 0,
    last_used_at    INTEGER NOT NULL DEFAULT 0,
    last_refresh_at INTEGER NOT NULL DEFAULT 0,
    last_check_at   INTEGER NOT NULL DEFAULT 0,
    default_model   TEXT NOT NULL DEFAULT '',
    model_choice    TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL DEFAULT 0,
    updated_at      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS api_keys (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL DEFAULT '',
    key_hash     TEXT NOT NULL UNIQUE,
    preview      TEXT NOT NULL DEFAULT '',
    enabled      INTEGER NOT NULL DEFAULT 1,
    uses         INTEGER NOT NULL DEFAULT 0,
    last_used_at INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS proxies (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL DEFAULT '',
    url          TEXT NOT NULL,
    checked_at   INTEGER NOT NULL DEFAULT 0,
    check_result TEXT NOT NULL DEFAULT '',
    created_at   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS calls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    at              INTEGER NOT NULL,
    key_id          TEXT NOT NULL DEFAULT '',
    endpoint        TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL DEFAULT '',
    account_id      TEXT NOT NULL DEFAULT '',
    stream          INTEGER NOT NULL DEFAULT 0,
    ok              INTEGER NOT NULL DEFAULT 1,
    error_code      TEXT NOT NULL DEFAULT '',
    http_status     INTEGER NOT NULL DEFAULT 200,
    duration_ms     INTEGER NOT NULL DEFAULT 0,
    first_ms        INTEGER NOT NULL DEFAULT 0,
    in_chars        INTEGER NOT NULL DEFAULT 0,
    out_chars       INTEGER NOT NULL DEFAULT 0,
    client_ip       TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS calls_at ON calls(at);
CREATE TABLE IF NOT EXISTS responses (
    id              TEXT PRIMARY KEY,
    key_id          TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL DEFAULT 0,
    updated_at      INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT '',
    account_id      TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    question_id     TEXT NOT NULL DEFAULT '',
    message_id      TEXT NOT NULL DEFAULT '',
    data            TEXT NOT NULL DEFAULT '{}',
    input           TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS responses_created ON responses(created_at);
CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    key_id      TEXT NOT NULL DEFAULT '',
    chatgpt_id  TEXT NOT NULL DEFAULT '',
    account_id  TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL DEFAULT 0,
    metadata    TEXT NOT NULL DEFAULT '{}',
    pending     TEXT NOT NULL DEFAULT '[]',
    deleted_at  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS conversations_chatgpt ON conversations(chatgpt_id);
CREATE TABLE IF NOT EXISTS files (
    id          TEXT PRIMARY KEY,
    key_id      TEXT NOT NULL DEFAULT '',
    account_id  TEXT NOT NULL DEFAULT '',
    filename    TEXT NOT NULL DEFAULT '',
    purpose     TEXT NOT NULL DEFAULT '',
    mime        TEXT NOT NULL DEFAULT '',
    bytes       INTEGER NOT NULL DEFAULT 0,
    width       INTEGER NOT NULL DEFAULT 0,
    height      INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL DEFAULT 0
);
"""

ACCOUNT_FIELDS = {
    "label", "email", "plan", "access_token", "refresh_token", "session_token", "client_id", "expires_at", "proxy",
    "enabled", "status", "status_note", "cooldown_until", "last_refresh_at", "last_check_at", "default_model", "note",
    "model_choice",
}
# 以后加的列：已有的库启动时补上
ADDED_COLUMNS = {"accounts": {"model_choice": "TEXT NOT NULL DEFAULT ''"}}
SECRET_FIELDS = ("access_token", "refresh_token", "session_token")
CALL_FIELDS = ("at", "key_id", "endpoint", "model", "account_id", "stream", "ok", "error_code", "http_status",
               "duration_ms", "first_ms", "in_chars", "out_chars", "client_ip", "conversation_id")


def now() -> int:
    return int(time.time())


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_id(prefix: str) -> str:
    return prefix + "_" + uuid.uuid4().hex[:12]


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
            self._db.executescript(SCHEMA)
            for table, columns in ADDED_COLUMNS.items():
                have = {r["name"] for r in self._db.execute("PRAGMA table_info(%s)" % table)}
                for name, kind in columns.items():
                    if name not in have:
                        self._db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, kind))

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _one(self, sql: str, args: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self._rows(sql, args)
        return rows[0] if rows else None

    def _run(self, sql: str, args: tuple[Any, ...] = ()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # ---- 账号 ----

    def add_account(self, values: dict[str, Any]) -> dict[str, Any]:
        account_id = new_id("acc")
        row = {k: v for k, v in values.items() if k in ACCOUNT_FIELDS}
        row.update({"id": account_id, "device_id": str(uuid.uuid4()), "created_at": now(), "updated_at": now()})
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        self._run("INSERT INTO accounts (%s) VALUES (%s)" % (columns, marks), tuple(row.values()))
        return self.account(account_id) or {}

    def account(self, account_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM accounts WHERE id = ?", (account_id,))

    def accounts(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM accounts ORDER BY created_at")

    def update_account(self, account_id: str, values: dict[str, Any]) -> None:
        row = {k: v for k, v in values.items() if k in ACCOUNT_FIELDS}
        if not row:
            return
        row["updated_at"] = now()
        assignments = ", ".join(k + " = ?" for k in row)
        self._run("UPDATE accounts SET %s WHERE id = ?" % assignments, tuple(row.values()) + (account_id,))

    def count_use(self, account_id: str, ok: bool) -> None:
        column = "success" if ok else "failure"
        self._run("UPDATE accounts SET %s = %s + 1, last_used_at = ? WHERE id = ?" % (column, column), (now(), account_id))

    def delete_account(self, account_id: str) -> bool:
        return self._run("DELETE FROM accounts WHERE id = ?", (account_id,)) > 0

    # ---- 调用密钥 ----

    def create_key(self, name: str) -> tuple[dict[str, Any], str]:
        secret = "sk-cra-" + secrets.token_urlsafe(32)
        key_id = new_id("key")
        self._run("INSERT INTO api_keys (id, name, key_hash, preview, created_at) VALUES (?, ?, ?, ?, ?)",
                  (key_id, name[:60], hash_key(secret), secret[:10] + "…" + secret[-4:], now()))
        return self.key(key_id) or {}, secret

    def key(self, key_id: str) -> dict[str, Any] | None:
        return self._one("SELECT id, name, preview, enabled, uses, last_used_at, created_at FROM api_keys WHERE id = ?", (key_id,))

    def keys(self) -> list[dict[str, Any]]:
        return self._rows("SELECT id, name, preview, enabled, uses, last_used_at, created_at FROM api_keys ORDER BY created_at")

    def key_by_secret(self, secret: str) -> dict[str, Any] | None:
        return self._one("SELECT id, name, enabled FROM api_keys WHERE key_hash = ?", (hash_key(secret),))

    def touch_key(self, key_id: str) -> None:
        self._run("UPDATE api_keys SET uses = uses + 1, last_used_at = ? WHERE id = ?", (now(), key_id))

    def update_key(self, key_id: str, *, name: str | None = None, enabled: bool | None = None) -> bool:
        changed = 0
        if name is not None:
            changed += self._run("UPDATE api_keys SET name = ? WHERE id = ?", (name[:60], key_id))
        if enabled is not None:
            changed += self._run("UPDATE api_keys SET enabled = ? WHERE id = ?", (1 if enabled else 0, key_id))
        return changed > 0

    def delete_key(self, key_id: str) -> bool:
        return self._run("DELETE FROM api_keys WHERE id = ?", (key_id,)) > 0

    # ---- 代理 ----

    def add_proxy(self, name: str, url: str) -> dict[str, Any]:
        proxy_id = new_id("px")
        self._run("INSERT INTO proxies (id, name, url, created_at) VALUES (?, ?, ?, ?)", (proxy_id, name[:60], url, now()))
        return self.proxy(proxy_id) or {}

    def proxy(self, proxy_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM proxies WHERE id = ?", (proxy_id,))

    def proxies(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM proxies ORDER BY created_at")

    def update_proxy(self, proxy_id: str, values: dict[str, Any]) -> bool:
        row = {k: v for k, v in values.items() if k in ("name", "url", "checked_at", "check_result")}
        if not row:
            return False
        assignments = ", ".join(k + " = ?" for k in row)
        return self._run("UPDATE proxies SET %s WHERE id = ?" % assignments, tuple(row.values()) + (proxy_id,)) > 0

    def delete_proxy(self, proxy_id: str) -> bool:
        removed = self._run("DELETE FROM proxies WHERE id = ?", (proxy_id,)) > 0
        if removed:
            self._run("UPDATE accounts SET proxy = '' WHERE proxy = ?", ("id:" + proxy_id,))
            if self.setting("default_proxy") == "id:" + proxy_id:
                self.set_setting("default_proxy", "")
        return removed

    # ---- 设置 ----

    def setting(self, key: str, default: str = "") -> str:
        row = self._one("SELECT value FROM settings WHERE key = ?", (key,))
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._run("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                  (key, value))

    # ---- 调用记录 ----

    def record_call(self, values: dict[str, Any]) -> None:
        row = {k: values.get(k) for k in CALL_FIELDS if values.get(k) is not None}
        row.setdefault("at", now())
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        self._run("INSERT INTO calls (%s) VALUES (%s)" % (columns, marks), tuple(row.values()))

    def calls(self, *, page: int = 1, size: int = 50, ok: bool | None = None, key_id: str = "", account_id: str = "",
              endpoint: str = "") -> tuple[list[dict[str, Any]], int]:
        where, args = ["1 = 1"], []
        if ok is not None:
            where.append("ok = ?")
            args.append(1 if ok else 0)
        for column, value in (("key_id", key_id), ("account_id", account_id), ("endpoint", endpoint)):
            if value:
                where.append(column + " = ?")
                args.append(value)
        clause = " AND ".join(where)
        total = self._one("SELECT COUNT(*) AS n FROM calls WHERE " + clause, tuple(args))
        rows = self._rows("SELECT * FROM calls WHERE %s ORDER BY at DESC, id DESC LIMIT ? OFFSET ?" % clause,
                          tuple(args) + (size, max(0, page - 1) * size))
        return rows, int(total["n"]) if total else 0

    def usage(self, since: int, tz_offset_min: int = 480) -> dict[str, Any]:
        shift = tz_offset_min * 60
        daily = self._rows(
            "SELECT (at + ?) / 86400 AS day, COUNT(*) AS calls, SUM(ok) AS ok, SUM(out_chars) AS out_chars, "
            "AVG(CASE WHEN ok = 1 AND first_ms > 0 THEN first_ms END) AS avg_first_ms "
            "FROM calls WHERE at >= ? GROUP BY day ORDER BY day", (shift, since))
        by_key = self._rows(
            "SELECT key_id, COUNT(*) AS calls, SUM(ok) AS ok, SUM(out_chars) AS out_chars FROM calls WHERE at >= ? "
            "GROUP BY key_id ORDER BY calls DESC", (since,))
        by_account = self._rows(
            "SELECT account_id, COUNT(*) AS calls, SUM(ok) AS ok FROM calls WHERE at >= ? AND account_id != '' "
            "GROUP BY account_id ORDER BY calls DESC", (since,))
        by_model = self._rows(
            "SELECT model, COUNT(*) AS calls FROM calls WHERE at >= ? GROUP BY model ORDER BY calls DESC", (since,))
        errors = self._rows(
            "SELECT error_code, COUNT(*) AS calls FROM calls WHERE at >= ? AND ok = 0 GROUP BY error_code ORDER BY calls DESC",
            (since,))
        return {"daily": daily, "by_key": by_key, "by_account": by_account, "by_model": by_model, "errors": errors}

    def prune_calls(self, before: int) -> int:
        return self._run("DELETE FROM calls WHERE at < ?", (before,))

    # ---- Responses 接口：回答、会话、文件 ----

    def _upsert(self, table: str, row: dict[str, Any]) -> None:
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        updates = ", ".join("%s = excluded.%s" % (k, k) for k in row if k != "id")
        self._run("INSERT INTO %s (%s) VALUES (%s) ON CONFLICT(id) DO UPDATE SET %s" % (table, columns, marks, updates),
                  tuple(row.values()))

    def save_response(self, row: dict[str, Any]) -> None:
        self._upsert("responses", {**row, "updated_at": now()})

    def response(self, response_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM responses WHERE id = ?", (response_id,))

    def delete_response(self, response_id: str) -> int:
        return self._run("DELETE FROM responses WHERE id = ?", (response_id,))

    def prune_responses(self, before: int) -> int:
        return self._run("DELETE FROM responses WHERE created_at < ?", (before,))

    def save_conversation(self, row: dict[str, Any]) -> None:
        self._upsert("conversations", row)

    def conversation(self, conversation_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))

    def conversation_for(self, chatgpt_id: str, key_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM conversations WHERE chatgpt_id = ? AND key_id = ? AND deleted_at = 0 "
                         "ORDER BY created_at LIMIT 1", (chatgpt_id, key_id))

    def save_file(self, row: dict[str, Any]) -> None:
        self._upsert("files", row)

    def file(self, file_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM files WHERE id = ?", (file_id,))

    def files(self, key_id: str, *, purpose: str = "", limit: int = 20, after: str = "",
              order: str = "desc") -> list[dict[str, Any]]:
        where, args = ["key_id = ?"], [key_id]
        if purpose:
            where.append("purpose = ?")
            args.append(purpose)
        if after:
            pivot = self.file(after)
            if pivot:
                where.append("(created_at, id) %s (?, ?)" % ("<" if order == "desc" else ">"))
                args += [pivot["created_at"], pivot["id"]]
        direction = "DESC" if order == "desc" else "ASC"
        return self._rows("SELECT * FROM files WHERE %s ORDER BY created_at %s, id %s LIMIT ?"
                          % (" AND ".join(where), direction, direction), tuple(args) + (limit,))

    def delete_file(self, file_id: str) -> int:
        return self._run("DELETE FROM files WHERE id = ?", (file_id,))

