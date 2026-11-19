# 普通 Plan 9 批量并行转换

函数较多或预计转换耗时较长时，先评估任务划分。独立任务可并行分析和转换，主编排负责公共改动、集成及前台串行验证。少量函数、强耦合或拆分成本高时保持串行，不设固定函数数或并行度。仅用于普通 Plan 9；Native 继续只走 `asm2arm_tool`。

## 规划与依赖

阶段 2 仅从已有源码登记函数数量、复杂度、可见调用与共享资源，提出分组线索。阶段 4 完成 DevKit 扫描后，结合报告细化任务及依赖，再开始转换。

分组同时核对调用关系和改动影响：Go 声明与 ABI、结构字段布局、共享状态及不变量、宏与常量表、全局符号、分派入口、构建约束和生成配置。不同函数名或不同文件不等于独立。

- 无依赖且写入范围分离的任务放入同一批次。只读共享且合同不变的表或辅助函数本身不阻止并行。
- 递归组先共同核对组内 ABI、共享状态和写入范围，再分别分析与匹配资源。只有已固定合同、可独立生成且写入范围分离的任务可安排在同一批次。涉及共同改写的函数合组，真正的前置任务按先后排程。集成后验证跨函数调用及状态交接。
- 同一汇编文件中的独立函数可分别生成函数级差异，由主编排合并；不可让多个任务同时写同一候选文件。公共 Go 声明、分派、常量表与构建文件由一个明确负责人处理，其他任务只提交所需改动。
- 在既有 `source_changes.txt` 登记批次、`task_id`、函数范围、依赖及其合同、可写文件/符号、公共改动负责人、集成基点与预计工作量。估计用于排程，不承诺固定加速倍数。并行度受宿主可用 agent、资源限制和独立任务数约束；没有子 agent 时按同一计划串行完成。

### 阶段 2 的任务交接

主项目存在普通 Plan 9 迁移或优化候选时，在 `$WORK_DIR/asm_graph/` 写 `task-hints.json`，再执行静态交接。用有效构建条件下的 Go 声明、分派和调用者核对 CFG 的直接转移，识别共享读写状态、字段布局与接口。函数身份采用 CFG 中的完整 `id`；未出图的函数以源码位置确定独立 ID。

| `task-hints.json` 字段 | 内容 |
| --- | --- |
| `build_context` | `{goos, goarches, tags, evidence}`。`goarches`、`tags` 为数组，`evidence` 记录选入依据、预处理条件和未知项 |
| `source_routes` | [逐文件来源清单](migration-workspace.md#按来源准备-devkit-扫描)的路径和摘要 |
| `groups` | 可选数组，每项为 `{id, functions, reason}`，其中 `functions` 为函数 ID 数组 |
| `dependencies` | 可选数组，每项为 `{id, from, to, kind, evidence}`。`from` 是使用方，`to` 是提供方。`kind` 为 `stable`（固定合同或只读资源）、`requires`（先完成提供方）、`together`（同一组改写）或 `unknown`。未知或固定的外部提供方可填 `null`。已核对的调用可填 `edge_kind: call`，已确认的尾调用填 `edge_kind: tail_call`，`evidence` 指向调用者和目标依据 |
| `manual_functions` | CFG 缺失或只解析部分函数时，补入 `{id, file, symbol, goarch, evidence}`。文件为原项目相对路径，`evidence` 包含声明或 `TEXT` 位置 |
| `unreachable_texts` | 可选。只有依据当前配置证明某个 `TEXT` 不可达时才填 `{function, kind, reason, sources: [{file, line}]}`。`kind` 取 `build_constraint`（构建配置排除）或 `closed_dispatch`（当前支持独立汇编文件中没有调用或取址引用的文件私有 `name<>(SB)`）。`sources` 锚定原项目内相关构建条件、入口、分派表等源码，至少引用目标文件的有效约束行、文件名排除时的首行或私有声明行。工具核对源 `GOARCH`、`GOOS`、有效标签与源码摘要。通用符号、含宏的文件和无法判定的标签组合继续排程。 |
| `sve_regions` | 每条已发现的 SVE 方向登记为 `{function_id, region_id, source_lines, evidence}`。`source_lines` 填同一源函数内的指令行号数组，`evidence` 说明这些指令的数据流如何支持本次试验。跨阶段沿用同一 ID。 |
| `cfg_gap` | 缺少 CFG 时记录原因 |

```bash
python3 -B "$SKILL_DIR/scripts/plan9_tasks.py" --work-dir "$WORK_DIR" handoff \
  --project-root "$ORIGINAL_PROJECT_ROOT" --cfg asm_graph/cfg.json \
  --hints asm_graph/task-hints.json --output asm_graph/task-handoff.json
```

没有本轮可用 CFG 时省略 `--cfg`，保留手工函数及来源。交接文件绑定 CFG 和源文件摘要，包含可达块／指令数量及待核对的直接转移和解析诊断。有函数内回环的条目附 `loop_hints` 和 `cycle_components`。以命令返回的路径和摘要交给阶段 4。阶段 2 无需调用构建系统或探测。

交接的 `recursion_groups` 按已知同架构调用计算强连通分量，包含自递归。每组保存 `functions` 和组内 `dependencies` ID。明确核对过的尾调用同样参与分组。未解析调用以依赖 ID 列入 `unresolved_calls`，回查目标和原因。跨 `TEXT` 的普通跳转按原边登记，是否属于尾调用由后续证据确认。函数内回边和区域按[语义分析](plan9-semantics.md)处理。

### 阶段 4 的任务计划

在 DevKit 扫描成功后写 `$WORK_DIR/asm_graph/task-plan-input.json`。引用使用工作目录相对 `path` 和内容 `sha256`。阶段 3 直接登记所有可达 `TEXT`。从有效构建配置中的 Go 入口、公开接口及所有可行 ISA 分派出发，沿直接调用、跨函数跳转、函数表与回调追到辅助函数。链接或单次测试未出现某符号不足以排除其他合法入口。间接目标或证明不全的函数继续排程并记待查。函数内基本块可达性只用于分析该函数的实现。即使串行转换也保留计划。

| 计划输入字段 | 内容 |
| --- | --- |
| `schema_version`、`base_commit` | 版本 `2` 及工作副本的完整 `MIGRATION_BASE_REV` |
| `full_assembly` | 新任务默认 `false`，为全部可达源 `TEXT` 排任务，可在同一候选配合调整 Go 源码。用户明确要求源语义完整落实到 ARM64 汇编时显式设为 `true`。修订沿用现有计划的设定和适用范围。 |
| `handoff` | 本轮 `task-handoff.json` 的路径和摘要 |
| `scan` | 阶段 4 扫描命令返回的 `scan` 引用。记录实际扫描输入树、逐文件来源、参数、工具身份和成功日志及报告 |
| `performance_scope` | 新任务计划填阶段 3 冻结的[负载和验收条件](plan9-replay-and-delivery.md#性能选型策略与默认入口)引用，供基线和候选比较复用。历史归档沿用原字段。 |
| `baseline` | 有 `performance_scope` 时必填。[阶段 4 基线归档](../source-migration-scan/SKILL.md#415-基线采样与归档)返回的引用，关联同一迁移基线和扫描回执。原版不可实测时使用含具体原因的回执。 |
| `build_context` | `{go, goos, goarches, tags, evidence}`。`go` 为阶段 3 锁定的绝对路径，`evidence` 关联实际 Go/汇编参数 |
| `tasks` | 每项含 `id`、`functions`、`write_paths`，可填 `depends_on`（前置任务 ID 数组）和 `serial_reason`。公共修改可分配给只含路径的独立任务。路径为项目相对文件，每个文件只有一个编辑者。Go 包装、私有 ABI 声明、分派和状态改动需要一起验证时由同一任务负责。即使同文件独立函数分别设计，写入和合成由同一任务负责 |
| `excluded` | 新计划自动使用 `text_scope_policy: "all_reachable"`，排程工具根据交接中的不可达证明产生 `excluded`，输入可省略此字段。完整实现模式沿用同一分母。交接登记了 SVE 的函数和从范围内可调用到的函数都须保留。配置或调用关系变化时重新核对证明并修订计划；旧计划中只有偏好或 `decision_id` 的排除项需重新排程。 |
| `dependency_reviews` | 按交接依赖 `id` 更新 `kind`、证据或缺失的目标，也可用新 ID 补充依赖。明确确认跨 `TEXT` 的跳转为尾调用时更新 `edge_kind: tail_call`。已知端点继续沿用。无从确定的跨组依赖须安排涉及任务各自串行，仍记未解 |
| `scope_review` | CFG 缺失、不完整或选入配置变化时，记录按当前源码和有效构建条件核对的范围及留下的缺口 |
| `parent_plan` | 首版填 `null` 或省略。修订时引用 `check` 返回的当前版本及摘要，以免覆盖其他修订 |

```bash
python3 -B "$SKILL_DIR/scripts/plan9_tasks.py" --work-dir "$WORK_DIR" plan \
  --repo "$PROJECT_ROOT" --spec asm_graph/task-plan-input.json
python3 -B "$SKILL_DIR/scripts/plan9_tasks.py" --work-dir "$WORK_DIR" check \
  --repo "$PROJECT_ROOT"
```

`plan` 默认将首版封存在 `asm_graph/task-plan.json`，以后各版写入 `asm_graph/task-plans/<revision>.json`。各版固定父版摘要，`asm_graph/task-plan-active.json` 指向当前使用的版本。`check` 默认读取该引用，指定 `--plan` 可核对归档版本。计划更新以后，新的检索、封存和生成使用当前版。以前生成的候选保留原计划，任务归属、函数范围、前置依赖、可写路径及实际构建条件一致时可以交付。

工具复核基线源码、扫描证据、函数分配和写入冲突，按 `dependency_reviews` 更新递归组及未知调用，并计算 `batches`。同批任务可并行转换，各组结束后按 `prerequisites` 检查依赖。`stable` 调用边保留在递归组中，排程所需的顺序来自 `requires` 及显式前置任务。跨任务的 `together` 与成环的前置依赖按完整分量报告，主编排把每个分量合为一项任务，协调其写入范围和对外依赖后重规划。静态估算用于派发，实际并行按任务起止记录。

## 生成前记录与派发

先按[逐函数记录要求](../source-migration-scan/references/plan9-corpus-integration.md#阶段-4--5--6-的记录)登记，后派发生成。可以先并行只读分析与资源检索，回传整函数模板、代码块模板、指令映射的拟用项或未命中依据；主编排将每个函数及候选初版写入总 `source_changes.txt` 后，才释放对应生成任务。不能等子任务交付后补填为“事前登记”。

每个任务接收以下输入：

| 输入 | 要求 |
|---|---|
| 范围与版本 | `task_id`、函数/候选 ID 及 `revision`、源与目标符号、共同集成基点、源摘要、可写范围和依赖合同 |
| 工作路径 | 按[工作目录约定](migration-workspace.md)准备的任务独立副本、生成及记录目录；原项目和原版快照只读 |
| 工具与决策 | 项目实际 Go、包级构建/汇编参数、ISA/VL 证据、阶段 3 记录的实际决定和已有 WORD 限制。阶段 4 根据实际助记符探针自动选择编码 |
| 语义与资源 | 参数/返回值、边界与数值合同、三类资源的已登记结果、算法与向量候选计划，以及已固定的最小差分用例和[覆盖计划](plan9-coverage.md#清单与缺失用例) |

任务目录可使用 `$WORK_DIR/tasks/<task_id>/`。各任务从本批次固定的集成快照派生独立文件和 Git 元数据，不能硬链接、注册原仓库 worktree 或写入中央候选副本。共享读入资料可复用，输出、可写缓存、生成清单和局部日志使用独立路径。局部记录仍使用 `reports/source_changes.txt`、`reports/fix_history.txt` 的既有格式，由主编排单独合并总日志，不新增一套记录体系。

候选 ID 加任务标识以保证本轮唯一。子任务新增候选或准备下一代修复时，先回传资源计划和差异，由主编排追加总日志后再生成；等待内部登记时可以继续独立分析，不向用户请求确认。子任务按事件顺序立即记录实际资源用法、产物摘要、失败及撤回原因，返回时保留全部候选证据。

## 并行边界与 auto

可并行的是语义分析、模板/语料检索、算法设计及各自副本中的源码转换。不得以并行任务为由缩减可行 SVE/NEON 候选、跳过首次生成前记录或降低性能要求。

需要调用 `instantiate` / `compose` 的任务回传生成请求和实际参数，由主编排在前台依次调用现有生成入口，产物直接写入对应任务目录。`auto` 仍使用项目实际汇编器与该包参数；工具链能力探针、编码和编码核验随生成请求串行完成，不能由子任务另起后台验证。仅复用现有生成器在相同输入、工具链及参数下有效的缓存，不能把一个包的支持结论无条件套到另一包。

SVE 编码按[SVE 编码选择](plan9-template-library.md#sve-编码选择)处理。主编排向各任务传递相同的目标证据和已有明确限制，并汇总实际选择。子任务使用只读的共享决策记录。明确拒绝和既有约束继续有效，不新增确认窗口。Native 任务及生成物不进入本并行转换队列。

任务只提交待验证的源码差异、生成记录、静态核查结果与验证计划，可在各自工作目录设计补充用例和覆盖输入，不启动 build/test/benchmark、独立编码核验或后台远程进程。生成器内部的探针和[阶段 4 首例小测](plan9-optimization-review.md#首版候选的生成与小测)由主编排前台串行执行。完整覆盖和最终默认组合由阶段 5 验收。

## 集成与串行验证

1. 收齐本批次任务结果，合并局部事件到原有日志，保留任务 ID、候选 ID、代次及事件时序。失败、未采用和中止任务同样归档，记录时点不能改写成事前记录。
2. 主编排按依赖顺序核对差异的基点、写入范围、符号、ABI、共享声明和构建隔离，为各比较副本串行集成所需的公共改动和前置依赖，同一函数的备选实现各自保留。补丁上下文冲突按受影响范围处理，接口或公共实现改变时重新核查，必要时重新生成并增加代次。
3. 固定候选比较所需的集成依赖和各候选副本后，进入[前台串行比较](plan9-replay-and-delivery.md#候选比较)。主编排逐项构建、差分和测量。验证期间保持被测副本固定，停止测试机上的干扰任务。需要修复时结束当前步骤，返回转换或集成，再验证新版本。
4. 集成选中的候选和公共改动，按[交付验收](plan9-replay-and-delivery.md#交付验收)验证最终跨函数调用、共享资源、双架构兼容以及[覆盖与性能完成条件](kunpeng-920b-performance.md#普通-plan-9-的完成条件)。无原版 arm64 基线时，项目级只测迁移后绝对性能。

主编排持续报告完成/总函数数、正在转换的批次、已集成但待验证数量及限制。任务起止和集成/验证耗时写入既有时间线和修改记录。阶段 6 在迁移过程摘要与逐函数候选历史中汇总实际并行度、递归组的合同及分组依据、串行原因、未解析调用、冲突/返工和墙钟耗时；任务耗时之和不能当作阶段耗时，没有同条件串行对照不声称实测加速倍数。最终仅从核对后的中央候选导出交付 patch，工作副本和任务证据留在工作目录，不写回原项目。
