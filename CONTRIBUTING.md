# 参与开发

从一个小改动开始。涉及网页协议时，先写一条可以离线复现的测试，再改解析或调度逻辑。

## 本地检查

在 Python 3.11 或更高版本的独立虚拟环境中运行以下命令。前端只需 Node.js 做语法检查。

```sh
python -m pip install -e ".[dev]"
python -m pytest -q
node --check cra/console/app.js
python -m pip wheel --no-deps . -w dist
```

测试使用模拟上游，无需登录或真实账号。协议样例放在 `tests/samples.py`，请求流程测试在 `tests/test_api.py`。不要提交真实请求、HAR、令牌、聊天内容、代理凭证或运行数据库。

## 代码位置

| 改动 | 从这里开始 |
| --- | --- |
| 账号调度、重试和模型回退 | `cra/pool.py`、`cra/service.py` |
| 上游请求、模型目录和额度 | `cra/upstream/` |
| 流式事件和会话文档 | `cra/protocol/` |
| Responses、兼容与管理接口 | `cra/web/` |
| 控制台和移动布局 | `cra/console/` |

提交合并请求时写清复现步骤和影响范围。界面改动附模拟数据截图，协议变更注明兼容性。发布时同步 `pyproject.toml`、`cra/__init__.py` 和更新日志，确认主分支和标签检查通过，发布对应版本及校验值。
