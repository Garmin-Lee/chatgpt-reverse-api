# chatgpt-reverse-api

[![自动测试](https://github.com/Garmin-Lee/chatgpt-reverse-api/actions/workflows/ci.yml/badge.svg)](https://github.com/Garmin-Lee/chatgpt-reverse-api/actions/workflows/ci.yml)
[![最新版本](https://img.shields.io/github/v/release/Garmin-Lee/chatgpt-reverse-api)](https://github.com/Garmin-Lee/chatgpt-reverse-api/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab)](pyproject.toml)
[![MIT](https://img.shields.io/badge/license-MIT-555)](LICENSE)

[快速开始](#快速开始) · [接口说明](#接口说明) · [更新日志](CHANGELOG.md) · [参与开发](CONTRIBUTING.md) · [安全报告](SECURITY.md)

ChatGPT 网页版（chatgpt.com）的非官方接口服务。用你自己的 ChatGPT 账号，对外提供：

- **OpenAI 兼容接口**：`/v1/chat/completions`、`/v1/models`，现成的 OpenAI SDK 和各类客户端直接能用；
- **Responses 接口**：照 OpenAI 的 Responses API（`/v1/responses`、`/v1/conversations`、`/v1/files`、`/v1/containers`）做的，用网页版的“正常会话”：能接着问、取回和接回回答、后台模式；思考摘要、联网搜索和来源、代码解释器、生成图片都是标准的输出项；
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
- 调用工具（Python、联网搜索、生成图片等）的代码和输出不会混进正文：在 Responses 接口里是单独的输出项（`code_interpreter_call`、`web_search_call`、`image_generation_call`），思考摘要是 `reasoning`。
- 正文里的引用、链接标注整理成可读的文字（链接变成 Markdown 链接）；联网来源是 `url_citation` 标注。
- 网页版的正常会话：会话留在账号里，用 `previous_response_id` 或 `conversation` 接着问；也可以用临时会话（不留记录）。
- 回答存下来以后能取回；连接断过、服务重启过的回答，取的时候去网页版读回来。也能列出整段会话的内容（包括不是经过这个接口建的会话）、删除会话。
- 文件：上传给某个账号、按 file_id 下载；代码解释器生成的文件按容器文件下载；回答配图（images.openai.com）和网站图标经服务端出口代取。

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

# Responses 接口（网页版的正常会话，能接着问）
first = client.responses.create(model="auto", input="记住：暗号是 42")
second = client.responses.create(model="auto", input="暗号是多少？", previous_response_id=first.id)
print(second.output_text)
```

## 添加账号

在管理后台“账号”页点“添加账号”。三种方式：

1. **粘贴 session JSON（推荐）**：浏览器登录 chatgpt.com 后打开 <https://chatgpt.com/api/auth/session>，复制整页内容贴进来。里面有 access token；如果有 session token，令牌过期前会自动续期。
2. **粘贴令牌**：只有 access token 也能用，但过期（一般十天左右）后不能自动续期，需要重新添加；有 refresh token 的话贴 refresh token，加入时会先换一次 access token，之后自动续期。也支持 Codex 的 `auth.json`。
3. **OAuth 登录**：后台生成授权链接，在你自己的浏览器里登录要添加的账号；登录后浏览器会跳到一个回调地址（页面打不开没关系），把地址栏里的整段地址贴回后台，后台换取令牌（带 refresh token，能自动续期）。

令牌失效（比如 refresh token 续期报 401）或过期以后，不用删掉重加：在账号那一行点“重新登录”，用上面任意一种方式给它换一套新的令牌，账号编号、名字、出口和名下的会话都不变。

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
| `model` | 网页版的模型名，或者 `/v1/models` 里选择器一项的 `id`。`auto` 是网页的“默认 · 即时”，由上游自己挑。写的是选择器一项并带了档位时，用这一项滑杆上那一档的模型（比如 `gpt-6-2-instant` + `high` 发出去是 `gpt-6-2-thinking-wm` 的“高”） |
| `stream` | 流式（SSE）；`stream_options.include_usage` 为 true 时最后多一个带 `usage` 的块 |
| `store` | 默认 `false`：用临时会话，不留在账号的聊天记录里。设为 `true` 用正常会话 |
| `reasoning_effort` / `reasoning.effort` | 网页版的 5 档：`min`（轻度）、`standard`（中）、`extended`（高）、`xhigh`（极高）、`max`（最高）。OpenAI 的写法也认：`minimal` / `low` → 轻度，`medium` → 中，`high` → 高。模型没有这一档时用它有的、不超过这一档的最高一档（旧模型只有中、高） |
| `service_tier` | `fast`（或 OpenAI 的 `priority`）是网页滑杆上的闪电“快速”（用量更高），只在这一档支持时才用；其余按标准速度 |
| `include_reasoning` | 为 true 时把网页版的思考摘要放在 `reasoning_content`（流式在 delta 里） |

- `messages` 里的 `system` / `developer` / `user` / `assistant` 原样转给网页版；`tool` 消息会作为用户消息转过去（网页版不支持外部函数调用）。
- 图片用 `{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}`，会先上传到这次选中的账号再发送。
- 每次请求都把 `messages` 整段发给网页版（和普通的 OpenAI 接口一样，不靠服务端记上下文）。要用网页版自己的会话上下文，用下面的 Responses 接口。
- `usage` 里的 token 数是估算的（按字符数）。
- 流式时，上游改写已经发出的文字，OpenAI 的格式没法“撤回”，只会补发新出现的部分；需要精确同步的场景请用 Responses 接口（带 `chatgpt.back`）。

#### `GET /v1/models`

和网页版的模型选择器一样。网页的选择器只读一份目录（`/backend-api/models?…&merged=true`，新、旧模型合在一起），这里也只读这一份，`data` 的每一项就是选择器里的一项，顺序和网页一样：

| 字段 | 含义 |
| --- | --- |
| `data[].id` | 这一项的编号：“默认”是 `auto`；只有一个模型的是这个模型；“即时 + 思考”那种（GPT-6.2 Sol、GPT-6）是即时那个模型 |
| `data[].range` | `true` 是“默认”：几个模型混在一条滑杆上（6.2 Sol 的即时 / 中 / 高、6.3 Astra 的轻度 / 中） |
| `data[].legacy` | `false` 是选择器主列表，`true` 是“旧版模型”里的 |
| `data[].retires` | 将要下线的日期（如 `2026-12-23`），没有就是 `null` |
| `data[].options` | 这一项的滑杆，按顺序的 `{model, effort, label, caption, tiers}`：用哪个模型、哪个档位、滑杆上的名字、滑杆上方写的模型名、除标准外还能选的速度（`[{id: "fast", name: "快速", description: "用量更高"}]`，网页上的闪电）。比如 GPT-6.2 Sol 是即时（`gpt-6-2-instant`）、中 / 高 / 极高（`gpt-6-2-thinking-wm`） |
| `data[].thinking_efforts`、`effort_labels` | 这一项滑杆上的档位和名字 |
| `slider` | “默认”那一项的滑杆（同它的 `options`） |
| `default` | 账号的默认模型 |

管理后台总览的“默认模型”和网页的选择器一样：选了“默认”时上面一行是“模型名 档位 ›”；选了别的模型时是档位和模型名，右上角“重置为默认”回到默认 · 6.2 即时；这一档能选“快速”时左上角有闪电。点模型名打开“选择模型”（默认、主列表、旧版模型子菜单），点保存才生效。

上游有时仅返回后台生成通知。普通会话会按原提问编号等待结果，临时会话若无法回读则会返回错误。服务不会为了取回答案擅自把临时会话改为保留历史。

汇总可用账号的模型和档位。管理后台总览可以保存默认模型和档位，对话接口省略模型或传 `default` 即使用该设置。显式传 `auto` 由上游选择。用 `GET /v1/models/default` 查询当前默认值。

**每个账号可以有自己的默认模型**（套餐不同，能选的模型不同）：管理后台「账号」→ 编辑 →“默认模型”选“单独设置”，选择器里是这个账号自己的目录。请求省略模型或传 `default` 时，分到哪个账号就用哪个账号的设置；没单独设的账号用总览里的默认模型，这个模型不在它的套餐里时改用它自己目录里的默认模型。请求里写了模型的照请求来，不看账号的设置；省略模型但写了 `reasoning.effort` / `service_tier` 时，这一次用请求里的档位和速度。`GET /v1/models/default` 返回的是总览里的那个默认值。

**只有“思考”开关的套餐**（Go、免费：网页输入框上没有滑杆，只有一个“思考”开关）：这一项的 `options` 是两档，“即时”和“思考”（`think: true`，用的是另一个模型，没有档位可选）。账号的默认模型选“思考”就是一直开着；请求里对这一项带了档位（不是最低档）也是开思考。

请求 `gpt-6.3-astra-wm` 时，收到明确的模型额度耗尽错误会记住该账号的恢复时间（缺省 15 分钟）。新会话优先使用还有额度的账号，全部可用账号额度耗尽后改用 `gpt-6-2-instant`。绑定账号的会话和附件只在原账号使用，其他账号还有额度时返回原账号限额错误。已开始输出的请求不重放。

管理后台「账号」按账号读取 5 小时、每周等实际用量窗口、重置时间、余额和 Astra 可用状态。数据在内存缓存 60 秒，支持逐行刷新。上游没有返回的额度不推算。Astra 调度优先参考模型可用状态，通用窗口用量不直接当成模型限额。对话接口可指定 `fallback_model: "gpt-6.2-sol-wm"`（Responses 接口写在 `chatgpt.fallback_model`）改用 Sol 兜底，查询默认模型时可传同名查询参数。

### Responses 接口

照 OpenAI 的 [Responses API](https://platform.openai.com/docs/api-reference/responses) 做的：路径、请求、返回和流式事件都是官方的格式，官方 SDK（`client.responses.create`、`client.responses.stream`、`client.conversations`、`client.files`）直接能用。背后是网页版的会话，所以和官方接口有这些不同：

- `store` 默认 `true`：用网页版的**正常会话**（留在账号的聊天记录里，网页上看得到）。`store: false` 用临时会话，不留记录、不能接着问、取不回来。
- 模型、思考档位、联网搜索、代码解释器、生成图片都由网页版决定；`tools` 里的 `web_search`、`code_interpreter`、`image_generation` 等内置工具会被接受但不起作用。**不支持自定义函数工具**（`function`、`custom`、`mcp` 等返回 400）：网页版不能调用你这边的函数。
- `temperature`、`max_output_tokens`、`text.format` 等只是原样写回，不影响回答。`usage` 里的 token 数是估算的（按字符数）。
- 网页版独有、官方格式里没有位置的信息放在各处的 **`chatgpt` 字段**里（官方 SDK 会原样保留在 `model_extra` 里），见下文。

#### `POST /v1/responses`

```bash
curl http://127.0.0.1:8080/v1/responses \
  -H "Authorization: Bearer sk-cra-你的调用密钥" -H "Content-Type: application/json" \
  -d '{"model": "auto", "input": "你好", "stream": true, "reasoning": {"summary": "auto"}}'
```

| 字段 | 说明 |
| --- | --- |
| `input` | 字符串，或消息数组：内容可以是 `input_text`、`input_image`（`file_id`，或 `image_url` 写 data URL）、`input_file`（`file_id` / `file_data` / `file_url`）。`function_call_output` 作为用户消息转过去。`input_image` / `input_file` 用的不是经过这个接口传的文件时，可以带 `chatgpt: {mime, width, height, size, name}`，服务就不用为了量尺寸再下载一次 |
| `instructions` | 作为 system 消息放在这一次最前面（接着问时不会自动带上上一次的） |
| `model`、`reasoning.effort` | 同 `/v1/chat/completions`：不传或传 `default` 用后台设置，`auto` 由上游选择；档位见上面 `reasoning_effort` 一行 |
| `previous_response_id` | 接在那个回答后面问（同一段网页版会话、同一个账号） |
| `conversation` | 接在会话当前的最后一条后面问；可以是 `POST /v1/conversations` 建的 `conv_…`，也可以直接写网页版的会话编号 |
| `stream` / `background` | 流式；后台模式立即返回（`status: queued`），之后用 `GET /v1/responses/{id}` 取，或者加 `stream=true&starting_after=n` 接着看事件。后台模式要 `store: true` |
| `metadata` | 原样存下、返回 |
| `chatgpt` | 扩展：`account`（指定账号）、`conversation_id` + `parent_message_id`（接着问不是经过这个接口建的网页版会话，要同时写 `account`）、`regenerate: true`（重新回答：`previous_response_id` 或 `parent_message_id` 指要重答的那个回答，接在它的提问前面重新问）、`fallback_model` |

**输出项**（`output`，和流式时的编号一样，编号 = 前缀 + 网页版消息编号）：

| 网页版 | 输出项 | `chatgpt` 扩展 |
| --- | --- | --- |
| 思考摘要 | `reasoning`，每段一条 `summary_text`：`**标题**\n\n内容` | `duration_seconds`（“思考了 n 秒”） |
| 思考前的开场白 | `message`，`phase: "commentary"` | |
| 回答正文 | `message`，`phase: "final_answer"`；联网来源是 `url_citation` 标注（范围是正文里的 `<Cite …/>` 标签），代码解释器生成的文件链接是 `container_file_citation` 标注 | 标注里的 `ref`、`site`、`date`；消息上的 `async_images`（回答写完以后才搜到的配图） |
| Python / container.exec | `code_interpreter_call`：`code`、`outputs`（`logs`、`image`） | `reasoning`（是不是思考过程中调用的）、`images`（图片的文件编号）、`failed` |
| 联网搜索 | `web_search_call`：`action.query` / `sources`、`results` | `count`（搜了几个网站）、`sources`（带站点名）、`reasoning` |
| 生成图片 | `image_generation_call`（`result` 为空，图片用文件编号取） | `images`、`title` |
| 别的工具 | `chatgpt_tool_call`：`name`（官方格式里没有对应的类型） | |

回答本身的 `chatgpt` 扩展：`account`、`conversation_id`、`question_id`（这一问在网页版上的编号）、`parent_message_id`（接在哪条消息后面）、`message_id`（回答最后一条消息）、`title`（会话标题）、`end_turn`、`tool_calls`、`thinking_seconds`。

**流式事件**是官方的那一套：`response.created` → `response.in_progress` → 每个输出项的 `response.output_item.added` / 内容事件 / `response.output_item.done` → `response.completed`（出错是 `response.failed`），都带 `sequence_number`。长时间没有新内容时发 `: keep-alive` 注释行。开始输出之前就出错（没有账号、令牌失效、会话不在了等），直接返回 HTTP 错误而不是事件流。

网页版偶尔会改写已经发出的文字（比如引用标注补全）。事件只能往后加，所以那一条 `response.output_text.delta` 会带 `chatgpt.back`：**先删掉末尾 `back` 个字，再接上 `delta`**；`response.output_text.done` 和最后的 `response.completed` 里的全文总是对的。

调用方断开时：`store: true` 的回答在服务里照样收完、存下（网页版那边本来也会答完）；`store: false` 的就停了。

#### `GET /v1/responses/{id}`

取回回答。还没答完的、出了错的、一小时内答完的，会去网页版读一次会话（同一个回答最多 5 秒一次），**以网页版上存下的为准**：正文、来源、代码输出、配图常常是答完以后才补全的；连接断过、服务重启过的回答也能这样接回来（网页版答完了，状态会从 `in_progress` 或 `failed` 变成 `completed`）。加 `stream=true&starting_after=n` 返回第 n 个事件以后的事件。

其余：`POST /v1/responses/{id}/cancel`（取消还在跑的）、`DELETE /v1/responses/{id}`（只删服务里的记录）、`GET /v1/responses/{id}/input_items`、`POST /v1/responses/input_tokens`（估算）。回答记录保存 30 天，只有建它的调用密钥能看到。

### 会话

- `POST /v1/conversations`：新建（`metadata`、可选的初始 `items`，第一次提问时一起发出去），返回 `conv_…`。第一次用它提问时才在网页版上建会话。
- `GET` / `POST`（改 `metadata`）/ `DELETE /v1/conversations/{id}`：删除时网页版上的会话也删掉（和网页上删除一样，设为不可见）。
- `GET /v1/conversations/{id}/items`：会话当前这一支的内容，用户的提问是 `role: user` 的 `message`（文字和图片的文件编号），回答部分同上面的输出项。支持 `limit`、`order`（默认 `desc`）、`after`。
- `GET /v1/conversations/{id}/items/{item_id}`。网页版不能只往会话里加内容、也不能删某一条，这两个接口返回 400。

`{id}` 也可以直接写网页版的会话编号（不是经过这个接口建的）：服务会确认它在哪个账号上并记下来；可以用查询参数 `account` 指明，不指明就挨个账号试。

### 文件

- `POST /v1/files`：`multipart/form-data`，字段 `file`、`purpose`。传到一个账号上（可用查询参数 `account` 指定），返回官方的文件对象，`chatgpt` 里有 `account`、`mime`、`width`、`height`。发消息时用 `{"type": "input_image", "file_id": "…"}`。
- `GET /v1/files`、`GET /v1/files/{id}`、`GET /v1/files/{id}/content`（包括代码解释器画的图、生成的图片）、`DELETE /v1/files/{id}`（只删服务里的记录，网页版没有删除上传文件的接口）。
- 不是经过这个接口传的文件也能用：发消息时服务用选中的账号把它取回来量一下大小宽高（不重新上传）；取内容时可以用 `account` 指明账号。

### 代码解释器生成的文件

回答里 `sandbox:/mnt/data/…` 的下载链接，对应官方的容器文件：容器编号是 `cntr_` + 网页版会话编号，文件编号见 `container_file_citation` 标注（`cfile_` + 路径的 base64url）。

- `GET /v1/containers/{id}`、`GET /v1/containers/{id}/files`（会话里出现过的文件）、`GET /v1/containers/{id}/files/{file_id}`
- `GET /v1/containers/{id}/files/{file_id}/content`：下载，带 `Content-Disposition` 文件名。可选 `message_id`（写着这个链接的回答），不传就在会话里找。网页版上的文件过一段时间会被清掉，取不到时返回 410。

### 其他

#### `GET /api/assets/image?url=…`、`GET /api/assets/favicon?domain=…`

经服务端出口代取回答配图（只接受 `https://images.openai.com/` 的地址）和网站图标，方便前端直接显示。

#### `GET /api/accounts`

现在可用的账号（`id`、`label`、`plan`，不含令牌），想指定账号时用。

#### `GET /healthz`

不需要密钥，返回 `{"ok": true, "version": "…", "usable_accounts": 1}`。

## 管理后台

地址是 `/admin/`，用管理密钥登录（登录状态保存在 HttpOnly Cookie 里，12 小时有效；连续输错 10 次锁 10 分钟）。

- **总览**：可用账号数、今天的调用次数 / 成功率 / 平均首字时间、最近 14 天的调用、最近的失败。
- **账号**：添加（粘贴凭证或 OAuth）、检测、手动续期、重新登录（令牌失效后换一套新的，账号和名下的会话不变）、编辑名字和出口、停用、清除冷却状态、删除。令牌不会回显到页面上。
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

测试不连 ChatGPT：用模拟的网页版事件流和会话文档，覆盖协议解析、增量拼接（包括上游改写文字时的回退）、输出项和流式事件、会话读回、工作量证明、接口的认证和各个端点；Responses 接口还用官方 openai SDK 实际调一遍。

代码结构：

```
cra/
  protocol/   纯解析，不联网：SSE、补丁还原消息、回答拼装、Responses 输出项、会话文档、工作量证明、turnstile、凭证
  upstream/   访问 chatgpt.com：浏览器会话、sentinel、对话流、文件、令牌续期、OAuth
  pool.py     账号池：挑账号、续期、冷却、每个账号的出口
  service.py  一次对话的调度（换账号、重试），两种对话接口共用
  responses.py  Responses 接口的回答任务：流式事件、存下来、取回时读回网页版
  store.py    SQLite：账号、密钥、代理、设置、调用记录、回答 / 会话 / 文件在哪个账号上
  web/        HTTP 接口（OpenAI 兼容、Responses、配图转取、管理后台）
  console/    管理后台页面（原生 JavaScript，无构建步骤）
```

## 许可证

[MIT](LICENSE)
