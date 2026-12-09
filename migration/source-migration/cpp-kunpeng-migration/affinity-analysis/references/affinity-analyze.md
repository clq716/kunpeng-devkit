# 阶段 4.1.5：Affinity Analyze 专项分析

本文档描述阶段 4 内部的专项分析步骤：在 DevKit 扫描完成后、源码适配开始前，分析 `PROJECT_ROOT` 中三类内存及数据对齐问题，输出分析报告。

**执行方式**：阶段 4 的内部步骤，由主 agent 按 `source-migration-scan.md` 4.1.5 节的指引直接执行。不拉起子 agent，不新增迁移阶段，不向用户提问。

**输入参数**（与其他模块一致）：

- `PROJECT_ROOT`：源码副本目录。本步骤只读，不修改其中任何文件。
- `WORK_DIR`：任务工作目录。
- `SKILL_DIR`：affinity-analysis Skill 根目录；性能对齐组与架构适配组、并发内存组同级整合（脚本在 `$SKILL_DIR/scripts/`，细则在本 `references/` 目录，Schema 与模板在 `$SKILL_DIR/assets/`）。

用户单独要求分析某个项目的页大小、CacheLine 或 packed 原子操作问题时，也可以直接执行本文档；此时 `PROJECT_ROOT`、`WORK_DIR` 从用户提示词获取，未提供则向用户询问。

---

## 1. 分析范围

| 规则编号 | 问题 | 细则 | 本步骤之后的处理 |
| --- | --- | --- | --- |
| `PORT-PAGESIZE-001` | 页大小硬编码 | [r1-pagesize.md](r1-pagesize.md) | 满足修改准入的条目由 4.2.8 修改 |
| `PORT-CACHELINE-004` | CacheLine 大小硬编码 | [r2-cacheline.md](r2-cacheline.md) | 不修改源码；目标机实测有 128B 时展示固定 64B 位置清单和提示 |
| `PORT-PACKED-005` | packed 结构体与原子操作混用 | [r3-packed-atomic.md](r3-packed-atomic.md) | 方案 A 满足准入时由 4.2.8 修改；方案 B 只输出建议，等用户批准 |

三个专项各用各的规则判定，互不套用。

## 2. 前置条件

1. 4.1 已正常完成：`$DEVKIT_REPORT_DIR` 和 `$WORK_DIR/reports/devkit_summary.json` 已生成。4.1 失败或被用户中止时，按 `source-migration-scan.md` 4.1 的既有规则处理，不执行本步骤，也不得为了执行本步骤而跳过 4.1。
2. 4.2 尚未开始：本步骤开始时 `PROJECT_ROOT` 中没有任何阶段 4 的源码或构建配置修改。
3. 环境中有 `bash` 和 `python3`（阶段 1 的环境检测脚本已依赖 `python3`）。

用户单独要求执行本文档（不在迁移流程内）时，第 1、2 条不适用；调用方在请求中明确指定了报告或输出目录时，以调用方的指定为准，本文档中的 `$AA_DIR` 相应替换为该目录。

## 3. 执行步骤

### 3.0 采集目标机缓存行参数

在运行本流程的目标机上执行 [r2-cacheline.md](r2-cacheline.md) 第 3 节的查询命令：

```bash
for d in /sys/devices/system/cpu/cpu0/cache/index*; do
  echo "L$(cat "$d/level") $(cat "$d/type") line=$(cat "$d/coherency_line_size")"
done
```

- 命令读取各级缓存的 `level`、`type`、`coherency_line_size`。每层取 Data 或 Unified 一类（Instruction 不计），按 L1、L2、L3 记录实际字节数；同一层有多个 index 时取一个，读不到的层级保留为未知。
- 3.3 把读数填入报告的 `target_cache` 字段：`status` 按三级读全（`collected`）、只读到部分层级（`partial`）、一层都没读到（`unavailable`）填写；`missing_levels` 列未取得的层级；`raw` 原样粘贴命令输出；`collected_at` 写执行命令的时间（带时区的 ISO 8601）；`source` 写 `sysfs`。
- 命令执行失败或没有读到任何层级时不中止本步骤：报告的 `target_cache` 按下面的内容填写，CacheLine 清单按"信息不完整"展示。

  ```json
  {"status": "unavailable", "source": "none", "collected_at": "<带时区的 ISO 8601 时间>", "levels": [], "missing_levels": [1, 2, 3], "raw": ""}
  ```

- 本步骤只读系统信息，不修改 `PROJECT_ROOT`。

### 3.1 收集候选

```bash
AA_DIR="$WORK_DIR/reports/affinity-analyze"
mkdir -p "$AA_DIR"
bash "$SKILL_DIR/scripts/collect_candidates.sh" \
  "$PROJECT_ROOT" "$AA_DIR/candidates" [排除目录...]
```

- 排除目录：用户在迁移请求中给出的排除目录（与传给 DevKit 扫描的相同），写相对 `PROJECT_ROOT` 的路径。脚本另外固定排除 `.git` 和常见构建产物目录。
- 扫描的文件类型：`.c .cc .cpp .cxx .h .hh .hpp .hxx .inl .inc`。
- 退出码：`0` 成功；`2` 参数或 `PROJECT_ROOT` 无效；`3` 输出目录不可写。非 0 时按第 5 节"整体失败"处理。
- 输出（均在 `$AA_DIR/candidates/`）：

| 文件 | 内容 |
| --- | --- |
| `scan_files.txt` | 本次发现的源文件清单 |
| `scan_readable.txt` | 其中成功读取、实际参与搜索的文件 |
| `unreadable_files.tsv` | 未能读取的文件与原因，每行 `文件<TAB>原因` |
| `scan_errors.log` | `find` / `grep` 的错误输出，不再静默丢弃 |
| `candidates_r1.txt` | R1 候选，每行 `P1` 或 `P2`、制表符、`文件:行号:源码行` |
| `r1_p3_skipped.txt` | R1 中被批量跳过的裸数字（如 `char buf[4096]`），只用于审计 |
| `candidates_r2.txt` | R2 候选 |
| `candidates_r3_packed.txt` / `candidates_r3_atomic.txt` | R3 的 packed 声明候选 / 原子操作候选 |
| `scan_coverage.json` | 覆盖统计，同时打印到 stdout |

- 覆盖统计的字段：`files_found`、`files_read`、`files_failed`、`unreadable_files`（对象数组，每项含 `file`、`reason`）、`grep_errors`、`coverage_complete`，以及各专项候选计数和 `excluded_dirs`。
- `coverage_complete` 只在 `files_failed=0` 且 `grep_errors=0` 时为 `true`。为 `false` 时，报告的整体状态不得写成 `completed`：至少受影响的专项记入 `rules_failed`，报告为 `partial`。
- 覆盖统计必须原样抄进报告，不得改写、四舍五入或补零。`scan_coverage.json` **顶层**的 `execution_status` 是候选脚本自身的状态标记，不属于 `scan_coverage` 对象，不抄入（报告的 `execution_status` 按第 4 节填写）。发现脚本输出与源码实际情况不符时，以脚本输出为准并在报告的 `error` 中说明。

候选只是"需要看的位置"，不是结论。

### 3.2 逐专项判定

对每个专项，先读取对应的细则文件，再按细则判定候选，得出 `confirmed`、`suspect`、`excluded` 三种结论之一。

通用要求：

1. 判定必须实际读取候选所在的源码及细则要求的上下文（定义、引用点、调用方），不得只凭候选行的文字下结论。
2. 不得抽样。`candidates_r1.txt` 中的全部 `P1`、`P2` 行，`candidates_r2.txt` 的全部行，以及 R3 按细则配对出的全部组合，都要逐一看过。
3. 候选行与报告结果不是一一对应的。一条结果（finding）对应"一个问题"：同一个常量的定义和它的各处使用合并为一条；候选行只是引出这个问题的线索。每个专项如何合并、哪些候选不产生结果，以该专项细则的"输出规则"一节为准。
4. 细则规定"不产生结果"的候选直接跳过，不写入报告。除此之外，确实无法完成判定的候选一律输出为 `suspect`，并在 `missing_evidence` 中写明"未完成判定"及原因，不得丢弃。
5. 读不了的源文件记入报告的 `scan_coverage.unreadable_files`，其中的候选按 `suspect` 输出。
6. 某个专项无法执行（例如细则文件缺失）时，该专项记入 `rules_failed`，不输出该专项的任何结果，其余专项照常执行。
7. 条件编译分支（`#if`、`#ifdef`）里的代码与其他代码同样判定。
8. 报告只要求覆盖候选，不需要为候选之外的代码输出 `excluded`。分析过程中在已读源码里确实发现了候选之外的同类问题时，按同样的规则补充为 `confirmed` 或 `suspect` 结果。

### 3.3 生成报告

先写出机读报告，人读报告在 3.4 由脚本从 JSON 渲染：

| 文件 | 说明 |
| --- | --- |
| `$AA_DIR/affinity_report.json` | 机读报告。`schema_version` 写 `1.3`，字段以 [assets/affinity-report-schema.json](../assets/affinity-report-schema.json) 为唯一依据，所有字段必填，不得增删 |
| `$AA_DIR/affinity_report.md` | 人读报告。结构对应 [assets/affinity-report-template.md](../assets/affinity-report-template.md)，用 `affinity_report.py md` 从 JSON 渲染，不手工填写 |

填写规则：

- `finding_id`：`AA-R1-001`、`AA-R2-001`、`AA-R3-001` 形式，各专项从 001 起连续编号。编号顺序固定为：先按 `file` 的字典序，同一文件内再按 `line` 升序；同一位置有多条时按 `symbol` 字典序。这样不同执行者产出的编号可以互相对照。4.2.8 和阶段 6 都用它引用结果。
- `file`：相对 `PROJECT_ROOT` 的路径；`line` 从 1 开始。报告中的全部路径（`finding.file`、`impact_locations[].file`、`modified_files[]`、`cacheline_locations[].file`、`scan_coverage.unreadable_files[].file`）都不得是绝对路径、盘符路径、URL，也不得包含 `..` 分量；否则校验拒绝。
- `impact_locations`：这条结果在实际源码中需要改变的位置，每项 `{file, line}`，`confirmed` 至少 1 项。它用来回答"跟着这条结论，4.2.7 和 4.2.8 要动哪些行"，不是证据罗列：定义点、使用点、被调用的封装实现都算。
- `scan_coverage`：把 `candidates/scan_coverage.json` 中 `scan_coverage` 的全部字段原样抄进报告（`files_found`、`files_read`、`files_failed`、`unreadable_files`、`grep_errors`、`coverage_complete`、`excluded_dirs` 及各专项计数），不得改写；脚本顶层的 `execution_status` 不抄。
- `generated_at`：带时区的 ISO 8601 时间，如 `2026-11-15T10:00:00+08:00`。`project_root`：`PROJECT_ROOT` 的绝对路径。
- `target_cache`：按 3.0 的实测读数逐项填写，各键的含义见 3.0。
- `cacheline_locations` 每项的 `assumed_size`：源码在该位置写死并当作缓存行使用的字节数。位置清单的展示规则见 [r2-cacheline.md](r2-cacheline.md) 第 8 节；用户在迁移请求中明确提出 L3 调优时，同样只输出位置清单，不逐项生成评估意见。
- `summary`：由 `findings` 统计得出，不手填。
- 各状态字段的初始值按下表填写：

| 结论与情形 | `fix_plan` | `auto_modifiable` | `needs_user_confirmation` | `confirmation_status` | `change_authorization` | `modification_status` | `rescan_status` | `target_run_status` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `excluded`、`suspect`（任何专项） | `none` | `false` | `false` | `not_required` | `none` | `not_applicable` | `not_applicable` | `not_applicable` |
| R2 `confirmed` | `none` | `false` | `false` | `not_required` | `none` | `not_applicable` | `not_applicable` | `not_applicable` |
| R1 `confirmed`，满足修改准入 | `r1_runtime_pagesize` | `true` | `false` | `not_required` | `auto` | `not_started` | `not_run` | `not_run` |
| R1 `confirmed`，不满足修改准入 | `none` | `false` | `false` | `not_required` | `none` | `not_applicable` | `not_applicable` | `not_run` |
| R3 `confirmed`，方案 A 且满足准入 | `r3_plan_a` | `true` | `false` | `not_required` | `auto` | `not_started` | `not_run` | `not_run` |
| R3 `confirmed`，方案 B | `r3_plan_b` | `false` | `true` | `pending` | `none` | `deferred` | `not_run` | `not_run` |
| R3 `confirmed`，特殊内存等不给修改方案 | `none` | `false` | `false` | `not_required` | `none` | `not_applicable` | `not_applicable` | `not_run` |

`requires_platform_check`：所有 `confirmed` 条目为 `true`，其余为 `false`。`platform_evidence` 只在取得目标机实测结果后填写，本步骤留空。

`excluded`、`suspect` 和 R2 的 `target_run_status` 为 `not_applicable`（不需要目标机验证）；`confirmed` 但本次不给修改方案的条目（R1 不满足准入、R3 特殊内存等）为 `not_run`（给用户或人工保留在目标机验证的余地）。这一列不参与校验，只用于表达验证意图。

方案 B 在上表里停在 `pending` + `deferred`：本步骤不发起用户确认，也不等待。批准与拒绝由人在会话中完成，命令见第 6 节。

### 3.4 校验报告并生成人读报告

按顺序执行三条命令：先单独校验 JSON，再生成 Markdown，最后核对两份报告。

```bash
python3 "$SKILL_DIR/scripts/affinity_report.py" check "$AA_DIR/affinity_report.json" --no-md-check
python3 "$SKILL_DIR/scripts/affinity_report.py" md "$AA_DIR/affinity_report.json"
python3 "$SKILL_DIR/scripts/affinity_report.py" md "$AA_DIR/affinity_report.json" --check
```

Schema 与脚本重叠的约束两者都强制；汇总计数、交叉引用、路径真实位置、人读报告与 JSON 是否一致这类 Schema 无法表达的约束只由脚本强制，因此报告必须通过 `check`，不能只通过 Schema 校验。

- 第一条只校验 JSON。退出码 `0` 报告合规，执行第二条；`1` 按输出的违规项修正报告后重新校验，最多重试 2 次；`2` 文件不可读或不是合法 JSON。仍不通过时按第 5 节"整体失败"处理。
- 第二条从通过校验的 JSON 渲染 `affinity_report.md`，同目录已有旧文件时覆盖。
- 第三条只读核对 Markdown 与 JSON。退出码 `0` 一致，进入 3.5；`1` 不一致时重新执行第二条后再核对。

同目录存在 `affinity_report.md` 时，不带 `--no-md-check` 的 `check` 会同时核对两份报告；只有 JSON 的历史报告仍可单独校验。

校验内容包括字段完整性和以下约束：R2 不得标记为可修改；`suspect`、`excluded` 不得标记为可修改；`confirmed` 必须有至少 1 处影响位置并标记需目标机确认；方案 B 必须等待用户确认且不得自动修改；`pending`/`applied`/`approved` 等状态的组合必须自洽；已修改条目必须有修改授权和 `modified_files`；汇总数与明细一致；每条 R2 `confirmed` 至少对应一条 CacheLine 位置；目标机缓存行实测记录的字段和取值合法，状态与已读层级、缺层集合一致；覆盖计数自洽（`files_read + files_failed = files_found`、`coverage_complete` 与失败数一致）；全部路径都位于 `PROJECT_ROOT` 内且不含 `..`。

### 3.5 输出摘要

向 stdout 输出一行 JSON：

```json
{"execution_status":"<completed|partial|failed>","rules_failed":[],"confirmed":0,"suspect":0,"excluded":0,"auto_modifiable":0,"pending_user_confirmation":0,"cacheline_locations":0,"cacheline_state":"<difference|no_difference|incomplete>","report_json":"<绝对路径>","report_md":"<绝对路径>"}
```

`failed` 时改为 `{"execution_status":"failed","error":"<原因>"}`。

## 4. 执行状态

| `execution_status` | 条件 | 报告内容 |
| --- | --- | --- |
| `completed` | 三个专项都完成判定 | `rules_failed` 为空 |
| `partial` | 至少一个专项完成、至少一个专项失败 | 失败专项列入 `rules_failed`，`error` 写明原因；`findings` 中没有失败专项的条目 |
| `failed` | 没有任何专项完成，或报告无法通过校验 | `rules_executed`、`findings`、`cacheline_locations` 为空，`error` 写明原因 |

## 5. 失败处理

本步骤的任何失败都不中止阶段 4，原有 4.2 及后续阶段照常执行。

| 情形 | 处理 |
| --- | --- |
| 单个或多个专项失败 | 写 `partial` 报告；成功专项的结果有效；4.2.8 不处理失败专项 |
| 整体失败，报告目录可写 | 写一份 `failed` 报告（能通过 3.4 校验的最小内容），进入 4.2 |
| 整体失败，报告目录不可写 | 在 stdout 输出失败摘要，并在本次对话中记下"Affinity Analyze 未产生报告及原因"，进入 4.2 |
| 以上任一失败情形 | 4.2.8 不执行任何专项修改；阶段 6 报告中标明专项分析未完成或部分完成 |

没有报告文件只表示本步骤没有执行或没有成功，不表示项目中没有这三类问题。任何后续步骤都不得把"报告不存在"解释为"零问题"。

## 6. 交给后续步骤的内容

| 接收方 | 使用的内容 |
| --- | --- |
| `source-migration-scan.md` 4.2.7 | 报告中 `confirmed` 条目及其 `impact_locations`，以及 R2 的 `cacheline_locations` 清单。这四类位置由专项结论决定如何处理，4.2.7 不再独立修改；按 4.2.7 的四情形表执行 |
| `source-migration-scan.md` 4.2.8 | `auto_modifiable=true` 且 `modification_status=not_started` 的条目（方案 A 与 R1），以及 `fix_plan=r3_plan_b`、`confirmation_status=approved`、`modification_status=not_started` 的条目（用户已批准、尚未执行的方案 B）。修改后用 `affinity_report.py set` 回写实际结果 |
| 阶段 6 | `python3 "$SKILL_DIR/scripts/affinity_report.py" summary "$AA_DIR/affinity_report.json"` 的输出：`cacheline_state`、`cacheline_listed`、`cacheline_hint` 决定 CacheLine 清单入口怎样展示，`report_md`、`report_md_consistent` 指向人读报告；位置明细在 `affinity_report.md` 第四节 |

`summary` 的退出码：`0` 正常输出摘要；`1` 报告存在违规（输出 `execution_status=invalid` 和违规条数）；`2` 报告不可读；`3` 报告不存在（输出 `execution_status=not_executed`）。只有 `0` 时摘要可以作为专项结果引用；`1`/`2`/`3` 都必须原样转述，不得解释为零问题。

状态回写命令（4.2.8 使用）：

```bash
python3 "$SKILL_DIR/scripts/affinity_report.py" set "$AA_DIR/affinity_report.json" \
  --id <finding_id> [--modification-status <applied|failed|skipped>] [--modified-file <相对路径>]... \
  [--note <说明>] [--rescan-status <passed|failed|not_run>] \
  [--target-run-status <passed|failed|not_run>] [--platform-evidence <目标机、编译器、命令与结果>]
```

用户对方案 B 表态时使用（由主 agent 在会话中执行，不是 4.1.5 的步骤）：

```bash
python3 "$SKILL_DIR/scripts/affinity_report.py" approve "$AA_DIR/affinity_report.json" --id <finding_id> --note <用户原话摘要>
python3 "$SKILL_DIR/scripts/affinity_report.py" reject  "$AA_DIR/affinity_report.json" --id <finding_id> --note <用户原话摘要>
```

- `approve` 只接受 `fix_plan=r3_plan_b` 且当前为 `pending` 的条目，把它改为 `approved` + `user_approved` + `not_started`。批准不等于已修改：源码改动要等 4.2.8 重新核对源码后再做，并另用 `set` 回写 `applied`。
- `reject` 把它改为 `rejected` + `skipped`，此后 `set --modification-status applied` 会被拒绝。
- 未经 `approve` 的方案 B 条目不能被标记为 `applied`，也不能被 4.2.8 修改。
- 用户拒绝或长期不表态时，源码保持不变，报告里保留该条目和状态。

命令在写入前重新校验整份报告，违反约束的更新会被拒绝并返回退出码 `1`（例如把 R2 条目、未获批准的方案 B 标记为已修改，把 `pending` 直接改成 `applied`，或重复批准）。被拒绝时不得改用其他方式改写报告。

写入成功后，同目录已有 `affinity_report.md` 时，`set`、`approve`、`reject` 会自动重新渲染该文件，加 `--no-md-sync` 可关闭。Markdown 缺失时随时执行 `affinity_report.py md "$AA_DIR/affinity_report.json"` 生成，再用 `md --check` 或 `check` 校验一致性。

## 7. 禁止事项

- 不修改 `PROJECT_ROOT` 中的任何文件，不修改 DevKit 扫描报告。
- 不向用户提问，不等待用户回复。
- 不把 R2 条目标记为可修改，不输出把 64 改成 128 的补丁或建议。
- 不把 `memcpy`、普通赋值当作原子操作的替代方案写进建议。
- 不把没有在目标机上实际执行的结果写成"已验证"或"通过"。
