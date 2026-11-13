# 批量镜像迁移汇总报告模板

本模板定义 `batch_migrate.py` 生成的 `build_reports/summary.json` 与 `build_reports/summary.md` 契约。单镜像如需总览也可使用同一结构、`total=1`；经确认的降级模式由实际执行方按同一契约生成，并标明执行来源，不冒称脚本控制器生成。

---

## 1. 报告写入规则

- 正常运行且全部任务进入终态后，控制器以各任务的 `tasks/<task_id>/task-final-result.json` 为事实来源，读取同一终态快照生成 `projects`，再从 `projects` 统计 `states`、`rollup` 和 `total`；不从日志推断终态。确认时跳过或启动失败的任务若尚无终态文件，先原子写入再读取。终态文件无效时不得发布汇总。
- Worker 的 `tasks/<task_id>/build_reports/<task_id>.json` 是单项目执行报告，其 `status` 只有 `SUCCESS` / `FAILED`，用于证据和成功校验，不直接充当控制器的六态 `state`。未产生 Worker 报告的任务仍可能有控制器终态，不得伪造 Worker `FAILED` 报告。
- 控制器从同一份 `summary_data` 串行生成 JSON 和 Markdown，分别使用临时文件及原子替换写出。两文件分别原子写入，并非跨文件事务；写入失败时应核对是否遗留旧报告。
- 异常或中断只保存最新 `state.json`，不新发布本次最终 `summary.json` / `summary.md`，即使中断时最后一个任务刚变成终态。运行目录中若有旧汇总，不得把它当作本次中断后的最终结果。
- JSON 必须可解析，数值和布尔值不得写成字符串；路径以实际运行目录与存在的工件为准。
- `summary.json.timestamp` 是 Unix 时间戳（秒，数值）；`summary.md` 页脚将同一时间转为本地时区的 ISO 8601 格式。场景单项目报告的时间格式见各场景模板。

---

## 2. summary.json 结构

### 2.1 顶层字段

以下示例中的 `projects` 为关键字段节选，实际条目还包含终态快照字段及资源观测等，见 2.2；其统计与第 3 节 Markdown 示例对应。

```json
{
  "total": 3,
  "states": {
    "SUCCESS": 1,
    "FAILED": 0,
    "BLOCKED": 1,
    "TIMEOUT": 0,
    "CANCELLED": 0,
    "SKIPPED": 1
  },
  "rollup": {
    "success": 1,
    "failed": 1,
    "cancelled": 0,
    "skipped": 1
  },
  "projects": [
    {
      "task_id": "task-1",
      "agent_session_id": "session-1",
      "source_image": "registry.example/app-amd64:1.0",
      "target_image": "registry.example/app-arm64:1.0",
      "migration_mode": "dockerfile",
      "state": "SUCCESS",
      "execution_outcome": "SUCCESS",
      "attempts": 1,
      "failure_reason": null
    },
    {
      "task_id": "task-2",
      "source_image": "registry.example/api-amd64:1.0",
      "target_image": "registry.example/api-arm64:1.0",
      "migration_mode": "image_reconstruction",
      "state": "BLOCKED",
      "execution_outcome": "FAILED",
      "attempts": 1,
      "failure_reason": "AGENT_EXIT_1",
      "archive": {
        "manual_intervention_guide": "/work/batch/tasks/task-2/manual-intervention-guide.json",
        "task_final_result": "/work/batch/tasks/task-2/task-final-result.json",
        "logs": {
          "stdout": "/work/batch/tasks/task-2/logs/agent-attempt-1.stdout.log",
          "stderr": null
        },
        "validation_dir": "/work/batch/tasks/task-2/validation"
      }
    },
    {
      "task_id": "task-3",
      "source_image": "registry.example/job-amd64:1.0",
      "target_image": "registry.example/job-arm64:1.0",
      "migration_mode": "dockerfile",
      "state": "SKIPPED",
      "execution_outcome": null,
      "attempts": 0,
      "failure_reason": null,
      "archive": {
        "manual_intervention_guide": null,
        "task_final_result": "/work/batch/tasks/task-3/task-final-result.json",
        "logs": {"stdout": null, "stderr": null},
        "validation_dir": "/work/batch/tasks/task-3/validation"
      }
    }
  ],
  "merged_duplicates": [
    {"kept_task_id": "task-1", "merged_task_id": "task-duplicate"}
  ],
  "timestamp": 1700000000.0
}
```

- `projects`：每个去重后任务对应一个控制器终态快照；快照中的 `state`、`execution_outcome`、尝试次数和原因不得从 Worker 报告或日志重算。
- `states`：分别统计 `SUCCESS`、`FAILED`、`BLOCKED`、`TIMEOUT`、`CANCELLED`、`SKIPPED` 六个控制器终态，零计数也保留。
- `rollup`：`success = SUCCESS`；`failed = FAILED + BLOCKED + TIMEOUT`；`cancelled = CANCELLED`；`skipped = SKIPPED`。`states` 是展开明细，不应与 `rollup` 再相加。
- `total = len(projects) = sum(states.values()) = sum(rollup.values())`。
- `merged_duplicates`：记录重复迁移输入被合并的 `kept_task_id` 和 `merged_task_id`；没有时为 `[]`，被合并项不进入 `projects` 或 `total`。
- `timestamp`：`time.time()` 产生的 Unix 秒数；示例为 `1700000000.0`。

### 2.2 projects 条目

任务条目以 `task-final-result.json` 的 `SingleImageTask.to_dict()` 快照为基础；控制器可补充 `agent_session_id`、`resource_observation`，非成功终态还补充 `archive`。场景模式使用任务输入中的值，例如 `dockerfile`、`dockerfile_migration` 或 `image_reconstruction`，不要与 Worker 报告的 `migration_mode` 枚举混淆。以下 `intervention` 和 `budget_suggestion` 仅展示部分字段，实际内容以工件为准。

```json
{
  "task_id": "task-2",
  "source_image": "registry.example/api-amd64:1.0",
  "target_image": "registry.example/api-arm64:1.0",
  "migration_mode": "image_reconstruction",
  "dockerfile_path": null,
  "build_context": null,
  "collected_data_path": "/work/collection/api.json",
  "test_requirement": "run smoke test",
  "host_ports": [],
  "state": "BLOCKED",
  "attempts": 1,
  "failure_reason": "AGENT_EXIT_1",
  "intervention": {"problem": "AGENT_EXIT_1"},
  "retry_at": 0.0,
  "validation_ports": ["docker_dynamic_at_container_start"],
  "build_context_workspace": "/work/batch/tasks/task-2/build_context",
  "builder_name": "imgmig-task-2",
  "execution_outcome": "FAILED",
  "resource_observation": {
    "scope": "宿主机运行期间可观察的资源快照；容器峰值来自 docker stats，未采样到时会明确记录而不推断。",
    "peak": {},
    "container_peaks": {},
    "budget_suggestion": {"available": false},
    "events": [],
    "sampling_series": "/work/batch/metrics/resource-metrics.jsonl"
  },
  "archive": {
    "manual_intervention_guide": "/work/batch/tasks/task-2/manual-intervention-guide.json",
    "task_final_result": "/work/batch/tasks/task-2/task-final-result.json",
    "logs": {"stdout": "/work/batch/tasks/task-2/logs/agent-attempt-1.stdout.log", "stderr": null},
    "validation_dir": "/work/batch/tasks/task-2/validation"
  }
}
```

- `state`：只能是六种控制器终态之一，超时拼写为 `TIMEOUT`。`execution_outcome` 是应用干预策略前控制器记录的原始执行结果，如 `SUCCESS`、`FAILED`、`TIMEOUT` 或 `CANCELLED`；启动前跳过或启动失败时可能为 `null`，旧记录也可能没有该字段。不得用 `state` 反推原始结果。
- 例如 `block` 策略可产生 `state=BLOCKED`、`execution_outcome=FAILED`；`skip` 策略可产生 `state=SKIPPED`、`execution_outcome=FAILED`。取消不会被这两种策略改写为阻塞或跳过；如果重试被安排，则先进入非终态 `RETRY_WAIT`。
- `failure_reason` 保留快照中的实际原因，控制器原因可包括 `AGENT_EXIT_1`、`TASK_SETUP_FAILED: ...` 等；未启动且确认跳过时可为 `null`。不得将 Worker `FAILED` 报告所需的失败原因枚举强加给所有控制器终态，也不得为缺失的原因编造证据。
- `test_status=waived` 是 Worker 报告中功能测试被用户豁免，与任务 `state=SKIPPED`（整个任务未执行）不同层次；满足用户允许跳过、说明原因及其他成功校验后，任务仍可为 `SUCCESS`。
- `host_ports` 是用户声明的固定端口；`validation_ports` 可记录端口/协议，或保存 `docker_dynamic_at_container_start` 策略标记。动态分配的实际端口以任务执行状态记录为准。
- `resource_observation` 为控制器补充的资源观测；`sampling_series` 是采样序列的约定路径，不等于归档中已验证存在的工件。会话 ID 仅在可提取到时出现。输入的 `source`、`allowed_candidates` 按实际情况可选保留。

### 2.3 archive 字段（非成功终态归档）

所有 `state != SUCCESS` 的终态条目均附 `archive`，包含 `manual_intervention_guide`、`task_final_result`、`logs.stdout`、`logs.stderr`、`validation_dir`。标题虽为“失败任务归档”，也包括阻塞、超时、取消和跳过。

- `task_final_result` 指向已读取的终态文件；交接文件和 `validation_dir` 仅在文件或目录实际存在时填路径，否则为 `null`。例如启动前跳过通常没有人工交接文件。
- stdout/stderr 优先使用交接证据或实际执行句柄记录的路径；无记录时可按快照中的尝试次数回退到对应日志文件。只填实际存在的文件，未生成或找不到时为 `null`，不得虚构路径。
- Markdown 仅输出非空路径；验证目录的标签为“构建与验证记录目录”，对应 `validation_dir`，不是 `evidence` 目录。

---

## 3. summary.md 结构

以下为第 2.1 节同一份 `summary_data` 在 `+0800` 本地时区下的输出示例。状态明细按状态名排序；无合并重复项时不显示对应统计行。非成功任务的缺失工件不会显示为 `null`。

```markdown
# 批量镜像迁移汇总报告

## 总体统计

| 指标 | 数量 |
|------|------|
| 总任务数 | 3 |
| 已合并重复任务（不计入总数） | 1 |
| 成功 | 1 |
| 失败/阻塞/超时 | 1 |
| 已取消 | 0 |
| 已跳过 | 1 |

### 状态明细（已计入上述汇总）

| 状态 | 数量 |
|------|------|
| BLOCKED | 1 |
| CANCELLED | 0 |
| FAILED | 0 |
| SKIPPED | 1 |
| SUCCESS | 1 |
| TIMEOUT | 0 |

## 逐任务详情

| # | 任务ID | Agent Session | 源镜像 | 目标镜像 | 迁移方式 | 状态 | 执行结果 | 尝试次数 | 失败原因 |
|---|--------|--------------|--------|----------|----------|------|----------|----------|----------|
| 1 | task-1 | session-1 | registry.example/app-amd64:1.0 | registry.example/app-arm64:1.0 | dockerfile | SUCCESS | SUCCESS | 1 | - |
| 2 | task-2 | - | registry.example/api-amd64:1.0 | registry.example/api-arm64:1.0 | image_reconstruction | BLOCKED | FAILED | 1 | AGENT_EXIT_1 |
| 3 | task-3 | - | registry.example/job-amd64:1.0 | registry.example/job-arm64:1.0 | dockerfile | SKIPPED | - | 0 | - |

## 失败任务归档

### task-2

- 人工交接文件: `/work/batch/tasks/task-2/manual-intervention-guide.json`
- 终态结果文件: `/work/batch/tasks/task-2/task-final-result.json`
- stdout 日志: `/work/batch/tasks/task-2/logs/agent-attempt-1.stdout.log`
- 构建与验证记录目录: `/work/batch/tasks/task-2/validation`

### task-3

- 终态结果文件: `/work/batch/tasks/task-3/task-final-result.json`
- 构建与验证记录目录: `/work/batch/tasks/task-3/validation`

---
报告生成时间: 2023-11-15T06:13:20+0800
```

逐任务表中无会话 ID、执行结果或失败原因时显示 `-`。只有存在非成功终态的归档时才显示“失败任务归档”节；其中每个非空路径分别对应 JSON 的 `archive` 字段。

---

## 4. 汇总校验规则

1. 所有任务均为控制器终态，并逐一读取合法的 `task-final-result.json`；`projects` 保留这些快照中的状态、执行结果、尝试次数和原因。
2. `len(projects) = total = sum(states.values()) = sum(rollup.values())`；`rollup` 严格按第 2.1 节映射，重复合并项不计入任务总数。
3. Worker 的 `status` 与控制器 `state` 属于不同层次，不要求完全一致；无 Worker 报告时不得虚构报告，`execution_outcome` 可为 `null`。
4. 非成功终态包含 `archive`；非空归档文件和目录须实际存在，缺失项为 `null` 并从 Markdown 省略。`failure_reason` 保留真实值或 `null`，不得为跳过等任务编造失败原因。
5. `summary.md` 的统计、状态明细、逐任务表和归档均取自与 JSON 相同的 `summary_data`；JSON 使用 Unix 秒数，Markdown 页脚使用对应的本地 ISO 8601 时间。
6. 仅正常运行完成且所有任务终态后发布最终汇总；异常或中断以 `state.json` 记录当前状态，不新发布最终汇总。
