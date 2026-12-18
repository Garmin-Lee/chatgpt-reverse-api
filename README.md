# chatgpt-reverse-api

[![自动测试](https://github.com/Garmin-Lee/chatgpt-reverse-api/actions/workflows/ci.yml/badge.svg)](https://github.com/Garmin-Lee/chatgpt-reverse-api/actions/workflows/ci.yml)
[![最新版本](https://img.shields.io/github/v/release/Garmin-Lee/chatgpt-reverse-api)](https://github.com/Garmin-Lee/chatgpt-reverse-api/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab)](pyproject.toml)
[![MIT](https://img.shields.io/badge/license-MIT-555)](LICENSE)

[快速开始](#快速开始) · [接口说明](#接口说明) · [更新日志](CHANGELOG.md) · [参与开发](CONTRIBUTING.md) · [安全报告](SECURITY.md)

ChatGPT 网页版（chatgpt.com）的非官方接口服务。用你自己的 ChatGPT 账号，对外提供：

- **OpenAI 兼容接口**：`/v1/chat/completions`、`/v1/models`，现成的 OpenAI SDK 和各类客户端直接能用；
- **原生接口**：网页版的“正常会话”（留在账号里、能接着问）、文件上传下载、接回被打断的回答、配图和引用来源、思考与工具步骤；
- **管理后台**：管理账号池、调用密钥、出口代理，查看调用记录和用量。

> [!WARNING]
> **免责声明**
>
> - 这是**非官方**项目，与 OpenAI 没有任何关系。它模拟浏览器访问 chatgpt.com 的内部接口，这些接口随时可能变化，本项目随时可能失效。
> - 以这种方式使用 ChatGPT **可能违反 OpenAI 的使用条款**。账号可能因此被限制、要求验证或封禁。**不要使用重要的账号**，风险由使用者自行承担。
> - 请只用于个人学习和研究，遵守所在地的法律法规，不要用来提供公开服务或做违法违规的事情。
> - 需要稳定、合规的服务，请使用 [OpenAI 官方 API](https://platform.openai.com/)。

## 控制台预览

![模型切换、推理档位和近两周调用情况，使用模拟数据](docs/overview.png)

<details>
<summary>查看逐账号额度与重置时间（模拟数据）</summary>

![账号额度窗口与余额](docs/accounts.png)

</details>

截图使用本地模拟账号和合成调用记录。实际模型、额度窗口和可选档位由账号权限决定。

## 目录

- [功能](#功能)
- [快速开始](#快速开始)
- [添加账号](#添加账号)
- [配置](#配置)
- [反向代理](#反向代理)
- [接口说明](#接口说明)
- [管理后台](#管理后台)
- [数据与安全](#数据与安全)
- [开发](#开发)
- [许可证](#许可证)

## 功能

**账号池**

- 账号可以用三种方式加入：网页版的 session JSON、access token / refresh token、OAuth 授权登录（PKCE）。
- 令牌快过期时自动续期（refresh token 或 session token）；失效的账号自动标记，不再分配请求。
- 新会话分给当前最空闲的可用账号；遇到额度用完、被 Cloudflare 拦、令牌失效时，在还没输出任何内容之前自动换一个账号重试；额度用完的账号按上游给的时间冷却。
- 接着问的会话固定用原来的账号（会话和文件属于某一个账号）。

**出口代理**

- 默认出口 + 每个账号单独的出口（http / https / socks5 / socks5h），后台可以一键测试出口能否连上 chatgpt.com、落在哪个地区。
- 用浏览器指纹（curl_cffi 模拟 Chrome）访问，按网页版的流程完成 sentinel 校验（工作量证明、turnstile）。

**对话**

- 流式与非流式；图片输入（OpenAI 格式的 `image_url`，data URL）。
- 流式输出的增量是**正确的增量**：上游改写已经输出的文字（比如引用标注补全、整段替换）时，只发变化的部分，不会把整段重发一遍。
- 调用工具（Python、联网搜索等）的代码和输出不会混进正文，单独作为 `tool` 事件给出；回答到一半又开始思考时给出 `thinking` 事件。
- 正文里的引用、链接标注整理成可读的文字（链接变成 Markdown 链接）。
- 网页版的正常会话：会话留在账号里，带 `conversation_id` 接着问；也可以用临时会话（不留记录）。
- 按会话读回：接回被打断的回答（`done / pending / none`）、每条回答的配图（AsyncImage）和引用来源（Cite）、每一轮的思考步骤（思考摘要、开场白、联网搜索的网站、Python 代码 / 输出 / 图片）。
- 删除会话（和网页上删除一样）。
- 文件：上传给某个账号、按 file_id 下载；回答配图（images.openai.com）和网站图标经服务端出口代取。

**管理后台**

- 用管理密钥登录；账号的添加、检测、续期、停用、指定出口；调用密钥的新建（只显示一次）、停用、删除；代理的管理和测试。
- 调用记录（按结果、接口、密钥、账号筛选）和用量统计（按天、按密钥、按账号、按模型、失败原因）。

## 快速开始

### 用 Docker Compose（推荐）

```bash
git clone https://github.com/Garmin-Lee/chatgpt-reverse-api.git
cd chatgpt-reverse-api
cp .env.example .env        # 按需修改，见“配置”
docker compose up -d --build
```

服务默认只监听本机的 `127.0.0.1:8080`。打开 <http://127.0.0.1:8080/admin/> 进入管理后台。

没有在 `.env` 里设置 `CRA_ADMIN_KEY` 时，第一次启动会生成一个管理密钥，保存在数据卷里：

```bash
docker compose exec cra cat /data/admin_key.txt
```

登录后台后：添加账号 → 新建调用密钥 → 就可以调用接口了。

先检查服务和实际模型。下面命令使用已保存在环境变量 `CRA_API_KEY` 中的**调用密钥**，无需填入管理密钥。

```bash
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS -H "Authorization: Bearer $CRA_API_KEY" http://127.0.0.1:8080/v1/models/default
```

> 容器里的 `127.0.0.1` 指的是容器自己。代理跑在宿主机上时，把代理地址写成 `http://host.docker.internal:端口`（`docker-compose.yml` 里已经配了 `host.docker.internal`），并确认代理监听的不只是 127.0.0.1；或者把 `network_mode` 改成 `host`。

### 直接用 Python

需要 Python 3.11 或更高版本。

```bash
git clone https://github.com/Garmin-Lee/chatgpt-reverse-api.git
cd chatgpt-reverse-api
python -m venv .venv
. .venv/bin/activate              # Windows：.venv\Scripts\activate
pip install .
CRA_HOST=127.0.0.1 CRA_PORT=8080 cra      # 或 python -m cra
```

数据默认写在当前目录的 `data/` 下（`CRA_DATA_DIR` 可改）。

### 试一下

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-cra-你的调用密钥" \
  -H "Content-Type: application/json" \
  -d '{"model": "auto", "stream": true, "messages": [{"role": "user", "content": "你好"}]}'
```

用 OpenAI 的 Python SDK：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="sk-cra-你的调用密钥")
reply = client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "你好"}])
print(reply.choices[0].message.content)
```

## 添加账号

在管理后台“账号”页点“添加账号”。三种方式：

1. **粘贴 session JSON（推荐）**：浏览器登录 chatgpt.com 后打开 <https://chatgpt.com/api/auth/session>，复制整页内容贴进来。里面有 access token；如果有 session token，令牌过期前会自动续期。
2. **粘贴令牌**：只有 access token 也能用，但过期（一般十天左右）后不能自动续期，需要重新添加；有 refresh token 的话贴 refresh token，加入时会先换一次 access token，之后自动续期。也支持 Codex 的 `auth.json`。
3. **OAuth 登录**：后台生成授权链接，在你自己的浏览器里登录要添加的账号；登录后浏览器会跳到一个回调地址（页面打不开没关系），把地址栏里的整段地址贴回后台，后台换取令牌（带 refresh token，能自动续期）。

同一个邮箱重复添加时更新原来的账号，不会多出一个。添加后点“检测”可以看令牌是否有效、套餐和默认模型。

## 配置

全部通过环境变量（前缀 `CRA_`）配置，Docker 部署时写在 `.env` 里。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CRA_HOST` | `0.0.0.0` | 监听地址 |
| `CRA_PORT` | `8080` | 监听端口 |
| `CRA_DATA_DIR` | `data` | 数据目录（SQLite 数据库、自动生成的管理密钥）；Docker 镜像里是 `/data` |
| `CRA_ADMIN_KEY` | 自动生成 | 管理后台的登录密钥。不设置时生成一个保存在数据目录的 `admin_key.txt` |
| `CRA_API_KEYS` | 空 | 额外的调用密钥，逗号分隔（也可以在后台新建，后台建的只存哈希） |
| `CRA_PROXY` | 空 | 默认出口代理，如 `http://127.0.0.1:7890`、`socks5h://user:pass@host:1080`。后台里设置的默认出口优先 |
| `CRA_IMPERSONATE` | `chrome146` | 模拟的浏览器指纹（curl_cffi 支持的名字） |
| `CRA_TIMEZONE` | `Asia/Shanghai` | 发给网页版的时区，也是后台按天统计用的时区 |
| `CRA_REFRESH_INTERVAL` | `600` | 后台检查令牌、清理过期记录的间隔（秒，最少 60） |
| `CRA_MAX_UPLOAD_MB` | `20` | 上传文件、图片的大小上限（MB） |
| `CRA_TRUST_PROXY_HEADERS` | `0` | 放在反向代理后面时设为 `1`，按 `X-Forwarded-For` 记录客户端 IP、识别 HTTPS |
| `CRA_ALLOW_REMOTE_IMAGES` | `0` | 设为 `1` 时 `/v1/chat/completions` 的 `image_url` 也接受 http(s) 网址（服务端去下载；默认只收 data URL） |
| `CRA_CALL_RETENTION_DAYS` | `30` | 调用记录保留天数 |
| `CRA_LOG_LEVEL` | `info` | 日志级别 |

## 反向代理

要从外网访问时，放在 Nginx 之类的反向代理后面，加上 HTTPS。流式回答可能持续好几分钟，**要关掉缓冲、放长超时**：

```nginx
server {
    listen 443 ssl;
    server_name api.example.com;
    # ssl_certificate / ssl_certificate_key ...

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

同时设置 `CRA_TRUST_PROXY_HEADERS=1`。管理后台建议只在内网或加了额外访问限制（IP 白名单、Basic Auth）的地址上开放。

## 接口说明

### 认证

除了 `/healthz` 和管理后台，所有接口都要带调用密钥：

```
Authorization: Bearer sk-cra-xxxxxxxx
```

（也可以放在 `X-API-Key` 请求头里。）

出错时统一返回：

```json
{"error": {"code": "no_account", "message": "没有可用的账号", "type": "no_account"}}
```

常见的 `code`：`missing_key` / `invalid_key`（401）、`bad_request` 等参数错误（400）、`no_account`（503，没有可用账号）、`account_unavailable`（409，指定的账号停用或失效）、`rate_limited`（429，带 `retry_after` 秒数）、`challenge`（403，被 Cloudflare 拦截，检查出口）、`gone`（410，会话或文件已经不在）、`network` / `upstream`（502）、`timeout`（504）。

### OpenAI 兼容接口

#### `POST /v1/chat/completions`

和 OpenAI 的接口一样，另外认这几个字段：

| 字段 | 说明 |
| --- | --- |
| `model` | 网页版的模型名，`auto` 表示用账号的默认模型。可用的名字见 `/v1/models` |
| `stream` | 流式（SSE）；`stream_options.include_usage` 为 true 时最后多一个带 `usage` 的块 |
| `store` | 默认 `false`：用临时会话，不留在账号的聊天记录里。设为 `true` 用正常会话 |
| `reasoning_effort` / `reasoning.effort` | 可选档位见模型列表的 `thinking_efforts`。轻度为 `min`，标准为 `standard`，深度为 `extended`，兼容 `high` 和 `xhigh` |
| `include_reasoning` | 为 true 时把网页版的思考摘要放在 `reasoning_content`（流式在 delta 里） |

- `messages` 里的 `system` / `developer` / `user` / `assistant` 原样转给网页版；`tool` 消息会作为用户消息转过去（网页版不支持外部函数调用）。
- 图片用 `{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}`，会先上传到这次选中的账号再发送。
- 每次请求都把 `messages` 整段发给网页版（和普通的 OpenAI 接口一样，不靠服务端记上下文）。要用网页版自己的会话上下文，用下面的原生接口。
- `usage` 里的 token 数是估算的（按字符数）。
- 流式时，上游改写已经发出的文字，OpenAI 的格式没法“撤回”，只会补发新出现的部分；需要精确同步的场景请用原生接口（带 `back` 字段）。

#### `GET /v1/models`

总览中的快捷滑杆组合了账号返回的最新版本可用预设和已验证的 Astra 档位。这个组合由本项目生成，顺序可能与不同账号的网页界面有差异。点击模型名称可单独选择其他模型，闪电切回快捷选择，复位按钮恢复已保存的设置。拖动后点保存才会生效。

| 字段 | 含义 |
| --- | --- |
| `presets` | 上游已启用版本提供的可用预设，包含版本、顺序、显示名和档位 |
| `thinking_efforts` | 模型目录的档位及已核实的补充档位 |
| `effort_labels` | 显示名称。GPT-6.3 Astra 的轻度为 `min`，最高为 `max` |

上游有时仅返回后台生成通知。普通会话会按原提问编号等待结果，临时会话若无法回读则会返回错误。服务不会为了取回答案擅自把临时会话改为保留历史。

汇总可用账号的模型和档位。管理后台总览可以保存默认模型和档位，两个对话接口省略模型或传 `default` 即使用该设置。显式传 `auto` 由上游选择。用 `GET /v1/models/default` 查询当前默认值。

请求 `gpt-6.3-astra-wm` 时，收到明确的模型额度耗尽错误会记住该账号的恢复时间（缺省 15 分钟）。新会话优先使用还有额度的账号，全部可用账号额度耗尽后改用 `gpt-6-2-instant`。绑定账号的会话和附件只在原账号使用，其他账号还有额度时返回原账号限额错误。已开始输出的请求不重放。

管理后台「账号」按账号读取 5 小时、每周等实际用量窗口、重置时间、余额和 Astra 可用状态。数据在内存缓存 60 秒，支持逐行刷新。上游没有返回的额度不推算。Astra 调度优先参考模型可用状态，通用窗口用量不直接当成模型限额。两个对话接口可指定 `fallback_model: "gpt-6.2-sol-wm"` 改用 Sol 兜底，查询默认模型时可传同名查询参数。

### 原生接口

原生接口面向自己写的程序：使用网页版的**正常会话**（默认留在账号里），会话和文件都属于某一个账号，所以返回里会带 `account`，接着问、取文件、读会话时要带回来。

#### `POST /api/chat`：发一句话（SSE）

请求体：

```json
{
  "text": "这道题怎么做？",
  "files": [{"file_id": "file-xxxx", "name": "a.png", "mime": "image/png", "size": 1234, "width": 800, "height": 600}],
  "conversation_id": "",
  "parent_message_id": "",
  "account": "",
  "model": "auto",
  "temporary": false,
  "effort": "",
  "reasoning": false
}
```

| 字段 | 说明 |
| --- | --- |
| `text` | 这一句的文字 |
| `files` | 先用 `/api/files` 上传得到的文件信息（原样放进来；图片带上宽高才会按图片发送） |
| `conversation_id` | 接着问时带上；新会话不带 |
| `parent_message_id` | 接在哪条消息后面；不带时用会话当前的最后一条 |
| `account` | 会话 / 文件所在的账号。带了 `conversation_id` 或 `files` 时必填；新会话不带则自动挑一个 |
| `temporary` | `true` 用临时会话 |
| `effort` | 传该模型支持的思考档位，如 `min`、`standard` 或 `extended` |
| `reasoning` | `true` 时推送思考摘要（`reasoning` 事件） |

返回 `text/event-stream`，事件依次可能有：

| 事件 | data | 说明 |
| --- | --- | --- |
| `conversation` | `{"conversation_id", "account"}` | 拿到会话编号和所在账号。开始回答前换了账号重试时会再来一次，以最后一次为准 |
| `text` | `{"delta", "back"}` | 正文：**先删掉末尾 `back` 个字，再接上 `delta`**。只往后长时 `back` 为 0 |
| `reasoning` | `{"delta", "back"}` | 思考摘要的文字，拼法同上 |
| `tool` | `{"name", "message_id"}` | 调用了一次工具（代码和输出不进正文） |
| `thinking` | `{"after_text"}` | 开始思考；`after_text` 为 true 表示回答到一半又开始思考 |
| `title` | `{"title"}` | 会话标题 |
| `done` | `{"conversation_id", "message_id", "account", "title", "end_turn", "tool_calls"}` | 结束。`message_id` 是下一句的 parent；`end_turn` 为 false 表示上游提前结束了 |
| `error` | `{"code", "message", "conversation_id", "account"}` | 出错（已经输出了一部分时，会话编号仍然有效，可以用 `turn` 接口接回） |

长时间没有新内容时会发 `: keep-alive` 注释行保活。开始输出之前就出错（没有账号、令牌失效等），直接返回 HTTP 错误而不是 SSE。

拼正文的写法（JavaScript）：

```js
if (event === "text") {
  const { delta, back } = JSON.parse(data);
  text = (back ? text.slice(0, -back) : text) + delta;
}
```

#### `GET /api/conversations/{id}/turn`：接回一轮回答

参数：`account`（必填）、`after`（提问前会话停在的那条消息，也就是上一轮 `done` 里的 `message_id`；新会话不传）、`since`（可选，Unix 秒，`after` 找不到时取这个时间之后的最后一句提问）。

```json
{"state": "done", "text": "……", "tool_calls": 1, "message_id": "……", "title": "……",
 "steps": {"seconds": 12, "reasoning": [...], "visible": [...]}}
```

`state`：`done` 答完了；`pending` 还在答（`text` 是目前的部分）；`none` 还没看到这一轮的提问。适合连接中断、服务重启之后把回答取回来。

#### `GET /api/conversations/{id}/extras`：配图、引用、步骤

参数：`account`（必填）、`steps=1`（同时返回每一轮的思考和工具步骤）。返回当前这一支上有配图、引用或步骤的回答：

```json
{
  "conversation_id": "…", "title": "…", "current_node": "…",
  "messages": [{
    "message_id": "…",
    "head": "回答开头 60 个字（去掉空白）",
    "images": [{"status": "resolved", "items": [{"thumb": "https://images.openai.com/…", "full": "…", "width": 640, "height": 480, "title": "…", "page": "…"}]}],
    "citations": {"turn0search3": {"url": "…", "title": "…", "site": "…"}},
    "steps": {"seconds": 24, "reasoning": [{"type": "thought", "title": "…", "text": "…"}], "visible": [{"type": "python", "code": "…", "output": "…", "images": [{"file_id": "file_…", "width": 800, "height": 600}], "failed": false}]}
  }]
}
```

- `images`：回答里每个 `<AsyncImage/>` 一项，按出现顺序；回答写完后上游才去搜图，`status` 可能先是 `pending`，过一会再取。
- `citations`：正文里 `<Cite refs={[…]}/>` 用到的来源。
- `steps.reasoning`：思考过程中的步骤（`preamble` 开场白、`thought` 思考摘要、`search` 联网搜索 `{count, sources}`、`python` 代码 / 输出 / 图片）；`steps.visible`：思考完以后看得见的 Python（网页版上的“已分析”）。图片用 `/api/files/{file_id}` 取。

#### `DELETE /api/conversations/{id}?account=…`

删除会话（和网页上删除一样，设为不可见）。

#### `POST /api/files`：上传文件

两种传法：

- JSON：`{"data": "<base64>", "name": "a.png", "mime": "image/png", "account": ""}`
- 直接传文件：请求体就是文件内容，`Content-Type` 写文件类型，文件名和账号放在查询参数 `?name=a.png&account=acc_…`

不指定账号时自动挑一个。返回 `{"file_id", "name", "mime", "size", "width", "height", "account"}`，发消息时把它原样放进 `files`，并带上同一个 `account`。

#### `GET /api/files/{file_id}?account=…&conversation_id=…`

下载文件（包括思考步骤里 Python 生成的图片）。`conversation_id` 可选，对话里的附件找不到时会用它再试一次。

#### `GET /api/assets/image?url=…`、`GET /api/assets/favicon?domain=…`

经服务端出口代取回答配图（只接受 `https://images.openai.com/` 的地址）和网站图标，方便前端直接显示。

#### `GET /api/accounts`

现在可用的账号（`id`、`label`、`plan`，不含令牌），想指定账号时用。

#### `GET /healthz`

不需要密钥，返回 `{"ok": true, "version": "…", "usable_accounts": 1}`。

## 管理后台

地址是 `/admin/`，用管理密钥登录（登录状态保存在 HttpOnly Cookie 里，12 小时有效；连续输错 10 次锁 10 分钟）。

- **总览**：可用账号数、今天的调用次数 / 成功率 / 平均首字时间、最近 14 天的调用、最近的失败。
- **账号**：添加（粘贴凭证或 OAuth）、检测、手动续期、编辑名字和出口、停用、清除冷却状态、删除。令牌不会回显到页面上。
- **调用密钥**：新建（密钥只显示这一次，库里只存哈希）、改名、停用、删除，看每个密钥的调用次数和最近使用时间。
- **代理**：默认出口、代理列表、测试能否连上 chatgpt.com 和出口地区。代理地址里的密码在页面上打码显示。
- **调用记录**：每次调用一条（时间、接口、模型、密钥、账号、结果、首字时间、总用时、输出字数），可筛选。
- **用量**：按天、按密钥、按账号、按模型、失败原因统计。

## 数据与安全

- 所有数据在数据目录的 `cra.db`（SQLite）里。**账号令牌是明文保存的**：数据目录只应让运行服务的用户读取，不要提交到任何地方，备份时注意保管。
- 调用密钥只保存哈希；管理密钥只在你设置的环境变量或 `admin_key.txt` 里。
- 日志里不打印令牌和密钥。
- 管理后台的修改请求要求带专用请求头，并且 Cookie 是 `SameSite=Strict`，防跨站请求；页面有严格的内容安全策略（CSP）。
- 不要把服务（尤其是管理后台）不加保护地暴露在公网上。

## 开发

```bash
pip install -e ".[dev]"
pytest
```

测试不连 ChatGPT：用模拟的网页版事件流和会话文档，覆盖协议解析、增量拼接（包括上游改写文字时的回退）、工具和思考事件、会话读回、工作量证明、接口的认证和各个端点。

代码结构：

```
cra/
  protocol/   纯解析，不联网：SSE、补丁还原消息、回答拼装、会话文档、工作量证明、turnstile、凭证
  upstream/   访问 chatgpt.com：浏览器会话、sentinel、对话流、文件、令牌续期、OAuth
  pool.py     账号池：挑账号、续期、冷却、每个账号的出口
  service.py  一次对话的调度（换账号、重试），OpenAI 接口和原生接口共用
  store.py    SQLite：账号、密钥、代理、设置、调用记录
  web/        HTTP 接口（OpenAI 兼容、原生、管理后台）
  console/    管理后台页面（原生 JavaScript，无构建步骤）
```

## 许可证

[MIT](LICENSE)
