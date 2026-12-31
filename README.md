# prompt-optimize-engineering

提示词工作台支持在 Web 中管理多个任务的提示词版本、固定评测集、盲评和发布。每个任务有独立的草稿、版本、评测记录和启用状态。仓库内置客服工单分类样例，也提供不依赖 Web 的 Git 文件模式。

- [部署手册](docs/部署手册.md)涵盖数据库配置、团队账号、升级、备份与恢复。
- [使用手册](docs/使用手册.md)涵盖新增任务、编辑提示词、评测、盲评与发布。
- [贡献指南](CONTRIBUTING.md)和[安全政策](SECURITY.md)介绍提交改动及报告问题的方式。

## 快速启动

需要 Git 和 Python 3.10 或更高版本。在项目根目录运行以下 PowerShell 命令。macOS 和 Linux 的启动命令见[部署手册](docs/部署手册.md)。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe webapp.py
```

打开 [提示词工作台](http://127.0.0.1:8000)。「任务」页可新建任务，已有任务可从版本页创建草稿。Web 默认使用项目目录中的 `.local/prompt-engineering.sqlite3`，并在首次初始化时导入内置工单分类任务。用 `--port` 可更改本机端口。

### 离线体验

在项目根目录运行以下命令，无需模型凭据。再次运行时请换一个输出目录。

```powershell
.\.venv\Scripts\python.exe main.py demo --out runs/demo
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

演示基线 `v1.0.0` 的准确率为 87.5%、人工演示分为 3.00 / 4，候选 `v1.1.0` 的准确率为 100%、人工演示分为 4.00 / 4，两个版本的格式合规率均为 100%。门禁结果写入 `runs/demo/comparison.json`。要在 Web 体验演示发布，请使用[独立演示数据库](docs/部署手册.md#4-隔离的演示环境)。

推送到 `main` 或提交 Pull Request 时，[CI](.github/workflows/ci.yml) 会在 Linux 和 Windows 上安装依赖、运行离线演示与 Python 测试，并检查 AIP 契约、TLA+ 发布模型及 MySQL、PostgreSQL 的数据库升级和备份恢复。验证使用演示数据和临时数据库，无需模型凭据。

## Web 工作流

1. 在「任务」点击「新建任务」，填写任务标识、输入名称和输入变量。已有任务从版本页创建草稿。
2. 在草稿中编辑系统提示词和用户模板，可先预览一条输入，再保存或冻结版本。首发时可配置模型、输出 JSON Schema、JSONL 评测集、评分规则和门槛。已有任务变更模型或评测配置时，使用迁移流程按新配置成对评测。
3. 运行后台评测。两位评审各自盲评，评分不一致的样本由第三人裁决。
4. 在「首发门禁」或「门禁对比」查看结果。通过门禁后启用版本，工作台在同一笔事务内更新启用状态并保存发布记录。可在「发布记录」查看当时的门禁或回滚到曾启用的版本。

内置客服工单评测集包含 8 条为本项目编写的合成样本，用于演示工单分类评测和发布门槛检查。[查看评测集](eval/tickets-v1.jsonl)

新任务的评测样本用 `input` 写输入文本。以下样本同时检查标准答案并纳入盲评。

```json
{"id":"M01","input":"今天确认周五交付。","expected":{"result":"周五交付"},"tags":["交付"],"critical":true,"human_review":true,"basis":"核对交付日。"}
```

## 发布门槛

| 检查项 | 计算与门槛 |
| --- | --- |
| 自动准确率 | 只统计有自动校验的样本。全人工评测集将 `minimum_accuracy` 设为 `null`。 |
| 格式合规率 | 所有样本中，通过 JSON 解析和输出 Schema 校验的比例。 |
| 人工均分 | 先计算每条盲评样本的最终总分，再取平均值。 |
| 人工关键样本 | 对 `critical` 和 `human_review` 均为 `true` 的样本逐条检查最终总分。开启 `require_all_critical_cases` 时，默认沿用 `minimum_human_mean`。可用 `minimum_critical_human_score` 单独设置，范围为 0 到评分满分。显式设置时，关闭上述开关仍会检查单条分数。 |

客服工单样例要求自动准确率至少 95%、格式合规率 100%、人工均分至少 3.5 / 4。关键人工样本默认每条至少 3.5 / 4。即使人工均分达标，有关键样本低于单条门槛时也会拦截发布，门禁报告会列出样本 ID 和最终得分。

更新还要求启用门槛的指标不低于基线，且不得新增关键回归。基线和候选必须使用同一套模型、适配器、评测器、输出约束、样本、评分规则和门槛。更新评测器后，用当前代码重新评测基线和候选。实际发布需要真实模型适配器和人工评分。

## 数据库与命令行

| 模式 | 入口与数据位置 |
| --- | --- |
| Web 和数据库 CLI | Web 默认用 SQLite，也支持 MySQL 和 PostgreSQL。CLI 通过 `PROMPT_DATABASE_URL` 连接同一数据库，通过 `--task` 选择任务。通过 Web 产生的版本、盲评和启用状态保存在数据库。 |
| Git 文件 CLI | CLI 未设置 `PROMPT_DATABASE_URL` 时，从 `releases/` 及其引用文件读取版本，`promote` 更新 `prod.txt`。此模式使用内置客服工单任务。 |

Web 使用 `PROMPT_ADAPTER` 指定 Python 模型适配器。命令行评测和推理使用 `--adapter`。版本记录脚本的 SHA-256，执行时会核对。适配器从标准输入读 UTF-8 JSON，包含 `model`、`parameters`、`messages` 和 `response_schema`，标准输出只写模型原始正文。兼容 Chat Completions 的服务可直接使用[参考适配器和接入示例](examples/README.md)。

```powershell
.\.venv\Scripts\python.exe main.py --help
```

数据库模式可在 Web 的评测详情页下载已评分报告供 `compare` 和 `promote` 使用。首发只传候选报告，后续版本传基线和候选。命令退出码 `0` 表示通过，`1` 表示门禁未通过，`2` 表示参数、配置或报告等执行错误。团队模式下在子命令前传 `--user`，盲评由评审员分别登录 Web 完成。

### Git 文件模式

在未设置 `PROMPT_DATABASE_URL` 的独立演示副本中，用上面的离线报告验证从对比到推理的流程。发布命令会修改该副本的 `prod.txt`，要求它当前指向 `v1.0.0`。

```powershell
$base = 'runs/demo/v1.0.0/scored.json'
$candidate = 'runs/demo/v1.1.0/scored.json'
.\.venv\Scripts\python.exe main.py compare $base $candidate
.\.venv\Scripts\python.exe main.py promote $base $candidate --allow-demo
.\.venv\Scripts\python.exe main.py infer --input '既要退重复扣款，也要修复附件上传，同样紧急'
```

实际模型使用新版本清单和经审核的基线。运行 `evaluate` 生成评测和盲评文件，运行 `score` 合并人工评分，再执行 `compare` 和 `promote`。保留已发布清单及其引用文件，以便在 Git 历史中追踪启用指针。命令参数见[使用手册](docs/使用手册.md#7-命令行操作)。

## 仓库目录

| 路径 | 内容 |
| --- | --- |
| `prompts/`、`releases/`、`eval/` | 提示词模板、内置版本清单、评测集、输出约束和评分配置。 |
| `webapp.py`、`templates/`、`static/` | 本机 Web 工作台。 |
| `main.py` | 评测、评分、发布、数据库和归档命令。 |
| [`api/`](api/README.md) | 六个只读 HTTP API 的使用说明与 Google AIP Proto 契约。 |
| `tests/` | 评测逻辑、Web、数据库和归档测试。 |
| [`formal/`](formal/README.md) | 发布与回滚的 TLA+ 模型、检查命令和并发测试说明。 |
| `docs/` | 使用手册和部署手册。 |
