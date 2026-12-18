# 更新日志

## v0.3.1 · 2026-12-18

- Responses 接口的 `input_image` / `input_file` 可以带 `chatgpt: {mime, width, height, size, name}`：用以前传过、服务里没有记录的文件时，给了尺寸和类型就直接用，不再为了量尺寸下载一次。图片要有宽高才算数。

## v0.3.0 · 2026-12-18

### 新增：Responses 接口

- 照 OpenAI 的 Responses API 新增 `POST /v1/responses`：流式、非流式、后台模式，事件和返回都是官方格式，官方 SDK 可以直接调用。默认用网页版的正常会话，`store: false` 用临时会话。
- 用 `previous_response_id` 或 `conversation` 接着问；`chatgpt.regenerate` 重新回答。回答记录保存 30 天，可以取回、取消、删除、列出输入。
- 取回回答时会去网页版读回会话，以网页版上存下的为准：连接断过、服务重启过的回答也能接回来，答完以后才补全的来源、代码输出、配图也会带上。
- 思考摘要是 `reasoning`，开场白是 `phase: commentary` 的消息，联网搜索、代码解释器、生成图片是各自的输出项，联网来源和代码解释器生成的文件是正文的标注。网页版独有的信息放在 `chatgpt` 字段。
- 新增会话（`/v1/conversations`，包括列出整段会话的内容、删除）、文件（`/v1/files`，multipart 上传）和代码解释器生成的文件（`/v1/containers/{id}/files/{file_id}/content`）。不是经过这个接口建的会话和传的文件也能用。
- 不支持自定义函数工具，带 `function` 等工具的请求返回 400。

### 模型目录和网页版的选择器一样

- 模型目录改读网页版现在用的新目录（`/backend-api/tpp/models/`），再和旧目录拼在一起，分组和网页一样：主列表是每个系列最新的一个，其余在“旧版模型”里（`legacy`），将下线的带日期（`retires`）。不再列出即时版、mini、内测这些网页选择器里没有的模型。
- 档位按网页的 5 档：`min`（轻度）、`standard`（中）、`extended`（高）、`xhigh`（极高）、`max`（最高），名字取网页滑杆上的。`xhigh` 现在是单独的一档（以前当作 `extended`）；OpenAI 的 `low` 当作轻度、`medium` 当作中。模型没有请求的那一档时用不超过它的最高一档。
- `/v1/models` 多了 `options`（每个模型的滑杆）、`slider`（网页“默认”那条滑杆，名字和网页一样）、`default`，去掉了 `presets`。
- 管理后台的“默认模型”改成和网页一样的选择器：点模型名打开“选择模型”菜单（默认、主列表、旧版模型子菜单）。

### 不再兼容

- `/v1/models` 去掉了 `presets` 字段；`reasoning_effort: "xhigh"` 现在是“极高”一档，不再当作 `extended`。
- 删除旧的原生接口：`POST /api/chat`、`GET /api/conversations/{id}/turn`、`GET /api/conversations/{id}/extras`、`GET /api/conversations/{id}/sandbox`、`DELETE /api/conversations/{id}`、`POST /api/files`、`GET /api/files/{id}`。对应的功能都在上面的新接口里。`/api/assets/*` 和 `/api/accounts` 保留。

## v0.2.2 · 2026-12-18

- 将模型目录和管理后台的自动选择项统一显示为 Auto。调用参数仍是 `auto`，不改变已保存的默认模型或档位。

## v0.2.1 · 2026-12-18

- 总览新增快捷滑杆和单模型选择，账号列表直观显示各时间窗口的剩余额度。
- 读取上游可用预设，修正 Astra 最高档被转为深度的问题。快捷五档由项目组合，官网未提供完整滑杆顺序。
- 模型目录按账号变化刷新，限制并发并合并重复请求。后台生成的普通会话按提问编号接回答案，临时会话无法回读时保留错误。
- 增加控制台截图、参与指南、安全报告说明、问题模板和发布包检查。

## v0.2.0 · 2026-12-18

### 模型和额度

- 管理后台总览可选择默认模型和思考档位。模型列表汇总可用账号的目录，支持 GPT-6.3 Astra 轻度。
- 账号列表按上游返回显示各时间窗口的剩余百分比、重置时间、额度余额和 Astra 可用状态，支持逐个刷新。未返回的额度不估算。
- 新会话优先使用仍有 Astra 额度的账号。全部可用账号的 Astra 额度耗尽时回退到 GPT-6.2 即时，也可用 `fallback_model` 指定 `gpt-6.2-sol-wm`。老会话和附件继续绑定原账号，已输出的消息不会自动重发。

### 接口变化

- 原生和兼容接口不传模型或传 `default` 时使用后台设置，显式 `auto` 仍由上游选择。未配置时保持原行为。
- `GET /v1/models` 增加模型名称、档位和标签。`GET /v1/models/default` 返回当前生效的模型，支持 `model` 和 `fallback_model` 查询参数。
- 原生接口支持重新回答、下载代码解释器生成的文件、识别生成图片步骤。思考摘要增加标题，修正引用编号并补充发布日期。
