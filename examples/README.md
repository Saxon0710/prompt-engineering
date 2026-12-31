# 参考模型适配器

[chat_completions_adapter.py](chat_completions_adapter.py) 使用 Python 标准库，调用兼容 Chat Completions 的 HTTP 接口。模型名、独立的 `system` 与 `user` 消息、推理参数由工作台提供。适配器只把模型文本写入标准输出，工作台负责解析和验证 JSON。 [Chat Completions 请求格式](https://developers.openai.com/api/reference/resources/chat)

## 先验证连接

配置以下环境变量，替换示例中的服务地址和模型名。

| 环境变量 | 用途 |
| --- | --- |
| `PROMPT_MODEL_CHAT_URL` | 完整的 Chat Completions URL，例如 `https://model.example.com/v1/chat/completions`。 |
| `PROMPT_MODEL_API_KEY` | 服务要求 Bearer 认证时，由运行环境注入。无需认证的本地服务可省略。 |

在项目根目录运行。将 [chat_request.json](chat_request.json) 中的 `model` 改成服务端已有的模型名。若服务支持普通文本生成，可将 `output_mode` 改成 `prompt`。

```powershell
$env:PROMPT_MODEL_CHAT_URL = 'https://model.example.com/v1/chat/completions'
Get-Content -LiteralPath examples/chat_request.json -Raw |
    .\.venv\Scripts\python.exe examples/chat_completions_adapter.py
```

```bash
export PROMPT_MODEL_CHAT_URL='https://model.example.com/v1/chat/completions'
.venv/bin/python examples/chat_completions_adapter.py < examples/chat_request.json
```

成功时，输出形如 `{"result":"Friday"}`。一次调用对应一次非流式请求。常见失败会以非零退出码返回，且标准错误会显示失败类型。

| 退出码 | 含义 |
| --- | --- |
| `2` | URL、输入或参数无效。 |
| `3` | 连接、读取或超时错误。 |
| `4` | 服务返回 HTTP 错误或重定向，标准错误包含 HTTP 状态码。 |
| `5` | 服务响应无法解析，或模型输出为空、被截断或拒绝。 |

## 在工作台评测真实模型

在同一终端保留上面的连接配置，再指定适配器脚本。

```powershell
$env:PROMPT_ADAPTER = (Resolve-Path -LiteralPath '.\examples\chat_completions_adapter.py').Path
.\.venv\Scripts\python.exe webapp.py
```

```bash
export PROMPT_ADAPTER="$PWD/examples/chat_completions_adapter.py"
.venv/bin/python webapp.py
```

1. 新建任务 `delivery-summary`，输入名称填「原文」，输入变量填 `delivery_note`。
2. 在首发草稿中，将系统提示词设为 [chat_request.json](chat_request.json) 中的 `system` 消息内容，用户模板设为 `Extract the delivery date from {{delivery_note}}.`。填写实际服务的模型名，并将模型参数设为 `{"output_mode":"json_object"}`。使用新任务预填的 `result` 字段 Schema，先预览一条输入。
3. 把下面这行 JSONL 填入评测集，冻结 `v1.0.0` 并运行评测。报告会显示模型输出及准确率、格式合规率。两位评审提交评分后，可以查看首发门禁。 [评测与发布步骤](../docs/使用手册.md#4-运行评测盲评和发布)

```json
{"id":"D01","input":"The delivery is confirmed for Friday.","expected":{"result":"Friday"},"tags":["delivery"],"critical":true,"human_review":true,"basis":"输出应保留原文中的交付日期 Friday。"}
```

也可在同一数据库中运行 CLI 评测。使用工作台对应的 `PROMPT_DATABASE_URL`，输出目录应尚未创建。

```powershell
$env:PROMPT_DATABASE_URL = 'sqlite:///.local/prompt-engineering.sqlite3'
.\.venv\Scripts\python.exe main.py --task delivery-summary evaluate v1.0.0 --adapter .\examples\chat_completions_adapter.py --out runs/delivery-summary-v1
```

团队模式下，CLI 在子命令前还需传入具备编辑权限的 `--user <账号>`。冻结版本时会保存脚本哈希，更新脚本后需按版本迁移流程重新冻结。基线和候选评测应使用同一服务地址、模型和输出模式。

## 输出模式

| `parameters.output_mode` | 发给服务的请求 |
| --- | --- |
| `prompt` | 默认值，按消息要求模型生成文本。 |
| `json_object` | 请求 JSON 对象输出。提示词应明确要求 JSON。 |
| `json_schema` | 请求严格结构化输出，直接传入版本的 `response_schema`。适用于服务和模型都支持该 Schema 的情况。 |

其余推理参数按原样传递，例如服务支持的 `temperature`。`model`、`messages`、`stream`、`stream_options`、`n` 和 `response_format` 由适配器管理。服务拒绝结构化输出设置时会返回失败，可按服务能力选择模式后重新评测。 [结构化输出支持范围](https://developers.openai.com/api/docs/guides/structured-outputs)
