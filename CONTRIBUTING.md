# 贡献指南

## 提交问题或建议

请先在当前仓库的 Issues 页面搜索已有报告。提交缺陷时，请附上项目版本、运行环境、复现步骤和实际结果。提议功能时，请说明使用场景、目前的障碍和期望行为。涉及权限、发布门禁、数据库结构或 API 兼容性的改动，建议先在 Issue 中说明预期行为。

安全问题请按[安全政策](SECURITY.md)私下报告。示例、日志和截图请使用合成数据或脱敏副本。

## 搭建开发环境

使用 Git 和 Python 3.10 或更高版本。在仓库根目录创建虚拟环境。以下示例适用于 Windows PowerShell，Linux 和 macOS 使用 ¦.venv/bin/python¦。

¦¦¦powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe main.py demo --out runs/contributing-demo
¦¦¦

离线演示使用内置工单样例，无需模型凭据。再次运行演示时，请换一个输出目录。调试 Web 时可以直接使用本地 SQLite。验证模型接入或数据库行为时，请使用对应的测试环境。 [快速启动](README.md#快速启动) · [参考适配器](examples/README.md) · [部署手册](docs/部署手册.md)

## 准备 Pull Request

1. 从最新的 ¦main¦ 创建分支，把变更集中在同一个问题或功能上。
2. 优先通过用户实际使用的 CLI、Web 或 API 入口验证改动。修复缺陷时，优先补充能够复现原问题的测试。行为或配置有变化时，同步更新对应文档。
3. 提交 Pull Request 时说明改动目的、复现或验证步骤，以及对已有配置、数据和调用方的影响。有关联 Issue 时请附其编号。推送后查看 CI 结论，并处理与本次改动有关的失败。

CI 会在 Windows 和 Linux 上验证 Python 3.10、3.13，并运行离线演示、AIP 契约检查、TLA+ 模型检查以及数据库部署验收。改动 SQLite、MySQL 或 PostgreSQL 的持久化逻辑时，请检查旧库升级及归档恢复。改动 API 或发布状态流程时，按相应说明补跑契约或模型检查。 [CI 工作流](.github/workflows/ci.yml) · [API 检查](api/README.md#检查契约) · [TLA+ 检查](formal/README.md#运行模型检查)

提交的代码、样例和文档应有权按本仓库的 Apache-2.0 许可证分发。 [许可证](LICENSE)
