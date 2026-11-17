# 恢复与交付

- [阶段 4 执行与组件验收](#阶段-4-执行与组件验收)
  - [修复与恢复](#修复与恢复)
- [阶段 5 结果交付](#阶段-5-结果交付)

## 阶段 4 执行与组件验收

### 修复与恢复

#### 暂停后定位

回到原目标环境。将 `FRESH_INSTALL_CLI` 设为 `scripts/fresh_install.py` 的实际绝对路径，`TASK_ID` 设为原任务 ID。读取查询结果中的计划、状态和日志路径。

```bash
python3 "$FRESH_INSTALL_CLI" status --task-id "$TASK_ID" --summary
```

| 查到的状态 | 继续方式 |
| --- | --- |
| `execution_active=true` | 执行器持有本任务锁，查看现有运行进度并等待结果 |
| 执行器已停止且有检查点 | 已完成时交付本轮证据。未完成时先核对进程、日志及已发生的文件、配置或服务变更，再预览恢复。 |
| 尚无检查点 | 从材料分析、已展示结果、用户确认或计划继续。进入计划前核对当前分析确认 |

执行器退出后，某条命令可能仍在运行或已部分写入。依据实际进程和结果核实中断步骤，确认可以重试后才使用 `--retry-interrupted`。

缺少当前的输入分析确认时，用原任务 ID 按 `references/intake.md` 完成确认，生成当前计划后再核对检查点。

#### 修复并恢复

1. 读取本轮状态、日志和预算，核对缺件、依赖、配置、权限、业务冲突及已发生的系统变更。需要补件或处理下载问题时，按 `references/deployment-and-verification.md` 的“介质获取与补件”交接。
2. 用 `resume-preview` 返回的 `checkpoint_plan_file` 对照原计划，按 `changed_fields` 定位差异。保留成功步骤及其变量引用，修改未完成动作或增加独立修复步骤。新步骤放在本组件最后一个成功步骤之后、使用其产出的步骤之前。
3. 源码或制品变化时，按 `references/planning.md` 的“组件准备与适配”编制重建和发布步骤。将 `PLAN_FILE` 设为待恢复计划的绝对路径，先预览。

```bash
python3 "$FRESH_INSTALL_CLI" resume-preview --plan "$PLAN_FILE"
```

预览通过后启动新一轮。

```bash
python3 "$FRESH_INSTALL_CLI" execute --plan "$PLAN_FILE" --yes --resume
```

- 恢复沿用任务标识、目标、输入、冻结的工具配置及剩余预算。保留成功步骤的定义、环境、工作目录、依赖和顺序。执行器核对其保留产物，跳过成功步骤并重新验收。预览发现 `RESUME_OUTPUT_MISSING` 时，按 `missing_outputs` 恢复缺失文件，或在同一组件的未完成阶段加入声明该产物的修复步骤。
- 步骤为 `INTERRUPTED` 或执行器已停止且步骤仍为 `RUNNING` 时，先核对进程及已发生的变更。确认可以重试后，在预览和恢复命令中均加上 `--retry-interrupted`。产物路径依赖任务环境变量时，预览与执行使用同一 `--env-file`。
- 执行器维护检查点和历史快照。移除的非成功步骤归档到 `retired_steps`，同 ID 重试保留 `history`。当前结果以本轮计划和证据为准。
- 组件部署目录属于确认范围。目录变化时，核对已成功步骤及其实际变更，再审阅调整后的范围。

#### 验收条件纠错

保留原检查点及其运行快照。未执行或已失败的探针可以提交等价的测量纠错，并以实测证据校验原验收条件。前置步骤失败导致探针未执行时，可直接取证。接口实际行为偏离约定时，优先修复服务并重新验收。

- 同一图片接口的格式或查询参数有误时，保持协议、主机、端口、路径及状态码一致，保留或提高原最小字节要求。
- 直接 `--version` 或 `-version` 验收可用真实输出修正 `version_regex`，保持原命令、其他检查字段和完整期望版本。
- 命令或版本探针采用了错误测量命令时，在同一目标和上下文下只调整 `argv`，保留返回码、输出断言或精确期望版本以及其他检查字段。为同一待证实事实选择只读的实际取证命令。
- 上一轮尚未通过的命令或版本检查若仅更换同名程序的路径，可指向当前组件已声明的任务内产物。命令参数、环境及其余检查字段保持一致。用 `resume-preview` 核对 `relocated_checks`。
- 同一验收需要等新增的重建或发布步骤时，在 `after_steps` 追加生产者，保留原生产者和断言。

前三种纠错用 `probe` 保存成功证据。`CANDIDATE_PLAN`、`COMPONENT_ID` 和 `CHECK_ID` 分别是候选计划绝对路径、组件 ID 和检查 ID。`EVIDENCE_FILE` 为 `$TASK_ROOT/work/` 内的证据绝对路径。

只调整 `argv` 时，先用 `review` 展示取证命令。经用户同意后用 `confirm-scope` 记录授权，再给 `probe` 加 `--run-command`。该命令在任务锁内运行单个检查。

```bash
python3 "$FRESH_INSTALL_CLI" probe --plan "$CANDIDATE_PLAN" \
  --component "$COMPONENT_ID" --check "$CHECK_ID" --out "$EVIDENCE_FILE"
```

用 `SOURCE_REF` 和 `CORRECTION_REASON` 记录实际证据来源及纠错理由。

```bash
python3 "$FRESH_INSTALL_CLI" record-probe-correction --plan "$CANDIDATE_PLAN" \
  --component "$COMPONENT_ID" --check "$CHECK_ID" --evidence-file "$EVIDENCE_FILE" \
  --source-ref "$SOURCE_REF" --reason "$CORRECTION_REASON"
```

随后预览并恢复。保留候选探针 JSON、实际命令日志和原执行轮快照。恢复时重新核对证据，按纠正后的测量方式验收。

实际验收标准确需调整时，用 `review` 展示 `acceptance_changes` 中的原条件、拟用条件、原因和业务影响。取得针对变更的回复后，按 `references/planning.md` 的“审阅与授权”运行 `confirm-scope`，并附加 `--acceptance-change "$COMPONENT_ID/$CHECK_ID"`，沿用实际检查 ID。审批绑定当前检查点和两份检查定义，恢复轮记录实际采用的变更。

## 阶段 5 结果交付

### 获取结果汇总

每轮 `execute` 写入终态时生成 `$TASK_ROOT/runs/<run_id>/summary.md`，最近结束的一轮同步到 `$TASK_ROOT/work/reports/summary.md`。执行失败、预检阻塞或等待用户的轮次也生成汇总。

执行或查询时加上 `--summary`，从返回的 `summary_file` 取得实际文件。向用户提供该文件，说明已完成范围、访问方式、阻塞和待验收事项。深入排查使用同一执行轮的 `result.json`、`delivery_file` 和进度日志。

| `completion` | 含义 |
| --- | --- |
| `COMPLETE` | 执行成功，全部验收完成。 |
| `PARTIAL` | 可执行范围通过。按 `pending_acceptance` 报告暂缓或待人工验收项。 |
| `NOT_COMPLETED` | 执行失败、中断、阻塞或等待用户。 |

### 登记客户端访问

客户端入口初始为 `PENDING_MANUAL`。收到用户从实际客户端验证对应方法和地址的回复后，设置 `RUN_ID`、`ACCESS_ENTRY`、`RESPONSE_FILE` 和 `RESPONSE_REF`，分别对应本轮 ID、入口序号、任务内回复文件的绝对路径和回复引用。

从 `status --summary` 取 `successful_run_id`，用于登记当前成功轮。访问失败时，按 `references/deployment-and-verification.md` 的“浏览器与客户端访问”排查。

```bash
python3 "$FRESH_INSTALL_CLI" confirm-access --task-id "$TASK_ID" --run-id "$RUN_ID" \
  --entry "$ACCESS_ENTRY" --response-file "$RESPONSE_FILE" --response-ref "$RESPONSE_REF"
```

### 登记人工业务验收

用户已完成业务操作或核实扫描通知并明确确认结果时，将 `OUTCOME_ID` 设为结果汇总中对应 `PENDING_MANUAL` 事项的编号，引用实际测试或核对反馈。

```bash
python3 "$FRESH_INSTALL_CLI" confirm-outcome --task-id "$TASK_ID" --run-id "$RUN_ID" \
  --outcome "$OUTCOME_ID" --response-file "$RESPONSE_FILE" --response-ref "$RESPONSE_REF"
```

两类确认写入本轮 `client-acceptance.json`，同时更新 `summary_file`。通过 `result.json` 和 `delivery.json` 查阅服务端执行时的原始证据。

通过 `run_id`、`previous_run_id` 和时间定位本轮证据。验收通过后的变更也进入明确计划和新执行轮，保留已有交付记录。
