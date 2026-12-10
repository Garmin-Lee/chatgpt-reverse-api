# 维护约定

这个文件写给改这个仓库的人（包括自动化工具）：改之前读一遍。

## 改动放在哪里

- 这个接口的所有改动都提交到本仓库（`Garmin-Lee/chatgpt-reverse-api`），在这里修、在这里发版。
- 不给其他 ChatGPT 逆向项目（如 chatgpt2api）提 PR，也不把它们的代码复制进来：那些项目的许可证和本仓库不同（本仓库是 MIT）。参考别人的实现只能看协议细节，代码自己写。

## 提交

- 提交说明用中文，第一行写清楚改了什么，必要时空一行再写原因。
- 提交信息、PR、代码注释、README 里只写改动本身，不加任何工具署名、`Co-Authored-By`、“由某某生成”之类的行。
- 提交前本地跑 `pytest`，全部通过才提交；改了接口或行为，同时改 README 里对应的说明和测试。
- 发版：改 `pyproject.toml` 和 `cra/__init__.py` 里的版本号，提交后打 `v<版本号>` 标签，在 GitHub 上建 Release 写明变化。

## 绝对不能进仓库的东西

- ChatGPT 的 access token、refresh token、session token、Cookie，管理密钥、调用密钥，代理的账号密码，真实的邮箱、手机号。
- 运行数据：`data/`、`*.db`、`admin_key.txt`、`.env`。`.gitignore` 已经排除，提交前用 `git status` 再看一眼。
- 测试里只用假数据（`tests/samples.py` 里有造假令牌、假事件流的工具），不要录真实的上游响应提交进来。

## 代码的分层

- `cra/protocol/`：纯解析，不联网、不读写文件，可以直接单元测试。上游格式变了，先在这里加测试再改。
- `cra/upstream/`：所有访问 chatgpt.com、auth.openai.com 的代码都在这里，别的地方不直接发请求（管理后台的代理测试除外）。
- `cra/pool.py`、`cra/service.py`：账号调度和一次对话的编排，接口层不直接碰上游客户端的细节。
- `cra/web/`：HTTP 接口。对外的字段名、事件名改了就是不兼容的变化，要在 Release 里写明。
- `cra/console/`：管理后台，原生 JavaScript，没有构建步骤；有严格的 CSP，不要写内联脚本和内联样式属性，用户数据一律当文本插入（不用 `innerHTML`）。

## 几条容易踩的规矩

- 日志和接口返回里不能出现令牌和密钥；管理接口返回账号时用 `public_account` / `_account_view`。
- 流式正文用 `TextDiff` 算 `(back, delta)`：上游改写已经输出的文字时只退回变化的部分，不整段重发。
- 会话、文件属于某个账号：接着问、取文件、读会话都必须用原来的账号，不能换。
- 新会话只在还没输出任何内容之前才允许换账号重试。
