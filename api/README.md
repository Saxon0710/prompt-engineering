# 只读 API

工作台通过 HTTP/JSON 提供任务、冻结的提示词版本和评测结果摘要的查询。以下路径对应 [Proto 契约](promptengineering/v1/prompt_engineering.proto)。本机 API 与 Web 共用监听地址和数据库。资源类型及错误域使用 `promptengineering.example.com` 作为服务标识。 [AIP-123](https://google.aip.dev/123)

## 调用方式

在目标数据库中[创建团队管理员](../docs/部署手册.md#首次初始化)，启动 Web 并登录。管理员、编辑员和发布员都可以用浏览器打开 [本机任务列表](http://127.0.0.1:8000/v1/tasks)。若变更了启动端口，请使用实际端口。

HTTP 客户端请求沿用工作台的登录会话 cookie。登录表单通过 `GET /login` 取得，提交账号、密码和表单中的 `csrf` 后保留 cookie。在同一浏览器的工作台页面中，可以直接执行 `fetch("/v1/tasks?pageSize=20")`。未启用团队账号的工作区需先创建管理员才能调用 API。

## 资源与方法

| RPC | HTTP GET | 返回内容 |
| --- | --- | --- |
| `ListTasks` | `/v1/tasks` | 工作区任务列表。 |
| `GetTask` | `/v1/tasks/{task}` | 任务信息、当前启用版本和发布状态修订号。 |
| `ListPromptVersions` | `/v1/tasks/{task}/promptVersions` | 当前任务下已冻结的版本。 |
| `GetPromptVersion` | `/v1/tasks/{task}/promptVersions/{prompt_version}` | 版本标签、父版本及改动说明。 |
| `ListEvaluationRuns` | `/v1/tasks/{task}/promptVersions/{prompt_version}/evaluationRuns` | 对应版本已保存的评测摘要。 |
| `GetEvaluationRun` | `/v1/tasks/{task}/promptVersions/{prompt_version}/evaluationRuns/{evaluation_run}` | 评测汇总指标、评分状态和执行后端。 |

`Get` 用 `name` 标识完整资源，子资源的 `List` 用 `parent` 标识父资源。响应中的 `name`、父版本和启用版本使用不带 `/v1/` 的相对资源名称。 [AIP-121](https://google.aip.dev/121) · [AIP-122](https://google.aip.dev/122) · [AIP-131](https://google.aip.dev/131) · [AIP-132](https://google.aip.dev/132)

| 标识 | 映射规则 |
| --- | --- |
| `{task}` | 采用已有任务标识，例如 `customer-support`。 |
| `{prompt_version}` | 把已有版本标签中的点改成连字符。`v1.1.0` 映射为 `v1-1-0`，保留数字前导零，允许已有的最长 64 字符标签。响应中仍提供原始 `versionLabel`。 |
| `{evaluation_run}` | 用 `r-` 加现有评测编号，例如 `r-0123456789abcdef0123456789abcdef`。服务需核对评测属于路径中的任务和版本。 |

### 字段与现有数据

- 任务列表沿用工作区范围。将 `active_prompt_version` 和 `release_revision` 从同一条状态记录读取，首发前省略启用版本并返回修订号 `0`。本契约的 `release_revision` 对应 CLI 的 `active_revision`。
- 版本从冻结快照读取。`base_prompt_version` 对应版本清单的 `parent`，适用于普通版本和已冻结的迁移版本。
- 评测从已保存报告读取。自动准确率和格式合规率使用 `0` 到 `1` 的比例。纯人工评测省略 `accuracy`，自动准确率为 `0` 时应保留。评分完成前省略评分来源、人工均分、人工样本数和评分满分。
- `PENDING_REVIEW` 表示等待独立评分，`PENDING_ADJUDICATION` 表示两份评分产生分歧、需要裁决，`SCORED` 表示已有最终评分。`backend_type` 表示执行后端，`score_source` 表示分数来源。离线模型也可能由人工评分。评测摘要不携带发布结论。 [AIP-203](https://google.aip.dev/203) · [AIP-216](https://google.aip.dev/216)

例子为 `GET /v1/tasks/customer-support` 的成功响应。HTTP JSON 字段使用 lowerCamelCase，`int64` 按 ProtoJSON 编码为字符串。

```json
{
  "name": "tasks/customer-support",
  "displayName": "客服工单分类",
  "description": "按工单内容分类",
  "activePromptVersion": "tasks/customer-support/promptVersions/v1-1-0",
  "releaseRevision": "3"
}
```

## 分页

三个 `List` 方法均使用 `page_size` 和 `page_token`，HTTP 参数对应 `pageSize` 和 `pageToken`。省略页大小或传 `0` 时使用 `20`，大于 `100` 时按 `100` 处理，负数返回 `INVALID_ARGUMENT`。响应的 `nextPageToken` 为空或缺省表示到达末尾。空集合返回成功和空列表。

游标对客户端保持不透明，绑定列表方法、父资源和排序位置。翻页可调整页大小。游标过期或与请求不匹配时返回 `INVALID_ARGUMENT`。游标有效期为一小时，服务重启后需从第一页重新查询。每页都重新检查权限。列表按资源名称、数字版本或评测创建时间排序，并用资源名称打破并列。分页期间新增的数据可从第一页刷新查看。 [AIP-158](https://google.aip.dev/158)

## 权限与错误

所有方法要求当前工作区的 `read` 权限，对应现有管理员、编辑员和发布员。只有 `review` 的评审员通过独立盲评入口读取其评测包。模型提示词、样本原文、逐条输出、评分人身份和逐条评分留在既有工作流中。

| 情况 | gRPC 状态 | HTTP |
| --- | --- | --- |
| 缺少有效身份 | `UNAUTHENTICATED` | 401 |
| 缺少工作区的读取权限 | `PERMISSION_DENIED` | 403 |
| 已通过授权，但资源不存在或指定父资源下没有该资源 | `NOT_FOUND` | 404 |
| 路径参数或分页参数无效 | `INVALID_ARGUMENT` | 400 |
| 数据库暂时不可用 | `UNAVAILABLE` | 503 |

先检查身份和读权限，再查询资源是否存在。错误使用 `google.rpc.Status`，并通过 `ErrorInfo` 提供稳定的错误原因。HTTP 使用 AIP-193 的 JSON 错误映射。 [AIP-193](https://google.aip.dev/193)

## 检查契约

安装 [Buf](https://buf.build/docs/cli/installation/) 和 [Google API Linter](https://linter.aip.dev/)。从仓库根目录在 PowerShell 执行以下命令。`buf.lock` 固定了 Google API 注解依赖。

```powershell
Push-Location api
try {
    $apiDescriptors = Join-Path ([System.IO.Path]::GetTempPath()) 'prompt-engineering-api-descriptors.bin'
    buf build --as-file-descriptor-set -o $apiDescriptors
    if ($LASTEXITCODE -ne 0) { throw 'Proto 编译失败' }
    api-linter --skip-compilation --descriptor-set-in $apiDescriptors --set-exit-status promptengineering/v1/prompt_engineering.proto
    if ($LASTEXITCODE -ne 0) { throw 'AIP 检查失败' }
}
finally {
    Pop-Location
}
```
