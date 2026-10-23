# 批量镜像迁移汇总报告模板

本模板定义 `batch_migrate.py` 生成的 `build_reports/summary.md` 的结构，以及对应的 `build_reports/summary.json` 的字段约定。
测试方案"汇总报告验证"节依赖本模板进行格式合规检查。

---

## 1. 报告写入规则

- 批量迁移所有任务终态确认后，串行写入 `build_reports/summary.json` 和 `build_reports/summary.md`。
- 报告只记录实际执行结果，不读取中间日志推断结果。
- `summary.json` 必须可解析，数值和布尔值不得写成字符串。
- `summary.md` 为人类可读的 Markdown，内容与 `summary.json` 一致。
- 路径使用任务实际绝对路径；时间使用 ISO 8601。
- 状态一致性：`total = success + failed + blocked + timeout + cancelled + skipped`（blocked/timeout/cancelled/skipped 可为 0）。

---

## 2. summary.json 结构

### 2.1 顶层字段

```json
{
  "total": 7,
  "states": {
    "SUCCESS": 5,
    "FAILED": 1,
    "BLOCKED": 0,
    "TIMEOUT": 0,
    "CANCELLED": 1,
    "SKIPPED": 0
  },
  "projects": [ /* 见 2.2 */ ],
  "timestamp": 1700000000.0
}
```

- `total`: 等于 `projects` 数组长度。
- `states`: 键为终态枚举（`TaskState.terminal == True`：`SUCCESS` / `FAILED` / `BLOCKED` / `TIMEOUT` / `CANCELLED` / `SKIPPED`），值为对应数量。
- `total` 必须等于 `states` 各值之和。
- `timestamp`: Unix 时间戳（`time.time()`）。

### 2.2 projects 条目

每个任务一个条目，字段来自 `SingleImageTask.to_dict()`（即 `dataclasses.asdict`）加上 `write_summary()` 注入的 `resource_observation` 和条件 `archive`：

```json
{
  "task_id": "<task_id>",
  "source_image": "<源 x86_64 镜像>",
  "target_image": "<目标 arm64 镜像>",
  "migration_mode": "IMAGE_MIG_SKILLSET | IMAGE_RECONSTRUCTION",
  "dockerfile_path": "<Dockerfile 路径 | null>",
  "build_context": "<构建上下文路径 | null>",
  "collected_data_path": "<采集产物路径 | null>",
  "test_requirement": "<测试要求 | null>",
  "host_ports": ["<端口字符串>"],
  "state": "SUCCESS | FAILED | BLOCKED | CANCELLED | TIMED_OUT",
  "attempts": 3,
  "failure_reason": "<失败时必填；成功时省略或 null>",
  "intervention": "<干预记录 | null>",
  "retry_at": 0.0,
  "validation_ports": ["<端口/协议字符串>"],
  "build_context_workspace": "<工作区路径 | null>",
  "builder_name": "<Buildx builder 名 | null>",
  "resource_observation": {
    "scope": "宿主机运行期间可观察的资源快照；...",
    "peak": {},
    "container_peaks": {},
    "budget_suggestion": {},
    "events": []
  },
  "archive": { /* 仅非 SUCCESS 终态任务包含，见 2.3 */ }
}
```

- `source_image` → `target_image`: 源→目标映射（测试方案"每个镜像的源->目标"验证项）。
- `migration_mode`: 迁移方式（测试方案"迁移方式"验证项）。
- `state`: 终态。键为 `TaskState` 枚举值，仅 `terminal=True` 的状态出现在 `states` 统计中。
- `attempts`: 尝试次数。
- `failure_reason`: 失败时必填，从流程性/技术性失败原因枚举中取值（测试方案"失败原因"验证项）。
- `resource_observation`: 控制器注入的资源快照，含峰值、容器峰值、预算建议和事件。
- `dockerfile_path` / `build_context` / `collected_data_path`: 场景相关路径，有 Dockerfile 场景填前两者，无 Dockerfile 场景填第三者。
- `host_ports` / `validation_ports`: 用户声明的固定端口和控制器记录的动态端口。
- `builder_name`: 任务专属 Buildx builder 名称。

### 2.3 archive 字段（失败任务归档）

仅 `state != SUCCESS` 且 `state.terminal == True` 时包含：

```json
{
  "archive": {
    "manual_intervention_guide": "<task_dir>/manual-intervention-guide.json | null",
    "task_final_result": "<task_dir>/task-final-result.json | null",
    "logs": {
      "stdout": "<task_dir>/logs/agent-attempt-N.stdout.log",
      "stderr": "<task_dir>/logs/agent-attempt-N.stderr.log"
    },
    "validation_dir": "<task_dir>/validation | null"
  }
}
```

- 所有路径必须指向任务实际目录下的真实文件/目录；不存在时为 `null`。
- 日志路径引用最后一次尝试的输出。

---

## 3. summary.md 结构

Markdown 报告分为以下节，内容与 `summary.json` 对应：

### 3.1 标题

```markdown
# 批量镜像迁移汇总报告
```

### 3.2 总体统计

```markdown
## 总体统计

| 指标 | 数量 |
|------|------|
| 总任务数 | 7 |
| SUCCESS | 5 |
| FAILED | 1 |
| CANCELLED | 1 |
```

### 3.3 逐任务详情

```markdown
## 逐任务详情

| # | 任务ID | 源镜像 | 目标镜像 | 迁移方式 | 状态 | 尝试次数 | 失败原因 |
|---|--------|--------|----------|----------|------|----------|----------|
| 1 | task-1 | x86/image:latest | arm64/image:latest | IMAGE_MIG_SKILLSET | SUCCESS | 1 | - |
| 2 | task-2 | x86/app:latest | arm64/app:latest | IMAGE_MIG_SKILLSET | FAILED | 3 | STALLED |
```

- 每个 `projects` 条目一行。
- 源→目标、迁移方式、状态、失败原因齐全。

### 3.4 失败任务归档（仅有失败任务时出现）

```markdown
## 失败任务归档

### task-2

- 人工交接文件: `/run-dir/tasks/task-2/manual-intervention-guide.json`
- 终态结果文件: `/run-dir/tasks/task-2/task-final-result.json`
- stdout 日志: `/run-dir/tasks/task-2/logs/agent-attempt-3.stdout.log`
- stderr 日志: `/run-dir/tasks/task-2/logs/agent-attempt-3.stderr.log`
- 证据目录: `/run-dir/tasks/task-2/evidence`
```

- 所有路径必须可访问（文件/目录存在）。

### 3.5 页脚

```markdown
---
报告生成时间: 2024-01-15T10:30:00+0800
```

---

## 4. 汇总校验规则

1. `total = sum(states.values())`（含 SUCCESS/FAILED/BLOCKED/TIMEOUT/CANCELLED/SKIPPED）
2. `len(projects) == total`
3. 每个任务的 `state` 来自对应单项目报告 `tasks/<task_id>/build_reports/<task_id>.json`，不根据日志重新推断
4. 非成功终态任务的 `failure_reason` 必须非空
5. `archive` 中的路径必须指向存在的文件/目录（不为 `null` 时）
6. 汇总仅在所有任务终态确认后串行写入
