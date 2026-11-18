# 报告摘要与批量取证

完整 JSON 和日志是证据，默认不全文打印。先查概况，再按当前问题取证；不为减少输出截断完整证据。

## 1. 概况与分页

```bash
ai-migration php-arm-migration summarize --report "$WORK_DIR/reports/scan-after.json"
ai-migration php-arm-migration summarize --report "$WORK_DIR/reports/scan-after.json" \
  --kind FFI_CALL --project-root "$PROJECT_ROOT" --context-lines 3 --limit 20 --offset 0
```

- `summarize --report` 读取 PHP 扫描/检查报告：`scan-before.json`、`scan-after.json`、`lint-final.json`、`artifacts-scan.json`。`--kind` 用扫描 signal 名，如 `X86_MARKER`、`ARCH_BRANCH`、`FFI_CALL`、`EXTERNAL_EXEC`、`NATIVE_LOAD`。
- 默认最多 20 项、16 KiB；limit 为 1..100。16 KiB 字节预算会静默把返回页缩到 `--limit` 以下（工具弹项直到编码结果放得下；单条超预算则报错），有效页 = `min(limit, 字节预算可容纳数)`；单条过大时收窄 `--kind` 或减小 `--context-lines`。返回 next_offset 时按该值续查，null 表示本次筛选已展示完；next_offset 反映实际返回数，续查不重复。kind_counts 只展示最多 30 类，完整事项仍可分页；数量为 0 不代表全部检查通过，应结合覆盖和状态。
- `kind_counts`（summarize）与 `project.signal_groups`（scan）计数口径不同，勿期望一致：`kind_counts` 计去重观察（相同 `(kind,file,line,...)` 折叠为一条）；`signal_groups` 计 findings 中原始正则匹配出现次数（含同行不同信号多次匹配，且受 `--max-findings` 上限截断）。前者反映待复核条目数，后者反映命中量。
- 传 project-root 时批量取当前文件的上下文，默认前后各 3 行；超长行只缩短展示。越界路径/链接不读取，二进制/归档成员不编造行号。源码指纹变化时提示重新扫描。
- environment 只展示标签数量；composer、binaries 展示问题和数量，完整原生明细保留在原报告。日志可直接传 .log/.txt，返回错误/告警行；需要进一步上下文时只读取相关区段，不重复整份堆栈。
- 先按 signal、包、文件与相同调用模式分组，同类可共享调查依据，但保留每个位置。注释、字符串、测试或 vendor 只能辅助判断，不自动判为无风险。
- PHP 的 review_key 包含文件内容、信号位置、环境和 Composer 输入依据。只有键与调用/配置上下文均未变化的复核才可沿用；环境未观察、动态调用或相关外部输入变化时重新调查。最终完整扫描、语法及产物检查仍执行。
- 不采集、汇总或估算任务性能、阶段耗时、token 消耗和费用（见 [全局规则](../SKILL.md#2-全局规则各阶段通用)）。

## 2. 依赖与构建摘要

summarize 也可批量取证 Composer 与构建状态：

- 读取 `scan-after.json` 的 composer、binaries 字段：锁定包版本、实际安装目录、autoload 索引、installed.json 一致性、原生文件格式/架构与未解包归档。结构 PARSED/PASS 不表示锁一致或依赖完整，需对照实际安装文件和哈希。
- 读取 `build-jobs/<job_id>/status.json` 的 state 与真实 command_exit_code；管理调用返回 0 不能替代构建或产物验证。完整状态文件可用 `summarize --report` 查看 state、reason 与退出码。
- 构建日志（`logs/build-*.log`）传 summarize 提取错误/告警行；build-job 自身提供最多 4 KiB 合并状态，不要同时反复 tail/ps。失败后先提取关键错误与上下文，再针对缺口调查。
- 日志默认错误优先、合并相同诊断展示，保留次数与行号和必要上下文；positions_display_truncated 只限制展示，完整原日志不丢弃。0 errors 不作为失败证据；同一条堆栈不反复全文打印。
- summarize 的输入参数固定为 `--report`，不与 `render-report --input` 混用。

最终报告依据有效问题记录和证据汇总，过程文件仅保留决定、状态和链接，不重新叙述完整调查。

## 3. 覆盖缺口恢复

扫描 `coverage` 中出现以下状态时按对应方式补齐，不当作完整通过：

| 状态 | 含义 | 恢复方式 |
|---|---|---|
| `SIGNALS_TRUNCATED` | 单文件命中达到信号上限（默认 300）被截断 | 重跑 `scan --max-findings N`（如 2000）上调单文件/全局信号上限，恢复被截断信号；上限是单文件级 |
| `DECODE_REPLACEMENT` | 文件非合法 UTF-8，已用 `errors='replace'` 读取 | `--max-findings` 不解决；Agent 用正确编码（GBK/BIG5 等）直接读取该文件手工调查，工具在 `skipped_code_files` 记录该状态 |
| `TOO_LARGE` | 单文件超过 512 KiB 读上限 | Agent 直接读取该文件相关区段调查，不绕过 |
| `READ_FAILED` | OS 读取错误 | 核对权限/路径/文件状态后由 Agent 读取，保留错误依据 |
| `BINARY_CONTENT` | 含 NUL，判为二进制 | 按二进制/归档成员处理，不编造行号 |

`signals_truncated` 为 true 时至少有一文件被截断，应按 `coverage` 逐文件定位并用 `--max-findings` 重扫受影响文件。编码类缺口（`DECODE_REPLACEMENT`）需 Agent 直读，无工具 flag 可自动恢复。