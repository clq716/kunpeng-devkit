# 普通 Plan 9 候选重放与补丁准入

适用于主项目中的普通 Plan 9 迁移与优化。生成、取证和补丁校验均在项目外的同一轮 `WORK_DIR` 内执行。始终使用独立候选仓库中的 `MIGRATION_BASE_REV`，原项目和 `BASELINE_ROOT` 只读。独立源码根和 Native 沿用各自的迁移及交付流程。

## 阶段 4 的检索与生成检查

阶段 2 的 CFG 及任务线索交给[并行转换](plan9-parallel-migration.md)。阶段 4 成功运行 DevKit 后，使用 `plan9_tasks.py plan` 封存当前版任务计划。普通 Plan 9 主项目统一使用下面的入口，包括手写、模型补写和规划后停止生成的候选。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  inspect --spec "$WORK_DIR/build/inspect.json" --output "$WORK_DIR/asm_graph/inspect-decode-1.json"
python3 -B "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  plan --spec "$WORK_DIR/build/resource-plan.json"
```

串接时使用工具返回的完整 `{path, sha256}`。扫描返回的 `scan` 交给任务计划，任务规划返回的 `plan` 填入 `inspect.task_plan`，检索返回的 `inspection` 填入资源计划。生成后，将 `plan` 子命令返回的 `resource_plan` 和实际使用记录交给 `record`，再把归档返回的 `archive` 放入交付 `selection.candidates`。

- `inspect` 输入包含 `schema_version: 1`、生效的 `task_plan` 摘要引用、`task_id`、`parent_tree`、`go_version`、实际 `features` 和 `functions`。每个函数有任务中的 `id`、整函数语义 `query` 或 Go `signature`，以及可选的 `abi`、已审核 `semantics` 摘要引用和 `region_queries`。有 CFG 时自动核对支持的局部内核，结果保存在 `automatic_regions`。CFG 缺失时提供 `cfg_gap` 和基于源码的区域查询。输出保存可达范围、区域发现、基本块事实、模板查询、按实际 amd64 助记符展开的语料及父链、满足明确操作数形式的可执行规则及耗时。已有 arm64 函数直接检索语义区域与 ISA。补充区域记录后提供 `reuse` 指向上一次 `inspection` 的路径和摘要，同一源码、CFG、构建配置、工具链、ISA 和资源版本时复用已有提取与查询，只重算发生变化的区域匹配。
- 局部候选的 `inspect` 填实际 ARM64 包的仓库相对 `build_cwd` 和逐项生效的 `asmflags` 数组。目标特性已确认时写入任务计划的 `build_context.features`，同一任务的检索使用这组特性。生成与归档核对包目录、有效汇编设置和实际探针证据。
- `plan` 输入包含 `inspection` 摘要引用、`candidate_id`、`revision`、`functions`、`generation`、`differential_tests` 和固定 `inputs` 摘要引用。每个函数用 `id` 关联检索，填写 `resources.templates`、`resources.blocks`、`resources.mappings` 和 `model_gaps`。按[资源术语](../source-migration-scan/references/plan9-corpus-integration.md#资源术语)区分三类资源。条目填写 `status`、`reason`，采用或参考时填写检索得到的 `id`。采用整函数模板时，在同一源码的 `semantics` 中固定模板契约。采用代码块模板时，注明 `source_lines` 与已核对的 `region_id`。循环区域关联完整边界和跨迭代状态，按[语义参考](plan9-semantics.md#保存函数与区域契约)登记。指令映射注明源位置与语料 ID，采用时还填写可执行规则 ID `block_id`。语料提供改写方向时记录为 `reference`，补写范围列入 `model_gaps`。对适用的直接指令规则另选算法时，在对应参考条目记录 `alternative`、源位置及依据。模型区域写 `source_lines` 和 `reason`，纯接入任务用 `integration`。局部候选用 `retained` 标出保留原逻辑的 `source_lines` 和 `reason`。宿主仍负责 ABI、状态交接和缺失语义的核对。
- 局部 SVE 候选在 `plan` 输入增加 `regional_sve: {function_id, region_id, template_id, entry}`。`function_id` 和 `region_id` 绑定源函数及已审阅的区域，`entry` 填实际比较的业务入口。采用模板时填写交接的 `template_id`。模板不适用时保留同一源区域 ID，省略模板 ID。
- `generation.mode` 为 `instantiate`、`compose`、`candidate` 或 `patch`。工具生成指定 `package` 和 `function`。实例化填写 `template_id`，组合填写按配方实例顺序排列的 `blocks`，辅助函数生成还填写 `source_function` 与 `region`，相应代码块条目填写 `region_id`。将返回 `resource_plan` 的路径作为工具参数 `--resource-plan`。配方和模型任务在计划通过后写入隔离目录。独立模板验证仍可调用底层生成器，迁移交付中的普通 Plan 9 产物走计划和归档。
- 例如，源文件第 8 行的 `CRC32L AX, BX` 经 V45 复用时，`resources.mappings` 记录 `{"status":"use","id":"V45","block_id":"crc32c-word","source_lines":[8],"reason":"原始 CRC32C 字更新"}`。`generation.blocks` 填 `["crc32c-word"]`，配方实例的 `template_id` 填 `"crc32c-word"`。`generation.blocks` 表示组合槽位，报告资源类别仍为指令映射。
- `record` 增加 `resource_plan` 和 `resource_use` 摘要引用。实际使用文件含 `plan_sha256`、`result_tree`、`uses` 和 `model_gaps`。每项使用通过 `function_id`、`category`、`id` 和 `source_lines` 对应计划，`target` 给出该候选结果树中的 `.s` 文件、符号、`first_line`、`last_line` 和片段 `sha256`，计算摘要时用 LF 连接各行，不包含末尾换行。同一模板有多个相同的生成片段时，用 `instance_id` 指定配方中的实例。工具核对代码块模板和可执行指令规则在结果树中实际保留的指令及操作数。集成时改过生成文件的条目需要 `integration.generated` 原生成文件引用、`reason` 和 `difference`。模型条目填 `function_id`、计划数组下标 `index`、`reason` 及实际 `target` 或未用的 `disposition`。实际补写的位置也按结果树提供文件、行范围与摘要，汇编文件同时注明符号。补写实际依据的语料写入 `mapping_references`，对应同一源范围的参考条目。模型补写的汇编数据表以 `target.kind: "data"` 标明，并定位对应的 `DATA` 或 `GLOBL` 符号及范围。失败版本提供真实 `failure_log`，无需伪造结果树和使用记录。
- 辅助函数生成返回 `generator` 和 `compose_inputs`。按返回的底层 `compose` 参数和真实配方归档，将其中的 `--recipe`、`--decisions` 路径转成工作目录相对路径。配方和宿主保留在候选输出的 `compose-inputs/`。按同一代次关联 `source_changes.txt`、`fix_history.txt` 和生成记录。

整函数契约匹配时可用 `instantiate`，采用局部模板或可执行规则时可用 `compose`，手写的普通方案用 `patch` 归档。局部 SVE 的模型实现采用 `compose`，没有可用模板时在计划和配方均填写 `blocks: []`，提供实际 Go 声明和含 `// SVE:` 指令的汇编宿主。用相同的项目 Go、包参数和 `--feature sve` 调用生成器，保留本代探针、组装及重放证据。Go 与汇编协同方案在同代登记 Go 调用层、私有 ABI、状态接手和相关构建路径，并把整条可用路径纳入同一结果树。原汇编语义改由 Go 执行时，用 `model_gaps.source_lines` 绑定原位置，`resource_use` 指向实际 Go 文件和行范围。只负责连接且无对应源指令的 Go 改动用 `integration` 登记。同一实现可覆盖多个源入口，各入口分别记录范围和目标。

- `resource_use.entries` 对每个由 Go 与汇编共同实现的源函数填写一项 `{function_id, target, differential_tests, dispatch_tests}`。`target` 使用 `{file, symbol, first_line, last_line, sha256}` 定位该候选结果树中的实际 Go 业务入口，范围包含函数声明与代码。同文件有同名方法时，用 `Receiver.Method` 指定接收者类型与方法。Go 模型补写在 `resource_use.model_gaps[].target` 通过 `symbol` 标明所在 Go 函数，并与该入口核对。两个测试列表填写实际入口的完整 Go 测试名。差分测试同时登记在候选的 `differential_tests` 中。
- `resource_use.retained` 将计划中的保留范围定位到候选结果树。每项填写 `{function_id, index, target}`，其中 `index` 为该函数 `retained` 数组的下标。`target` 使用文件、所在符号、行范围和片段摘要定位实际保留代码。

## 阶段 4 与 5 的候选归档

首次生成前按[逐函数记录要求](../source-migration-scan/references/plan9-corpus-integration.md#阶段-4--5--6-的记录)登记三类资源，固定同函数候选共用的[最小差分用例](plan9-coverage.md#清单与缺失用例)。给每个候选预留 `reports/plan9-candidates/<candidate_id>/<revision>/`，保留候选起点的 Git tree ID，再在隔离副本生成及接入。成功封存时，`differential_tests` 须列出实际测试名，`inputs` 须引用已准备好的驱动或输入文件。阶段 5 每次修复前使用同一候选 ID 追加新代次及计划，保留此前的用例、输入和失败反例。归档保存从候选起点到该代的完整差异。

在独立候选仓库暂存预期交付的源码与构建改动后用 `git write-tree` 取得结果树。新增、删除、构建标签和 Go 声明都要纳入树；临时测试、二进制、缓存、报告和测量专用的本地依赖映射留在独立位置。归档使用的 Git 对象和生成输入保留至本次重放及交付完成。若依赖其他候选，起点为已按依赖顺序集成的树。

`plan9_replay.py record --spec` 读取以下字段并输出 `replay.json` 的路径和摘要。路径参数以 `WORK_DIR` 为基准，`go` 和 `generator.encoder` 为已锁定的工具路径，`build_cwd` 为项目相对包目录。

| 字段 | 用途 |
|---|---|
| `schema_version`、`candidate_id`、`revision`、`parent_revision` | 版本为 1，首代的父代为 `null`，其后指向已封存的前代。 |
| `source_file`、`symbol`、`base_commit`、`parent_tree`、`result_tree` | 项目相对源路径、源符号、初始快照提交、候选起点及结果的完整 Git ID。 |
| `mode` | `instantiate`、`compose` 或 `patch`。后者按 Git 差异恢复手写结果。 |
| `go`、`build_cwd`、`asmflags`、`build_env` | 锁定 Go、实际包目录、各项有效汇编参数及显式构建环境。 |
| `generator` | 生成路线提供 `manifest` 和 `arguments`，记录原生成调用的参数数组，省去子命令及重放时重新绑定的 `--output`、`--go`、`--build-cwd`、`--asmflag`、`--encoder`、`--cache-dir` 和 `--resource-plan`。资源计划另填 `resource_plan`。组合输入的 `--recipe` 和授权 `--decisions` 使用工作目录相对路径。原调用实际使用外部编码器时提供 `encoder`。 |
| `differential_tests`、`inputs` | 固定的 Go 测试名称及验证文件。每个文件为工作目录相对路径，或含 `path` 和项目相对 `target` 的对象。修复保留此前的用例和输入，可追加反例。三类资源及依据仍写入 `source_changes.txt` / `fix_history.txt`。 |

新增临时 `*_test.go` 或 `testdata/` 文件时，用 `{path, target}` 固定归档文件与测试包中的目标路径。交付验收通过 `verify.json` 的 `overlays` 将同一文件装入该路径，保留归档摘要。

生成失败时也运行 `record`，用 `failure_log` 指向本轮错误日志，`inputs` 指向留存的部分产物。已计划但未生成的代次用 `status: not_generated`、`reason` 和本代 `resource_plan` 封存，可作为后续修订的父代。成功归档包含生成清单、输出和输入摘要、Go／汇编器指纹及授权证据。重放按原参数核对生成结果和实际编码路线，再把接入补丁应用到隔离起点，核对整棵结果树。手写路线直接恢复同一完整差异。补齐材料或修改输入时写入新代次。

```bash
python3 "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  record --spec "$WORK_DIR/build/record-decode-2.json"
python3 "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  replay --recipe "$WORK_DIR/reports/plan9-candidates/decode-arm64/2/replay.json" \
  --output "$WORK_DIR/build/decode-replay-2"
```

## 阶段 5 的交付树与验证记录

### 候选比较

在隔离副本前台串行运行受影响包的最小构建，以及阶段 4 固定的具名差分、关键边界和适用分派。修复后先复跑原反例；共有声明、分派、调用链、构建标签或依赖受影响时，扩大到相应包和配置。通过正确性后按[性能规则](kunpeng-920b-performance.md#测量与接受)比较可行路线，使用相同对照、固定输入、工作量及计时条件。只补本轮缺少的合格证据，归档各代结果或缺口。完整的交付树检查在选定组合后执行。

涉及分块续跑、返回缓冲或中间记录时，按[有状态边界差分](plan9-test-templates.md#有状态边界差分)记录首个错误状态并定位到生产者或消费者。保留原失败代次、触发序列和履行原契约的回归用例，在 `fix_history.txt` 关联两代归档及前后结果。

### 性能选型策略与默认入口

- **阶段 3** 将已确认条件写入工作目录的 `performance_scope` 文件，顶层 `schema_version: 1` 和 `workloads`。每项含 `id`、`entry`、`input_sha256`、`conditions`、完整 `benchmark` 名、`unit`、正整数 `work_per_op`、`role`（`representative`、`boundary`、`diagnostic`）及布尔 `critical`。代表性或关键负载填写 `default_check` 检查 ID。公开默认入口或 benchmark 名与候选对照不同时，另填 `default_entry`、`default_benchmark`。可填 `max_regression`（耗时回退比例，默认 0）。`baseline_kind` 使用 `original_arm64`、`arm64_scalar` 或 `absolute`，可比基线填 `default_baseline` 变体标识。原版可运行性待核实时可留待阶段 4 决定这两个基线字段。可选 `decisions` 仅引用实际用户决定，包含 `id`、`workload`、`kind: mandatory_selection`、`source: user`、`reason` 与原 `evidence` 文件引用。
- **阶段 4** 使用 `{path, sha256}` 在生效任务计划中封存 `performance_scope` 和通过扫描后获得的 `baseline` 回执。候选比较输入继续沿用对应归档的固定用例。
- **阶段 5** 在 `selection.json` 引用 `performance_policy`（`schema_version: 1`），沿用冻结的负载字段，在各 `workloads` 项增加 `eligible_variants`、`scalar_variants` 与声明的 `best_scalar`。需要时引用已确认决定，`exceptions` 每项含 `workload`、`kind`、对应阶段 3 的 `decision` ID 和 `reason`。在 `performance_comparisons` 列出每组 `{replay, receipt}`，覆盖采用和已测未采用的变体。变体标识与实际代码对应。已归档候选使用 `<candidate_id>.r<revision>`，保留实现以稳定标识区分。`comparison.purpose: selection` 用于性能选型，规格含 `differential_tests`，两种选择开关分别执行归档的具名差分和激活测试后才计时。标量的实际路由使用 `scalar`、`go` 或 `pure_go`。比较项继续使用现有同入口收据。
- **默认入口** 的 `required_checks` 使用 `kind: performance` 和 `intent: public_default`，与候选区域对照使用不同检查 ID。用下节的 `prebuilt` 和 `intent: default` 规格；每个负载的 `default` 填 `{variant, route, test}`，激活用例在测试开关未设置时调用实际入口，从观察结果填入 `variant`、`route`、`calls` 和 `switch_unset: true`。可比负载加入 `baseline: {kind, identity, binary, tree}`，必要时指定工作目录内的独立 `checkout`。标量对照还填 `test` 和 `route`，仅同一二进制上的标量控制可用 `value` 切换。原版以生产配置运行并引用阶段 4 回执封存的原版二进制。需重建时，从相同扫描快照补封存原版构建并更新任务计划的基线引用。无原版时项目级使用绝对值，关键入口用适用的可比标量单独验收。仅测绝对值时省略 `baseline` 与 benchstat 参数。正式样本均由同一驱动按各模式交错采集。

`verify` 从原始证据生成 `performance_selection`，`publish` 复核同一契约并返回该判定。关键默认入口确认回退或对照无效时拒绝当前交付组合。缺证据或必须采用的机会未兑现时保留 `partial`，仍按现有验收交付独立合格子集。历史归档沿用其原始接口。

### 交付验收

将拟交付的公共补丁和选中代次按应用顺序写入 `selection.json`，从 `base_commit` 的树重建候选比较后选定的组合。用下述 `prepare` 和 `run` 统一完成该树的锁定工具链双架构构建、适用 asmdecl、具名实机差分、实际分派与回退、覆盖和性能验收。包括独立子集在内，每个拟交付组合均须有自己的适用验收证据。

- `schema_version` 为 1，`base_commit` 指初始快照。`common` 是已确认的公共改动，每项记录 `id`、`parent_tree`、`result_tree`、`patch`。普通 Plan 9 走 `candidates`，按应用顺序引用选中代次的 `replay.json`。
- 混合路线的公共补丁沿用扫描的[来源清单](migration-workspace.md#按来源准备-devkit-扫描)，补记新增路径时在该条 `common` 的 `assembly_routes` 引用扩充清单。改动 Native 生成物或 CGO/GAS 汇编时在 `assembly_evidence` 中逐项附 `{path, evidence}`。证据文件包含 `schema_version: 1`、`route`、`path`、该补丁的 `parent_tree`、`result_tree`、实际 `method` 和 `log` 引用。Native 使用 `asm2arm_tool` 及其生成记录，CGO/GAS 记录实际 C 构建方法与日志。为最终树设置 `kind: specialty`、受影响的 `paths` 及相应运行用例。按实际路径和方式验证后交付，旧归档继续支持原有 `native_assembly`。
- 文件引用包含 `path` 和 `sha256`，路径为工作目录相对路径。 `paths` 是预期交付的完整改动路径集合，重命名包含两端，由工具与整棵树的实际差异核对。公共补丁先于候选应用；候选改动以前一棵集成树为起点。共享文件冲突时重新登记集成版本并复验受影响入口。
- 每个未选中的已计划代次写入 `excluded`，填写 `candidate_id`、`revision`、`reason` 和 `status`。未生成用 `not_generated`，生成失败用 `generation_failed`，已测未采用用 `tested_not_selected` 并附 `evidence`，已生成仍待验证用 `unverified`。撤回已集成路径用 `withdrawn`，附 `withdrawal.proposal` 指向曾选中该代的准备记录，`withdrawal.paths` 标出恢复路径涉及的文件。工具核对旧提案、当前树和相关候选差异。
- `required_checks` 逐项给出稳定的 `id`、`kind`。构建使用 `amd64_build` 和 `arm64_build`。包含采用的候选时执行 `asmdecl`，并按 `candidate_id`、`revision` 核对各代的 `differential`、`dispatch`、`coverage`、`performance`。差分覆盖该代配方中的 `differential_tests`。组合候选中 `resource_use.entries` 列出的测试须分别出现在同一 `candidate_id` 和 `revision` 的 `differential`、`dispatch` 检查中。实际撤回且回退路径涉及本次交付时，用撤回代次的 `candidate_id` 和 `revision` 关联 `fallback` 检查。测试项的 `tests` 使用完整 Go 测试名称。
- `verify.json` 提供 `schema_version: 1`、`go` 的绝对 `path` 和 `sha256`，以及以检查 ID 为键的 `checks`。可选 `overlays` 按 `target`、`source` 加入新的 `*_test.go` 或 `testdata/` 文件，核对归档输入摘要。构建项提供 `args` 如 `["./..."]`，需留存构建输出时指定本项证据目录下的 `output`。实机测试项提供 `package`、可选 `build_args` 和 `test_args`。省略运行选择器时，验证器只选择本检查所需的具名测试；项目要求更广范围时，可显式设置运行参数，仍核对每个必需测试实际执行。覆盖与性能驱动通过 `argv` 接收 `@BINARY@` 和 `@EVIDENCE_DIR@`，登记驱动 `inputs` 和预期 `artifacts`；受管理交付还需按下节提供 `summary`。

```bash
python3 "$SKILL_DIR/scripts/plan9_patch_gate.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  prepare --selection "$WORK_DIR/build/selection.json" --output "$WORK_DIR/build/delivery"
python3 "$SKILL_DIR/scripts/plan9_verify.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  run --proposal "$WORK_DIR/build/delivery.proposal.json" --spec "$WORK_DIR/build/verify.json" \
  --output "$WORK_DIR/build/delivery-verification.json"
```

校验器从同一树派生验证副本并产出验证回执。同次运行中，构建配置及适用输入一致的检查复用同一份测试二进制；执行参数、输入和环境相同的成功具名测试可共用原始日志和断言。每个检查保留自己的 ID、用途及证据引用。覆盖和性能各自取证。该记录关联交付提案、基线和结果树、构建参数、临时驱动、实际测试二进制、执行过的用例、退出状态、日志和其他取证产物。差分、实际入口、回退、覆盖、性能按适用项在 arm64 实机验证。试验性本地依赖映射仅用于诊断；交付配置下的关键入口需复验。在 `fix_history.txt` 关联这些记录和历次失败结果。

### 向量候选对账

新激活的托管任务计划记录 `regional_review_version: 1`。阶段 4 用本轮 `inspect`、实际目标特性和语义证据核对已排定的普通 Plan 9 函数。用 `plan9_replay.py regions --inspection <路径>` 查看本轮检索中的候选队列，结合 `automatic_regions` 和已落盘的语义说明核对宿主条件。逐项处理返回的 `functions[].candidates`，其中包含自动识别的各个源区域和在阶段 2/4 登记的语义发现。可跨区域复用同一内核，每个区域仍要证明真实入口命中。整函数回退时继续处理这份清单。在 `selection.vector_reviews` 为每个已排定的源函数登记一项 `{function_id, inspection, regions}`。`inspection` 使用当前检索的 `{path, sha256}` 引用。

| `regions` 条目 | 字段 |
|---|---|
| 已关联局部候选 | `{region_id, template_id, candidate_id, revision}`。使用该源区域的 ID 与本代实际使用的模板 ID。模型独立实现时省略模板 ID。 |
| 未构成已发现路径的排查项 | `{region_id, template_id, status: "not_applicable", reason, evidence: {path, sha256}}`。仅记录排查结论。已发现路径使用此状态会被工具拒绝。 |

`regions` 为空时在函数条目填写 `reason`，说明检索及人工复核所得结论。清单中已有检测结果时，空数组会列出每个未生成项。局部候选的来源、实际入口和代次由本代 `regional_sve` 及其归档核对。较早失败仍在历史中保留，同一区域的后续修订可补齐原缺口。

实际生成但未接入宿主、尚缺差分或未测量的候选按原因登记为未完成。局部候选使用 `tested_not_selected` 时，在 `selection.excluded` 的 `evidence` 引用该代的[同入口对照收据](#同入口对照收据)。整函数回退、其他 ISA 的数据和内核直调可用于分析，局部选型需要实际入口取证。

`prepare` 将逐区域处置写入 `resource_usage.regional_sve`，保留实际 `status`。有待处理项时通过 `next_stage` 指向补做阶段，缺少或未完成生成时回阶段 4，缺实测证据时回阶段 5。向量候选对账与 `implementation_coverage` 分别核对。命令同时返回 `completion` 和 `pending_sve`。有待办就按 `next_stage` 在本轮继续执行。`publish` 复查最新登记并拒绝带有 SVE 待办的最终发布。客观阻断时保留提案、实际失败记录和阶段性报告。

### 同入口对照收据

对局部 SVE 候选，在已归档的候选树内构建测试二进制。在原生 Linux/arm64 上用同一个二进制按以下规格分派对照和候选。从真实业务入口调用，并以已验证的参照检查结果一致。试验性输入、测试驱动和测量产物留在工作目录。

- 比较规格 JSON 包含 `schema_version: 1`、`check_id`、`candidate_id`、`revision`、`result_tree`、`entry`、`function_id`、`region_id`、适用的 `template_id` 和 `switch_env`。`result_tree` 使用实际受测树。采用候选的最终复验使用交付提案的树，被排除候选的选型证据使用该代归档的树。
- 每条 `workloads` 包含 `id`、`input: {path, sha256}`、`unit`、`work_per_op`、`conditions`、`benchmark` 和 `selector`。`benchmark` 为原始结果中的完整测试名，含 CPU 后缀，`selector` 为传给 `-test.bench` 的选择表达式。`modes.baseline` 与 `modes.candidate` 各填写开关 `value`、期望实际命中的 `route` 及具名 `test`，两条模式使用不同的开关值。局部 SVE 收据在规格顶层列出该归档的 `differential_tests`，驱动在两种模式下执行这些用例。同一负载可共用守卫回退，区域 SVE 对照至少有一个负载实际切换到 SVE。工作负载输入必须与候选归档中固定的验证输入一致，激活测试名与 `resource_use.entries` 的 `dispatch_tests` 一致。
- 驱动用 `PLAN9_ENTRY_WORKLOAD` 和 `PLAN9_ENTRY_INPUT` 选择同一输入。每个激活测试以具名用例调用实际业务入口并核对路径和结果，输出可由 `test2json` 归于该用例的独立 `PLAN9_ENTRY ` 行。JSON 对象包含 `entry`、`workload`、实读的 `input_sha256`、`unit`、`work_per_op`、命中的 `route` 和正整数 `calls`。入口、工作量或分派与规格不一致时无法形成可用收据。激活运行已按相同模式、输入、环境及命令执行指定差分且具名断言通过时，可复用其证据。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_entry_bench.py" prebuilt \
  --work-dir "$WORK_DIR" --checkout "$VERIFY_CHECKOUT" --binary "$TEST_BINARY" \
  --spec "$ENTRY_SPEC" --package "$PACKAGE" --go "$PROJECT_GO" \
  --benchstat "$BENCHSTAT" --benchstat-sha256 "$BENCHSTAT_SHA256" \
  --benchstat-version "$BENCHSTAT_VERSION" --output "$EVIDENCE_DIR"
```

直接运行时使用实际 checkout、二进制和证据目录。作为 `verify.json` 驱动时沿用检查的源码副本，将二进制和证据目录替换为 `@BINARY@`、`@EVIDENCE_DIR@`，在 `inputs` 声明规格及固定负载。绝对性能模式省略对照和 benchstat 参数。

驱动先验证具名用例和实际分派，再对各模式前台交错采样。新采样按[测量规则](kunpeng-920b-performance.md#测量与接受)每版至少 10 次，已有有效收据按[复用条件](#结果复用与复测)直接引用。返回的 `entry-benchmark.json` 绑定规格、二进制、Go、原生主机和原始日志。用于 `tested_not_selected` 时填入 `selection.excluded[].evidence`；用于交付验收时在 `summary` 指定该文件，并按[结构化摘要](#覆盖与性能的结构化摘要)在 `artifacts` 列出该模式实际生成的激活日志、适用差分日志、逐轮日志、汇总样本和适用 benchstat。

同一有界融合候选用独立规格、检查 ID 和原始样本比较融合增量与 SVE 增量。填写 `comparison: {purpose, scope}`，两组用途分别为 `fusion`、`sve_increment`，直接比较整体变化时用 `combined`；范围为 `host` 或 `public`。在选项和激活事件中保存实际实现 `variant`，发生融合时在激活事件记录实际提交计数 `committed`。守卫回退可共用实际变体，每组至少有一个负载观察到对应变化。同 ISA 的归因对照也可用 `fusion`，另保留唯一变更、状态差分及与原对照的衔接证据。用 `plan9_verify.validate_comparison_pair(workspace, fusion_ref, sve_ref)` 校验两份 `{path, sha256}` 回执，核对共同的归档树、Go 和测试二进制、输入、计时条件及 B 路线，保留校验结果作为选型证据。直接测整体改造时可传入第三份 `combined_ref`。该配对校验用于候选选择，第五阶段的最终树和区域 SVE 检查继续按现有交付接口取证。

### 最终源码实现对账

`prepare` 在公共补丁和选中候选合成后生成 `resource_usage.implementation_coverage`。逐源函数核对归档记录中的资源应用、实际补写和保留逻辑，以最终交付树的源码确认 Go 或汇编目标。沿用归档的位置和片段摘要，位置移动时须能在原符号或声明内唯一核对同一片段。目标被后续补丁改写、删除或无法定位时，记录缺口。需要交付该范围时登记新集成代次并复验。仅用于连接的零源行记录不计入源范围，保留逻辑须定位其最终实现。共享内核按每个源入口分别核对。

每项包含 `function_id`、`symbol`、`status`（`complete` 或 `partial`）、`source_instruction_count`、`uncovered_source_lines`、`issues` 和 `targets`。`issues` 记录缺口及其 `code`。每个已核验目标通过 `target`、`source_lines`、`candidate_id`、`revision` 和 `role` 关联最终位置、源范围和来源。组合候选还须定位实际 Go 入口和内核，并关联对应的具名差分及分派检查。对账只反映最终树中的实现位置和已登记的检查。是否通过双架构构建、实机差分、真实分派、回退、覆盖和性能，按同一提案及结果树的阶段 5 验证回执判定。

### 覆盖与性能的结构化摘要

受管理提案的 `driver_summary_version` 为 `1`。`verify.json` 中的两个驱动检查各指定 `summary` 文件名，同时把该文件和它引用的原始证据列入 `artifacts`。这些路径相对于该检查自己的证据目录。摘要从该次实际执行产生，包含 `schema_version: 1`、`kind`、`check_id`、`candidate_id`、`revision` 和受测二进制的 `binary_sha256`。`run` 以摘要和原始证据判定结果，`publish` 再核对文件摘要和已解析结果。

| 检查 | 字段与原始证据 |
|---|---|
| `coverage` | `required_checks` 中的本项 `scope` 列出最终构建范围内每个 `{path, symbol, variant}`。摘要的 `functions` 对应同一清单，每项附 `functional: "pass"`、去重的 `reachable` 和 `hit` 分支结果 ID、`unknown` 列表、`branch_status`（`pass` 或 `no_branches`）、断言用例 `tests`、原始 `trace` 和 `native_recheck`。无调试器复验保存独立的 Go `test2json` 日志。验证器要求分支集合完整且无未知项，覆盖范围包含已对账的实际汇编目标。分支分母、排除依据和目标身份仍按[覆盖规则](plan9-coverage.md)从最终反汇编及实际分派取得。 |
| `performance` | 摘要的 `measurements` 每项包含 `entry`、原始样本中的完整 `benchmark` 名称（含 `Benchmark` 前缀及实际 CPU 后缀）、`conditions`、`untraced: true` 和 `candidate_samples`。`baseline.kind` 为 `original_arm64`、`arm64_scalar` 或 `absolute`。前两种填 `baseline.identity` 与 `baseline.samples`，并提供 `benchstat` 的 `artifact`、`version` 及适用的 `alpha`（默认 `0.05`）。每版使用至少 10 个独立原始样本。以原版、候选顺序运行固定版 benchstat，留存实际 `sec/op` 文本比较行。原始数据包含 `ns/op` 时，校验器据此计算各版中位数、耗时下降比例，并从 benchstat 对应行读取显著性和样本数。`absolute` 填 `baseline.reason`，只留新版原始样本及绝对耗时。 |

性能证据包含多个指标时，可将 timing 比较单独导出给摘要，例如使用 `benchstat -filter '.unit:sec/op' baseline.txt candidate.txt`。用例、环境、负载、同机性、串行采样顺序及覆盖轨迹的有效性仍须按性能和覆盖参考核对，摘要中的字段关联实际证据。

### 结果复用与复测

| 情形 | 证据处理 |
|---|---|
| 比较新候选或修复版本 | 沿用仍适用的用例、输入、断言、对照、benchmark 和覆盖驱动。旧代失败反例先复验。 |
| 同一验证对象和条件 | 候选代次、受测源码及二进制摘要、实际入口、工具链与构建参数、目标机及适用 ISA/VL、用例输入和断言均一致时，可引用该次对应检查的原始证据。性能还须核对负载、采样条件、对照及样本可比性。 |
| 源码、声明、共享分派、依赖或构建配置变化 | 核对受影响函数、调用链、实际分派及二进制，复测适用的构建、差分、回退、覆盖或性能。交付提案或源码树改变后，针对新提案和交付树生成验证记录。 |
| 新增或改变用例、对照、运行环境或测量口径 | 重跑受影响的断言、覆盖或性能比较。最佳标量对照、实际入口或负载变化时，重新建立相应的可比性能证据。 |

恢复同一交付提案或仅修订报告时，引用仍通过准入校验的验证回执及原始证据。已满足规定样本数的有效对照无需重复采样。阶段 4 的基线样本用于选路，候选开关对照用于选型，最终公开默认态须有绑定本次提案和交付树的验收记录。仅对已改变或缺失的验证条件补做，并在 `fix_history.txt` 关联复用的证据、条件和新运行。

## 阶段 6 的补丁发布

适用本流程时，用准备并验证过的提案生成补丁。工具按基线与交付树生成临时差异，在干净基线的隔离副本实际应用，再用 Git tree ID 核对完整结果。通过后写入 `reports/migration.patch`。`prepare` 固定当时的生效任务计划，`publish` 对账本轮各代记录。生效计划改变后重新准备提案并核验交付树。

未被采用候选覆盖的任务函数写入 `function_dispositions`，每项包含 `function_id`、`status`（`retained`、`not-generated`、`unverified`）和 `reason`。`retained` 提供 `target` 以最终树中的文件、所在符号、行范围和片段摘要定位实际保留实现，另在 `fallback_tests` 列出由不带候选 ID 和代次的 `fallback` 检查覆盖的具名测试。保留 ARM64 汇编时另提供 `asmdecl`，以及不带候选 ID 和代次的 `coverage` 检查。其 `scope` 用 `path`、`symbol`、`variant` 指明最终汇编。缺少对应证据时保留 `partial`。局部 SVE 对账已关闭时，合格子集通过自身交付验收后仍可发布，`completion: partial` 时报告未交付或无法确认的范围。正常完成须满足同一交付树的阶段 5 验收和发布返回的 `completion: complete`。提案的 `completion` 先描述源码对账；发布结果合并性能选型判定。发布返回的 `resource_summary` 提供逐函数核验结果。发布受阻时，从已准备提案的 `resource_usage`、失败记录和实际验证结果汇总第八节。提案尚未生成时直接引用已有原始记录并注明对账缺口。

新任务默认允许 Go 与汇编共同完成各入口。生效任务计划启用 `full_assembly` 时，在源码实现对账之外，`prepare` 和 `publish` 对每个已排定的 AMD64 `TEXT` 输出 `assembly_coverage`，结合实际资源用法、模型补写及最终树中的 ARM64 汇编位置核对源指令范围。Go 接入可登记为零源行的集成改动。仅有 Go 包装、只实现局部、目标在后续改动中失效、或把普通实现登记为只转发或返回的汇编桩，整轮标记为 `partial`。

获准发布整入口的纯 Go 兼容回退时，沿用 `common` 记录公共补丁及适用的回退测试，并在 `function_dispositions` 登记该源入口。逐项核验仍使用阶段 5 的差分、链接后分派及实机覆盖证据。

```bash
python3 "$SKILL_DIR/scripts/plan9_patch_gate.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  publish --proposal "$WORK_DIR/build/delivery.proposal.json" \
  --verification "$WORK_DIR/build/delivery-verification.json"
```
