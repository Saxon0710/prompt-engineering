# 发布与回滚的 TLA+ 模型

模型覆盖已有任务更新、任务首发和回滚。两个调用方各自读取启用状态，再尝试提交。成功时启用指针与历史记录一起更新。限界为两个任务、两个调用方、四种版本标识和最多三次提交。一条候选的门禁结果代表整体均分达标但关键样本低于单条门槛。

| 不变量 | 检查内容 |
| --- | --- |
| `TypeOK` | 任务、版本、请求和历史记录符合模型的数据约束。 |
| `HistoryMatchesActive` | 启用版本等于该任务最后一次提交的目标，历史中的每次切换都承接上一个启用版本。 |
| `ValidTransitions` | 只有通过门禁且父版本匹配的候选才能发布。回滚只能切换到本任务曾启用的另一个版本。 |
| `NoStaleCommit` | 每条成功记录都基于该任务提交前的最新修订号。两个基于同一修订号的请求最多成功一个。 |

模型将门禁结果作为输入，将数据库事务抽象为一次原子提交。迁移配对、评分计算、权限与数据库隔离级别由应用测试覆盖或另行建模。TLC 的结果限于上述状态空间。

## 运行模型检查

安装 Java，从 [TLA+ v1.8.0 发布页](https://github.com/tlaplus/tlaplus/releases/tag/v1.8.0) 获取 `tla2tools.jar`，把它的绝对路径设为 `TLA2TOOLS_JAR`。在 PowerShell 中从仓库根目录执行。

```powershell
Push-Location formal
try {
    $tlcOptions = @('-workers', '1', '-noGenerateSpecTE')
    java -cp $env:TLA2TOOLS_JAR tlc2.TLC @tlcOptions -metadir ../.local/tlc/version-only -config ReleaseWorkflowVersionOnly.cfg ReleaseWorkflow.tla
    java -cp $env:TLA2TOOLS_JAR tlc2.TLC @tlcOptions -metadir ../.local/tlc/revision -config ReleaseWorkflow.cfg ReleaseWorkflow.tla
    java -cp $env:TLA2TOOLS_JAR tlc2.TLC @tlcOptions -metadir ../.local/tlc/stale -config ReleaseWorkflowVersionOnly.cfg -inv NoStaleCommit ReleaseWorkflow.tla
}
finally {
    Pop-Location
}
```

前两次检查应成功结束。第一条模拟旧版只比较版本号的行为，第二条模拟当前同时比较版本与修订号的实现。第三条对旧版模型检查 `NoStaleCommit`，预期失败并输出反例。

反例中，两个请求都从 `v1` 开始发布 `v2`。其中一个先成功，随后同一任务回滚到 `v1`。另一个旧请求恢复执行时，版本号又匹配了，因此也能提交。现在每次成功发布或回滚都会在同一事务内递增修订号，旧请求会因修订号已变化被拒绝。 [发布与回滚实现](../storage.py)

## 运行并发回归测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_release_concurrency.py -v
```

测试在独立的 SQLite 文件上运行，让两个真实事务在条件更新前会合。测试覆盖两个候选同时发布、发布与回滚竞争，以及等待中的发布请求经历一次发布和回滚后恢复执行。Web 回归测试另行检查复用旧发布表单和旧回滚表单时会被拒绝。
