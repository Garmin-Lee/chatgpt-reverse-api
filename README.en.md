<div align="center">

# chatgpt-reverse-api

**A self-hosted ChatGPT Web (`chatgpt.com`) proxy with real multi-turn conversation continuity and structured built-in web tools**

Native OpenAI Responses API · Chat Completions · Multi-account pool & live quotas · Zero-build admin UI

[简体中文](README.md) | **English**

[![CI](https://github.com/Garmin-Lee/chatgpt-reverse-api/actions/workflows/ci.yml/badge.svg)](https://github.com/Garmin-Lee/chatgpt-reverse-api/actions/workflows/ci.yml)
[![Latest Release](https://img.shields.io/github/v/release/Garmin-Lee/chatgpt-reverse-api)](https://github.com/Garmin-Lee/chatgpt-reverse-api/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab)](pyproject.toml)
[![MIT License](https://img.shields.io/badge/license-MIT-555)](LICENSE)

[Why This Project](#why-this-project) · [Zero-Lock-In SDK](#what-works-out-of-the-box-with-official-sdks) · [Quick Start](#quick-start) · [API Overview](#api-overview) · [Deployment](#configuration--deployment) · [Changelog](CHANGELOG.md)

</div>

> [!NOTE]
> This is an **unofficial reverse-engineered interface for ChatGPT Web**, intended strictly for personal learning and research. Using it may violate OpenAI's Terms of Service and risk account limits or bans—never use important accounts. See the full [Disclaimer](#disclaimer) below.

## Admin Console Preview

![Overview dashboard: model slider, reasoning effort, and 14-day traffic chart (mock data)](docs/overview.png)

<details>
<summary>View account pool & per-account quota windows (mock data)</summary>

![Per-account quota windows, reset timers, and balance](docs/accounts.png)

</details>

<sub>Screenshots use local mock accounts and synthetic traffic. Actual models, quota windows, and reasoning options depend on your account plan.</sub>

---

## Why This Project

Most ChatGPT Web proxies stop at stateless `/v1/chat/completions` forwarding: every turn resends full history, web search often duplicates paragraphs mid-stream, and ChatGPT Web's built-in tools (citations, Python code interpreter outputs, sandbox files, generated images, reasoning summaries) are either dropped or dumped into plain text.

`chatgpt-reverse-api` exposes ChatGPT Web's two biggest advantages—**real saved multi-turn conversations** and **built-in web tools**—through the standard **OpenAI Responses API**:

| Capability | Typical `chat/completions` Proxy | `chatgpt-reverse-api` |
| --- | --- | --- |
| **Multi-turn continuity** | Resends full message history on every turn | **Real saved web threads**: continue with standard `previous_response_id` / `conversation` (no history resend) plus `regenerate` |
| **Disconnect & long-thinking recovery** | Dropped stream loses the whole answer | **Background mode & web sync**: `GET /v1/responses/{id}` pulls final text, citations & images directly back from ChatGPT Web |
| **Built-in web tools** | Dropped or mixed into answer text | **Standard Responses items**: web search + `url_citation`, Python code interpreter logs/plots/sandbox file downloads, image gen, reasoning summaries |
| **Streaming accuracy** | Duplicate paragraphs during web-search rewrites | **Exact diff streaming**: deduplicated incremental deltas |
| **Models, effort & quotas** | Hardcoded model slugs, blind rate limits | **Synced web picker**: merged catalog, 5 reasoning levels + fast tier, live 5h/weekly quota windows, per-account defaults, Astra fallback |
| **Account operations** | Expired token means deleting account & losing threads | Session JSON / Token / OAuth PKCE import, **one-click Re-login preserving threads**, per-account proxies, pre-output 429 failover |

> Lightweight footprint: Python + FastAPI + SQLite + vanilla JS console (no Node build step), ~45 MB RAM in Docker.

---

## What Works Out of the Box with Official SDKs

**No custom SDK or proprietary parameters required** for core workflows. Point the official `openai` Python or JS SDK at your server (`base_url="http://127.0.0.1:8080/v1"`) to use:

| Feature | Standard OpenAI Responses Protocol | How It Works |
| --- | :---: | --- |
| **Stateful multi-turn follow-ups** | ✅ Zero changes | Pass `previous_response_id` or `conversation` (`/v1/conversations`); automatically pinned to the owning account and web thread |
| **Background mode & resume** | ✅ Zero changes | `background=True` + `responses.retrieve(id)` or `stream=True&starting_after=n` |
| **Reasoning summaries** | ✅ Zero changes | Standard `reasoning` output items (`summary_text`) and `reasoning_summary_text.delta` events |
| **Web search & citations** | ✅ Zero changes | Standard `web_search_call` items + `url_citation` annotations with URLs, titles, and text offsets |
| **Code interpreter & sandbox files** | ✅ Zero changes | Standard `code_interpreter_call` items (code, logs, image URLs) + `container_file_citation` + `/v1/containers/.../content` downloads |
| **File uploads & thread history** | ✅ Zero changes | Standard `/v1/files` upload/download and `/v1/conversations/{id}/items` history listing |
| **Web-only extras (optional)** | Under `chatgpt` field | Only needed for web-specific extras: downloading `image_generation_call` outputs via `chatgpt.images` (`file_id` → standard `/v1/files/{id}/content`), `chatgpt.regenerate`, attaching to pre-existing web threads, `chatgpt.back` rewrite hints, `async_images`, and thinking duration |

### Scope & Limitations

- **Great for**: Third-party chat apps (Cherry Studio, Open WebUI, LobeChat, ChatBox, NextChat) via `/v1/chat/completions`; official OpenAI SDK apps that want **stateful follow-ups + ChatGPT Web search/citations + code interpreter + vision** via `/v1/responses`; centralized multi-account & quota management.
- **Not supported**: This project proxies **ChatGPT Web only**—it does **not** proxy the Codex backend and **does not support client-side function calling** (Codex CLI, Agents SDK local tool loops; `function`, `custom`, `mcp`, `shell`, and `apply_patch` tools return HTTP 400). Built-in web tools are triggered autonomously by ChatGPT Web.
- **Not supported**: `/v1/responses/compact` and strict JSON Schema outputs; `temperature`, `max_output_tokens`, and `text.format` are echoed only.

---

## Quick Start

### Option 1: Docker Compose (Recommended)

```bash
git clone https://github.com/Garmin-Lee/chatgpt-reverse-api.git
cd chatgpt-reverse-api
cp .env.example .env        # configure proxy, port, or admin key
docker compose up -d --build
```

The service listens on `127.0.0.1:8080` by default. If `CRA_ADMIN_KEY` is omitted in `.env`, a random key is created on first boot:

```bash
docker compose exec cra cat /data/admin_key.txt
```

Open <http://127.0.0.1:8080/admin/> and finish setup in 3 steps:
1. Sign in with your admin key.
2. Under **Accounts**, add one or more ChatGPT accounts (Session JSON from `https://chatgpt.com/api/auth/session`, token, or OAuth PKCE) and click **Check**.
3. Under **API Keys**, create a `sk-cra-...` key (displayed once).

> [!TIP]
> Inside Docker, `127.0.0.1` refers to the container itself. Use `http://host.docker.internal:<port>` to reach a proxy on the host (already mapped in `docker-compose.yml`), or switch to `network_mode: host`.

### Option 2: Run Directly with Python

Requires Python 3.11+:

```bash
git clone https://github.com/Garmin-Lee/chatgpt-reverse-api.git
cd chatgpt-reverse-api
python -m venv .venv
. .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install .
CRA_HOST=127.0.0.1 CRA_PORT=8080 cra      # or: python -m cra
```

---

## Usage Examples

### 1. Official OpenAI Python SDK: Follow-up Conversations + Built-in Web Tools

Uses only the standard `openai` package—no custom fields needed:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="sk-cra-your-api-key",
)

# Turn 1: saved ChatGPT Web thread with structured web search, reasoning, and code outputs
r1 = client.responses.create(
    model="default",
    input="Search the web for the headline features in Python 3.13 and cite your sources.",
    reasoning={"summary": "auto"},
)
print("Answer:", r1.output_text)

for item in r1.output:
    if item.type == "reasoning":
        print("Reasoning:", [p.text for p in item.summary])
    elif item.type == "web_search_call":
        print("Web search:", item.action)
    elif item.type == "code_interpreter_call":
        print("Python code:", item.code, "Outputs:", item.outputs)
    elif item.type == "message":
        for ann in item.content[0].annotations:
            if ann.type == "url_citation":
                print("Citation:", ann.title, ann.url)

# Turn 2: continue the same web thread without resending Turn 1
r2 = client.responses.create(
    model="default",
    input="Expand on free-threaded Python in 3 sentences.",
    previous_response_id=r1.id,
)
print("Follow-up:", r2.output_text)
```

> Need stateless ephemeral chats instead? Use `client.chat.completions.create(model="default", ...)` or pass `store=False` to `responses.create`.

### 2. Third-Party Chat Clients (Cherry Studio / Open WebUI / ChatBox / LobeChat)

- **Base URL**: `http://127.0.0.1:8080/v1` (or your HTTPS reverse proxy URL)
- **API Key**: `sk-cra-...` from the admin console
- **Model**: `default` (tracks your dashboard slider / per-account default), `auto`, or any ID from `/v1/models`

### 3. curl Quick Check

```bash
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS -H "Authorization: Bearer $CRA_API_KEY" http://127.0.0.1:8080/v1/models/default

curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $CRA_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "default", "stream": true, "messages": [{"role": "user", "content": "Hello"}]}'
```

---

## API Overview

Authenticate requests with `Authorization: Bearer sk-cra-...` (or `X-API-Key`). All errors follow `{"error": {"code", "message", "type"}}`.

| Group | Endpoints | Description |
| --- | --- | --- |
| **Responses (Recommended)** | `POST /v1/responses` | Streaming, non-streaming, background mode; saved web threads (`store: true` default); follow-ups & built-in tools |
| | `GET` / `DELETE /v1/responses/{id}` | Retrieve (syncs latest web state; supports `stream=true&starting_after=n`) / delete local record |
| | `POST /v1/responses/{id}/cancel` | Cancel an in-progress run |
| | `GET /v1/responses/{id}/input_items`, `POST /v1/responses/input_tokens` | List inputs, estimate input token count |
| **Conversations** | `POST` / `GET` / `DELETE /v1/conversations[/{id}]` | Create, inspect, update metadata, delete (also hides the web thread) |
| | `GET /v1/conversations/{id}/items[/{item_id}]` | Read full branch items (supports pre-existing web conversation IDs too) |
| **Files** | `POST` / `GET` / `DELETE /v1/files[/{id}]` | Upload via `multipart/form-data`, list, inspect, delete local record |
| | `GET /v1/files/{id}/content` | Download uploaded files, code interpreter plots, or generated images |
| **Containers** | `GET /v1/containers/{id}[/files[/{file_id}[/content]]]` | Download code interpreter `sandbox:/mnt/data/...` outputs |
| **OpenAI Compat** | `POST /v1/chat/completions` | Streaming & non-streaming chat, vision (`data:` URLs), `reasoning_effort`, `service_tier: "fast"`, `include_reasoning`, `store` (default `false`) |
| | `GET /v1/models`, `GET /v1/models/default` | Merged web model catalog (with slider presets & tiers) and active default |
| **Helpers** | `GET /api/assets/image?url=...`, `GET /api/assets/favicon?domain=...` | Proxy `images.openai.com` images and site favicons through configured egress |
| | `GET /api/accounts`, `GET /healthz` | Usable account summaries (no tokens), health check |

**Reasoning effort aliases**: `min` (`minimal`/`low`) · `standard` (`medium`) · `extended` (`high`) · `xhigh` · `max`. Pass `service_tier: "fast"` (or `"priority"`) for the fast tier when supported. See the [Chinese README](README.md#接口说明) for the complete field-by-field extension reference.

---

## Configuration & Deployment

All configuration uses `CRA_`-prefixed environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `CRA_HOST` / `CRA_PORT` | `0.0.0.0` / `8080` | Bind host and port |
| `CRA_DATA_DIR` | `data` | Data directory (`cra.db`, generated `admin_key.txt`); `/data` in Docker |
| `CRA_ADMIN_KEY` | auto-generated | Admin console password; generated into `admin_key.txt` if unset |
| `CRA_API_KEYS` | empty | Comma-separated static API keys (in addition to dashboard keys) |
| `CRA_PROXY` | empty | Default egress proxy (`http://...`, `socks5h://...`); dashboard default takes precedence |
| `CRA_IMPERSONATE` | `chrome146` | Browser TLS fingerprint for `curl_cffi` |
| `CRA_TIMEZONE` | `Asia/Shanghai` | Timezone sent to ChatGPT Web and used for daily charts |
| `CRA_REFRESH_INTERVAL` | `600` | Background token refresh & cleanup interval in seconds (min `60`) |
| `CRA_MAX_UPLOAD_MB` | `20` | Max upload size per image/file (MB) |
| `CRA_TRUST_PROXY_HEADERS` | `0` | Set to `1` behind a reverse proxy for `X-Forwarded-For` / HTTPS detection |
| `CRA_ALLOW_REMOTE_IMAGES` | `0` | Set to `1` to allow fetching remote `http(s)` image URLs |
| `CRA_CALL_RETENTION_DAYS` | `30` | Days to retain call logs |
| `CRA_LOG_LEVEL` | `info` | Log level |

### Nginx Reverse Proxy

Disable buffering and extend timeouts so long reasoning and SSE streams do not drop:

```nginx
server {
    listen 443 ssl;
    server_name api.example.com;

    client_max_body_size 25m;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 900s;
        proxy_send_timeout 900s;
    }
}
```

Set `CRA_TRUST_PROXY_HEADERS=1` and protect `/admin/` via private networking, IP allowlist, or Basic Auth.

---

## Security & Development

- Admin auth uses `HttpOnly`, `SameSite=Strict` cookies (12h TTL; 10-minute lockout after 10 failed logins), strict CSP, and CSRF header checks; API keys are stored hashed and tokens are never logged or shown in the UI.
- **Note**: ChatGPT account tokens are stored in plaintext in `<CRA_DATA_DIR>/cra.db`. Restrict filesystem permissions and never commit or publicly back up the database.

```bash
pip install -e ".[dev]"
pytest -q
node --check cra/console/app.js
```

All tests run offline using simulated ChatGPT Web event streams and conversation documents, including official `openai` SDK end-to-end checks.

---

## Disclaimer

> [!WARNING]
> - This is an **unofficial open-source project** and is not affiliated with or endorsed by OpenAI. It emulates browser requests to internal `chatgpt.com` endpoints that may change or break at any time.
> - Using ChatGPT Web through an unofficial proxy **may violate OpenAI's Terms of Service**, which may lead to rate limits, verification challenges, or permanent account bans. **Never use important accounts.** All risks rest with the user.
> - Use strictly for personal learning, research, and private experimentation in compliance with applicable laws. Do not operate public or commercial services with it.
> - For reliable, compliant production workloads and full function calling support, use the [official OpenAI API](https://platform.openai.com/).

## License

Licensed under the [MIT License](LICENSE).
