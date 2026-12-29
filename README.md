<div align="center">

# chatgpt-reverse-api

**能续聊网页版真实会话、完整拿回网页版内置工具结果的 ChatGPT 自托管接口**

原生 OpenAI Responses API · Chat Completions 兼容 · 多账号池与实时额度 · 零构建轻量管理后台

**简体中文** | [English](README.en.md)

[![自动测试](https://github.com/Garmin-Lee/chatgpt-reverse-api/actions/workflows/ci.yml/badge.svg)](https://github.com/Garmin-Lee/chatgpt-reverse-api/actions/workflows/ci.yml)
[![最新版本](https://img.shields.io/github/v/release/Garmin-Lee/chatgpt-reverse-api)](https://github.com/Garmin-Lee/chatgpt-reverse-api/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab)](pyproject.toml)
[![MIT License](https://img.shields.io/badge/license-MIT-555)](LICENSE)

[为什么选它](#为什么选它) · [零改造用法](#官方-sdk-直接能用什么) · [快速开始](#快速开始) · [接口说明](#接口说明) · [配置部署](#配置与部署) · [更新日志](CHANGELOG.md)

</div>

> [!NOTE]
> 本项目是**非官方的 ChatGPT 网页版（`chatgpt.com`）逆向接口**，仅限个人学习与研究使用，可能违反 OpenAI 使用条款并导致账号受限或封禁，请勿使用重要账号。完整说明见文末 [免责声明](#免责声明)。

## 控制台预览

![管理后台总览：默认模型滑杆、推理档位与近两周调用统计（模拟数据）](docs/overview.png)

<details>
<summary>查看账号池与逐账号额度监控界面（模拟数据）</summary>

![账号额度窗口、重置时间与余额](docs/accounts.png)

</details>

<sub>截图使用本地模拟账号与合成调用数据；实际可用模型、额度窗口与推理档位取决于账号套餐。</sub>

---

## 为什么选它

大多数 ChatGPT 网页版反代只做了一层无状态的 `/v1/chat/completions` 转发——每次都要重发全部历史，联网搜索经常整段重复吐字，网页版的代码解释器、引用来源、画图、思考步骤要么混进正文、要么直接丢失。

本项目从零设计，通过 **OpenAI 标准 Responses API** 把 ChatGPT 网页版最有价值的两件事——**真实多轮续对话**和**网页版自带工具**——原原本本开放出来：

| 对比维度 | 普通 `chat/completions` 反代 | `chatgpt-reverse-api` |
| --- | --- | --- |
| **多轮续对话** | 每次重发全量历史，上下文越长越慢 | **真实网页版会话**：用标准 `previous_response_id` / `conversation` 直接续聊，无需重发历史，支持重答（`regenerate`） |
| **断线与长思考接回** | 流一断就白跑，长思考容易超时丢结果 | **后台模式 + 网页回读**：断线或服务重启后，`GET /v1/responses/{id}` 自动从 ChatGPT 补回完整正文、引用与配图 |
| **网页版内置工具** | 丢失、报错或把代码/搜索日志混进正文 | **结构化标准输出项**：联网搜索与来源引用、Python 代码解释器日志/图表/沙箱文件下载、生成图片、思考摘要各归其位 |
| **流式输出质量** | 联网补全引用时经常整段重复发送 | **精确增量拼接**：自动消重，不再整段重发 |
| **模型、档位与额度** | 模型写死，看不到剩余额度 | **同步网页版选择器**：合并模型目录、5 档推理滑杆 + 快速档、逐账号 5h/每周剩余额度、单账号默认模型、Astra 耗尽回退 |
| **多账号运维** | 令牌过期只能删号重加，历史会话全断 | Session / Token / OAuth PKCE 三种导入，**失效一键重新登录且保留原会话**；每账号独立代理，429 首字前自动换号 |

> 轻量部署：Python + FastAPI + SQLite + 原生 JS 管理台（无前端构建步骤），Docker 常驻内存约 45MB。

---

## 官方 SDK 直接能用什么

**不需要引入任何私有 SDK，也不需要传本项目特有的私有参数。** 用官方 `openai` Python / JS SDK 把 `base_url` 指向本服务，即可直接使用标准 Responses API 的全部核心能力：

| 能力 | 标准 OpenAI 协议直接支持 | 说明 |
| --- | :---: | --- |
| **有状态多轮续对话** | ✅ 零改造 | 传 `previous_response_id` 或 `conversation`（`/v1/conversations`），固定路由回原账号继续网页会话 |
| **后台模式 & 断线接回** | ✅ 零改造 | `background=True` + `responses.retrieve(id)`，或带 `starting_after` 续接事件流 |
| **思考摘要** | ✅ 零改造 | 标准输出项 `reasoning`（`summary_text`）及流式 `reasoning_summary_text.delta` |
| **联网搜索 & 来源引用** | ✅ 零改造 | 标准输出项 `web_search_call` + 正文标准 `url_citation` 标注（含链接、标题与位置索引） |
| **Python 代码解释器 & 文件下载** | ✅ 零改造 | 标准输出项 `code_interpreter_call`（代码、日志、图表）+ 标准 `container_file_citation` + `/v1/containers/.../content` 下载沙箱文件 |
| **上传图片/文件 & 拉取历史** | ✅ 零改造 | 标准 `/v1/files` 上传下载，`/v1/conversations/{id}/items` 读取整段历史 |
| **网页版增强扩展（可选）** | 放在 `chatgpt` 字段 | 仅在需要这些网页版特有功能时使用：`image_generation_call` 取图（文件编号在 `chatgpt.images`，再用标准 `/v1/files/{id}/content` 下载）、重新回答（`chatgpt.regenerate`）、接管网页端已有老会话、流式改写回退（`chatgpt.back`）、配图 `async_images` 与思考耗时 |

### 适用边界（先看再部署）

- **适合**：接入 Cherry Studio / Open WebUI / LobeChat / ChatBox / NextChat 等聊天客户端（走 `/v1/chat/completions`）；用官方 OpenAI SDK 开发需要**多轮续聊 + 网页联网引用 + 代码解释器 + 识图**的自用应用（走 `/v1/responses`）；多账号池统一管理与额度观测。
- **不支持**：本项目**只反代 ChatGPT 网页版**，不代理 Codex 后端，**不支持客户端自定义函数调用**（如 Codex CLI、Agents SDK 本地工具执行；传入 `function`、`custom`、`mcp`、`shell`、`apply_patch` 返回 400）。联网搜索、代码解释器、画图均由 ChatGPT 网页版自主决定触发。
- **不支持**：`/v1/responses/compact` 与严格 JSON Schema 结构化输出；`temperature`、`max_output_tokens`、`text.format` 仅原样回显。

---

## 快速开始

### 方式一：Docker Compose（推荐）

```bash
git clone https://github.com/Garmin-Lee/chatgpt-reverse-api.git
cd chatgpt-reverse-api
cp .env.example .env        # 按需修改代理、端口或管理密钥
docker compose up -d --build
```

服务默认只监听本机 `127.0.0.1:8080`。如果未在 `.env` 中设置 `CRA_ADMIN_KEY`，首次启动会自动生成并保存到数据卷：

```bash
docker compose exec cra cat /data/admin_key.txt
```

打开 <http://127.0.0.1:8080/admin/>，三步完成初始化：
1. 用管理密钥登录后台；
2. 在 **「账号」** 页添加至少一个 ChatGPT 账号，点击「检测」确认可用；
3. 在 **「调用密钥」** 页新建一把 `sk-cra-...` 密钥（仅显示一次）。

> [!TIP]
> 容器里的 `127.0.0.1` 指向容器自身。如果代理运行在宿主机，请将代理地址写成 `http://host.docker.internal:端口`（`docker-compose.yml` 已内置映射）并确认代理允许容器连接，或改用 `network_mode: host`。

### 方式二：直接用 Python 运行

需要 Python 3.11 或更高版本：

```bash
git clone https://github.com/Garmin-Lee/chatgpt-reverse-api.git
cd chatgpt-reverse-api
python -m venv .venv
. .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install .
CRA_HOST=127.0.0.1 CRA_PORT=8080 cra      # 或 python -m cra
```

数据默认保存在当前目录的 `data/` 下（可通过 `CRA_DATA_DIR` 修改）。

---

## 客户端与 SDK 示例

### 1. 官方 OpenAI Python SDK：续对话 + 读取网页版工具结果

下面全程使用**标准 OpenAI SDK**，无任何私有依赖：

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="sk-cra-你的调用密钥",
)

# 第 1 轮：自动使用网页版正常会话，触发联网/代码解释器/思考时按标准输出项返回
r1 = client.responses.create(
    model="default",
    input="上网查一下 Python 3.13 的主要新特性，并列出参考来源。",
    reasoning={"summary": "auto"},
)
print("回答：", r1.output_text)

for item in r1.output:
    if item.type == "reasoning":
        print("思考摘要：", [p.text for p in item.summary])
    elif item.type == "web_search_call":
        print("联网搜索：", item.action)
    elif item.type == "code_interpreter_call":
        print("Python 代码：", item.code, "输出：", item.outputs)
    elif item.type == "message":
        for ann in item.content[0].annotations:
            if ann.type == "url_citation":
                print("引用来源：", ann.title, ann.url)

# 第 2 轮：直接续对话，无需重发第 1 轮历史，自动路由到原账号与原网页会话
r2 = client.responses.create(
    model="default",
    input="把刚才提到的自由线程（Free-threaded）单独展开讲 3 句。",
    previous_response_id=r1.id,
)
print("续问回答：", r2.output_text)
```

> 如果只需要临时无痕对话，用 `client.chat.completions.create(model="default", ...)` 或在 `responses.create` 中传 `store=False`。

### 2. 第三方聊天客户端（Cherry Studio / Open WebUI / ChatBox / LobeChat）

- **API 地址（Base URL）**：`http://127.0.0.1:8080/v1`（公网部署填 HTTPS 域名）
- **API Key**：后台新建的 `sk-cra-...`
- **模型名**：`default`（跟随后台总览/账号设置的默认模型和档位）、`auto`（由上游挑选），或从 `/v1/models` 拉取的模型 ID

### 3. curl 快速检查

```bash
# 健康检查（无需密钥）
curl -fsS http://127.0.0.1:8080/healthz

# 查看当前默认模型与档位
curl -fsS -H "Authorization: Bearer $CRA_API_KEY" http://127.0.0.1:8080/v1/models/default

# 流式对话
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $CRA_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "default", "stream": true, "messages": [{"role": "user", "content": "你好"}]}'
```

---

## 账号池与模型调度

### 添加与维护账号

在管理后台 **「账号」** 页点击 **「添加账号」**，支持三种导入方式：

1. **粘贴 session JSON（推荐）**：浏览器登录 `chatgpt.com` 后打开 <https://chatgpt.com/api/auth/session>，复制整页 JSON 贴入。含 `sessionToken` 时会在过期前自动续期。
2. **粘贴令牌**：支持 `access_token`（过期约 10 天后需更新）、`refresh_token`（自动换取并续期）及导出的 `auth.json`。
3. **OAuth 授权登录（PKCE）**：后台生成授权链接，本地浏览器登录后把回调地址栏完整 URL 贴回后台换取带 `refresh_token` 的凭证。

**池化与容错**：
- **失效一键重新登录**：令牌过期或续期失败时无需删号重建，点击该行 **「重新登录」** 换入新凭证即可，账号编号、代理、默认模型以及名下所有会话和文件全部保留（登录成别的账号会自动拒绝）。
- **负载均衡与自动换号**：新会话分给当前最空闲的可用账号；首字输出前遇到 429 限额、令牌失效或 Cloudflare 拦截会自动切换账号重试；续聊会话与文件操作固定绑定原账号。

### 模型目录、思考档位与额度回退

- **与网页版同步的模型目录**：读取网页版合并模型目录（`/backend-api/models?…&merged=true`），保留主列表与“旧版模型”（`legacy`）分组顺序。
- **5 档思考与闪电“快速”档**：
  - 支持 `min`（轻度）、`standard`（中）、`extended`（高）、`xhigh`（极高）、`max`（最高），兼容 OpenAI 别名（`minimal`/`low` → 轻度，`medium` → 中，`high` → 高）；目标模型不支持该档时向下对齐到可用最高档。
  - 传入 `service_tier: "fast"`（或 `priority`）开启网页滑杆上的闪电“快速”档（仅在当前模型档位支持时生效）。
  - 只有“思考”开关的套餐（Go / 免费）：自动映射为“即时 / 思考”两档，传入非最低档位即开启思考。
- **全局默认 vs 单账号默认**：省略 `model` 或传 `default` 时，优先用命中账号的独立默认模型，其次用总览全局默认；若全局默认不在该账号套餐目录中，自动回退到该账号自己的默认模型。
- **实时额度监控与 Astra 回退**：后台按账号查询 5 小时 / 每周额度窗口、重置时间、余额与 Astra 状态（内存缓存 60 秒，支持逐行刷新）。请求 `gpt-6.3-astra-wm` 遇到模型限额时记录冷却时间（缺省 15 分钟），全部可用账号耗尽后自动回退到 `gpt-6-2-instant`（可通过 `fallback_model` / `chatgpt.fallback_model` 改为 `gpt-6.2-sol-wm`）。

---

## 接口说明

### 认证与错误格式

除 `/healthz` 和管理后台 `/admin/*` 外，请求头需携带调用密钥：

```http
Authorization: Bearer sk-cra-xxxxxxxx
```
（也支持 `X-API-Key: sk-cra-xxxxxxxx`）

统一错误格式：`{"error": {"code": "no_account", "message": "没有可用的账号", "type": "no_account"}}`。常见错误码：`missing_key` / `invalid_key`（401）、`bad_request` / `unsupported_tool`（400）、`account_unavailable`（409）、`gone`（410）、`rate_limited`（429，含 `retry_after`）、`challenge`（403，Cloudflare 拦截）、`no_account`（503）、`network` / `upstream`（502）、`timeout`（504）。

### 端点总览

| 分组 | 方法与路径 | 说明 |
| --- | --- | --- |
| **Responses（推荐）** | `POST /v1/responses` | 流式 / 非流式 / 后台模式，默认网页版正常会话（`store: true`），支持续聊与网页内置工具 |
| | `GET` / `DELETE /v1/responses/{id}` | 取回（自动向网页版同步最新结果，支持 `stream=true&starting_after=n`）/ 删除记录 |
| | `POST /v1/responses/{id}/cancel` | 取消进行中的回答 |
| | `GET /v1/responses/{id}/input_items`、`POST /v1/responses/input_tokens` | 查看输入项、估算输入 token 数 |
| **会话** | `POST` / `GET` / `DELETE /v1/conversations[/{id}]` | 创建、查询、更新 `metadata`、删除（同步隐藏网页版会话） |
| | `GET /v1/conversations/{id}/items[/{item_id}]` | 列出整段会话内容（兼容非本服务创建的网页版会话） |
| **文件** | `POST` / `GET` / `DELETE /v1/files[/{id}]` | multipart 上传到账号、列出、查询、删除本地记录 |
| | `GET /v1/files/{id}/content` | 下载上传文件、代码解释器图表或生成图片 |
| **容器文件** | `GET /v1/containers/{id}[/files[/{file_id}[/content]]]` | 下载代码解释器生成的 `sandbox:/mnt/data/...` 文件 |
| **OpenAI 兼容** | `POST /v1/chat/completions` | 流式 / 非流式对话与看图，默认临时会话（`store: false`） |
| | `GET /v1/models`、`GET /v1/models/default` | 网页版合并模型目录与当前默认模型 |
| **辅助代取** | `GET /api/assets/image?url=…`、`GET /api/assets/favicon?domain=…` | 经服务端出口代取 `images.openai.com` 配图与网站图标 |
| | `GET /api/accounts`、`GET /healthz` | 可用账号列表（不含令牌）、健康检查 |

### 详细参数与网页版扩展字段

<details>
<summary>展开查看 <code>/v1/responses</code>、会话、文件与容器接口详细参考</summary>

#### `POST /v1/responses` 常用字段

| 字段 | 说明 |
| --- | --- |
| `input` | 字符串或消息数组，支持 `input_text`、`input_image`（`file_id` 或 base64 data URL）、`input_file`（`file_id` / `file_data` / `file_url`）。引用外部已有文件时可在 `chatgpt` 中附带 `{mime, width, height, size, name}` 免去重下测量 |
| `instructions` | 作为本次提问的 system 指令发送（续聊时不会自动继承上一轮） |
| `previous_response_id` / `conversation` | 续聊同一段网页版会话（二选一）；`conversation` 支持 `conv_…` 或直接传网页版会话 ID |
| `store` / `background` / `stream` | `store` 默认 `true`；`background: true` 要求 `store: true`，立即返回 `queued`，后续可轮询或用 `starting_after` 续接流 |
| `model` / `reasoning.effort` / `service_tier` | 不传或传 `default` 用后台默认；档位与快速档同前文说明 |
| `chatgpt`（可选扩展） | `account`（指定账号）、`conversation_id` + `parent_message_id`（续聊非本接口建的网页会话，需同时写 `account`）、`regenerate: true`（重新回答 `previous_response_id`）、`fallback_model` |

#### 输出项（`output`）与网页版对照

| 网页版内容 | Responses 标准输出项 | 可选 `chatgpt` 扩展 |
| --- | --- | --- |
| 思考摘要 | `reasoning`（`summary_text`：`"**标题**\n\n内容"`） | `duration_seconds` |
| 思考前开场白 | `message`（`phase: "commentary"`） | — |
| 回答正文 | `message`（`phase: "final_answer"`，含 `url_citation` / `container_file_citation` 标注） | 标注含 `ref`、`site`、`date`；消息含 `async_images` |
| Python 代码解释器 | `code_interpreter_call`（`code`、`outputs` 含 `logs` 与 `image` URL） | `reasoning`、`images`、`failed` |
| 联网搜索 | `web_search_call`（`action.query` / `sources`、`results`） | `count`、`sources`、`reasoning` |
| 生成图片 | `image_generation_call`（`result` 为空，通过文件接口下载） | `images`（含 `file_id`）、`title` |
| 其他网页工具 | `chatgpt_tool_call`（`name`） | — |

回答对象本身的 `chatgpt` 扩展包含：`account`、`conversation_id`、`question_id`、`parent_message_id`、`message_id`、`title`、`end_turn`、`tool_calls`、`thinking_seconds`。

#### 流式事件、改写回退与网页回读

- 按官方顺序发送带 `sequence_number` 的事件（`response.created` → `response.in_progress` → `output_item.added` / 增量 / `output_item.done` → `response.completed` / `response.failed`），长思考期间发送 `: keep-alive` 保活。
- 若网页版改写已发送文字，`response.output_text.delta` 会附带 `chatgpt.back`（删去末尾 `back` 个字符再拼接 `delta`）；`output_text.done` 与 `response.completed` 始终包含修正后的完整正文。
- `GET /v1/responses/{id}` 对未完成、失败或 1 小时内刚完成的回答会向网页版回读一次（同一回答最少间隔 5 秒），同步回答结束后才补全的来源、配图与代码输出；断线或重启过的回答可借此接回。回答记录保留 30 天，按调用密钥隔离。

#### 会话、文件与容器文件

- **会话（`/v1/conversations`）**：可直接传非本接口建的网页版会话 ID（可用 `?account=` 指定，否则自动探测账号）。网页版不支持向会话单独增删单条消息，对应接口返回 400。
- **文件（`/v1/files`）**：通过 `multipart/form-data` 上传到指定或自动选中的账号，下载接口可获取上传文件、代码解释器图表和生成图片。
- **容器文件（`/v1/containers`）**：对应正文中的 `sandbox:/mnt/data/…` 链接，容器 ID 为 `cntr_` + 网页版会话 ID，文件 ID 见 `container_file_citation` 标注（可传 `message_id` 精确定位）；网页版沙箱文件过期后返回 410。

</details>

<details>
<summary>展开查看 <code>/v1/chat/completions</code> 字段说明</summary>

| 字段 | 说明 |
| --- | --- |
| `model` | 模型 slug、`/v1/models` 中的选择器 `id`、`default` 或 `auto` |
| `stream` / `stream_options.include_usage` | 开启 SSE 流式；`include_usage: true` 在结尾附加估算用量块 |
| `store` | 默认 `false`（临时会话）；设为 `true` 则写入网页版正常会话 |
| `reasoning_effort` / `reasoning.effort` | 思考档位：`min` / `standard` / `extended` / `xhigh` / `max`（兼容 `low` / `medium` / `high`） |
| `service_tier` | `fast`（或 `priority`）启用闪电“快速”档 |
| `include_reasoning` | 为 `true` 时在 `reasoning_content` 输出思考摘要 |
| `fallback_model` | Astra 耗尽时的回退模型（如 `gpt-6.2-sol-wm`，默认 `gpt-6-2-instant`） |

图片支持 `image_url`（默认仅接受 base64 data URL；设 `CRA_ALLOW_REMOTE_IMAGES=1` 可允许服务端拉取远程 URL）。`usage` 为按字符估算值。

</details>

---

## 配置与部署

### 环境变量

全部通过 `CRA_` 前缀环境变量配置（Docker 部署直接写在 `.env` 中）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CRA_HOST` / `CRA_PORT` | `0.0.0.0` / `8080` | 监听地址与端口 |
| `CRA_DATA_DIR` | `data` | 数据目录（`cra.db`、自动生成的 `admin_key.txt`）；Docker 内为 `/data` |
| `CRA_ADMIN_KEY` | 自动生成 | 管理后台登录密钥；留空则在首次启动时生成写入 `admin_key.txt` |
| `CRA_API_KEYS` | 空 | 静态调用密钥，逗号分隔（也可在管理后台新建，后台密钥仅存哈希） |
| `CRA_PROXY` | 空 | 默认出口代理（如 `http://127.0.0.1:7890`、`socks5h://user:pass@host:1080`）；后台设置的默认出口优先 |
| `CRA_IMPERSONATE` | `chrome146` | `curl_cffi` 模拟的浏览器指纹 |
| `CRA_TIMEZONE` | `Asia/Shanghai` | 发送给网页版的时区，也是后台按天统计的时区 |
| `CRA_REFRESH_INTERVAL` | `600` | 后台检查令牌续期与清理过期记录的间隔（秒，最小 60） |
| `CRA_MAX_UPLOAD_MB` | `20` | 单文件 / 图片上传大小上限（MB） |
| `CRA_TRUST_PROXY_HEADERS` | `0` | 放在反向代理后时设为 `1`，按 `X-Forwarded-For` 记录 IP 并识别 HTTPS |
| `CRA_ALLOW_REMOTE_IMAGES` | `0` | 设为 `1` 时允许拉取远程 http(s) 图片链接（默认仅收 base64 data URL） |
| `CRA_CALL_RETENTION_DAYS` | `30` | 调用记录保留天数 |
| `CRA_LOG_LEVEL` | `info` | 日志级别 |

### Nginx 反向代理示例

公网访问务必套 HTTPS，并**关闭代理缓冲、放长超时**以支持长思考与流式输出：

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

请同时设置 `CRA_TRUST_PROXY_HEADERS=1`。建议仅在内网开放 `/admin/`，或为其加 IP 白名单 / Basic Auth。

---

## 管理后台与安全说明

管理后台地址为 `/admin/`，包含 **总览**、**账号**、**调用密钥**、**代理**、**调用记录**、**用量** 六个页面。

- 登录态保存在 `HttpOnly`、`SameSite=Strict` Cookie 中（12 小时有效；连续输错 10 次锁定 10 分钟），写操作校验专用请求头并启用严格 CSP，前端不回显任何令牌，代理密码打码展示。
- 调用密钥仅存哈希；日志不打印令牌和密钥。
- **注意**：账号令牌以明文保存在数据目录的 `cra.db`（SQLite）中，请限制数据目录权限，切勿提交到仓库或公开备份。

---

## 开发与测试

```bash
pip install -e ".[dev]"
pytest -q
node --check cra/console/app.js
```

全部测试离线运行，基于模拟网页事件流与会话文档覆盖协议解析、增量回退、Responses 输出项与流式事件、网页回读、工作量证明、鉴权及官方 `openai` SDK 端到端校验。开发规范见 [CONTRIBUTING.md](CONTRIBUTING.md)。

```text
cra/
├── protocol/     纯协议解析（离线）：SSE、补丁还原、回答拼装、输出项映射、工作量证明、Turnstile、凭证
├── upstream/     chatgpt.com 客户端：浏览器指纹、Sentinel、流式对话、文件、令牌续期与 OAuth
├── pool.py       账号池：调度、续期、冷却、逐账号代理与额度缓存
├── service.py    对话调度与重试（Chat Completions 与 Responses 共用）
├── responses.py  Responses 任务管理：流式事件、持久化与网页版回读接回
├── store.py      SQLite 存储：账号、密钥、代理、配置、调用记录与对象归属
├── web/          FastAPI 路由（OpenAI 兼容、Responses、资源代取、管理后台 API）
└── console/      管理后台页面（原生 HTML/CSS/JS，无构建步骤）
```

---

## 免责声明

> [!WARNING]
> - 本项目为**非官方开源工具**，与 OpenAI 没有任何关联。它通过模拟浏览器访问 `chatgpt.com` 内部接口工作，上游接口随时可能变更，不保证长期可用。
> - 以逆向方式调用 ChatGPT 网页版**可能违反 OpenAI 的使用条款**，可能导致账号被限流、触发验证或封禁。**请勿使用重要账号**，一切风险由使用者自行承担。
> - 请仅将本项目用于个人学习、研究与自用实验，遵守所在国家或地区的法律法规，**严禁用于提供公开商业服务或任何违法违规用途**。
> - 如需稳定、合规、支持完整 Function Calling 的生产级服务，请使用 [OpenAI 官方 API](https://platform.openai.com/)。

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
