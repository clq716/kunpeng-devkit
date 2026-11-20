# 普通 Plan 9 候选重放与补丁准入

适用于主项目中的普通 Plan 9 迁移与优化。生成、取证和补丁校验均在项目外的同一轮 `WORK_DIR` 内执行。始终使用独立候选仓库中的 `MIGRATION_BASE_REV`，原项目和 `BASELINE_ROOT` 只读。独立源码根和 Native 沿用各自的迁移及交付流程。

## 阶段 4 的检索与生成检查

若汇编生成成功而正式首个入口未通过，在该代 `record` 规格写 `status=integration_failed`、`generation_attempt` 及 `first_entry_failure`，分别引用原始生成回执和该次 `failure.json`。下一代保留这一代的真实结果与测试。失败归档不能用于发布或证明迁移完成。

阶段 2 的 CFG 及任务线索交给[并行转换](plan9-parallel-migration.md)。阶段 4 成功运行 DevKit 后，使用 `plan9_tasks.py plan` 封存当前版任务计划。普通 Plan 9 主项目统一使用下面的入口，包括手写、模型补写和规划后停止生成的候选。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  inspect --spec "$WORK_DIR/build/inspect.json" --output "$WORK_DIR/asm_graph/inspect-decode-1.json"
python3 -B "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  plan --spec "$WORK_DIR/build/resource-plan.json"
```

`inspect` 只保存检索证据。专项委托和工具生成共用正式资源计划。对已审核的区域可直接运行 `execute --spec <资源计划输入>`，或在 `plan` 之后运行 `execute --plan <已封存计划路径>`。同一代沿用已有回执，失败按实际尝试归档。修改源依据、资源处置、工具链或差分契约时重新检索所涉范围并递增候选代次。

串接时使用工具返回的完整 `{path, sha256}`。扫描返回的 `scan` 交给任务计划，任务规划返回的 `plan` 填入 `inspect.task_plan`，检索返回的 `inspection` 填入资源计划。生成后，将本次回执绑定的 `resource_plan` 和实际使用记录交给 `record`，再把归档返回的 `archive` 放入交付 `selection.candidates`。

- `inspect` 输入包含 `schema_version: 1`、生效的 `task_plan` 摘要引用、`task_id`、`parent_tree`、`go_version`、实际 `features` 和 `functions`。每个函数有任务中的 `id`、整函数语义 `query` 或 Go `signature`，以及可选的 `abi`、已审核 `semantics` 摘要引用和 `region_queries`。有 CFG 时自动核对支持的局部内核，结果保存在 `automatic_regions`。CFG 缺失时提供 `cfg_gap` 和基于源码的区域查询。输出保存可达范围、区域发现、基本块事实、模板查询、按实际 amd64 助记符展开的语料及父链、满足明确操作数形式的可执行规则及耗时。已有 arm64 函数直接检索语义区域与 ISA。补充区域记录后提供 `reuse` 指向上一次 `inspection` 的路径和摘要，同一源码、CFG、构建配置、工具链、ISA 和资源版本时复用已有提取与查询，只重算发生变化的区域匹配。
- 局部候选的 `inspect` 填实际 ARM64 包的仓库相对 `build_cwd` 和逐项生效的 `asmflags` 数组。目标特性已确认时写入任务计划的 `build_context.features`，同一任务的检索使用这组特性。区分已确认具备、已确认缺少和未知。缺少目标 ISA 时登记不适用，未知时保留该路径待核实，继续其他可行路径。同一函数随后取得新的硬件证据时，排程、显式执行和复用回执都复核该候选所需的 ISA，旧检索与归档继续保留作历史重放。模板要求 `asimd` 的实现按 NEON 记入排程、实测及报告。SVE 编码另按锁定汇编器的实际探针与现有 WORD 约束选择。生成与归档核对包目录、有效汇编设置和实际探针证据。
- `plan` 输入包含 `inspection` 摘要引用、`candidate_id`、`revision`、`functions`、`generation`、`differential_tests` 和固定 `inputs` 摘要引用。每个函数用 `id` 关联检索，填写 `resources.templates`、`resources.blocks`、`resources.mappings` 和 `model_gaps`。按[资源术语](../source-migration-scan/references/plan9-corpus-integration.md#资源术语)区分三类资源。条目填写 `status`、`reason`，采用或参考时填写检索得到的 `id`。采用整函数模板时，在同一源码的 `semantics` 中固定模板契约。采用代码块模板时，注明 `source_lines` 与已核对的 `region_id`。循环区域关联完整边界和跨迭代状态，按[语义参考](plan9-semantics.md#保存函数与区域契约)登记。指令映射注明源位置与语料 ID，采用时还填写可执行规则 ID `block_id`。语料提供改写方向时记录为 `reference`，补写范围列入 `model_gaps`。对适用的直接指令规则另选算法时，在对应参考条目记录 `alternative`、源位置及依据。模型区域写 `source_lines` 和 `reason`，纯接入任务用 `integration`。局部候选用 `retained` 标出保留原逻辑的 `source_lines` 和 `reason`。宿主仍负责 ABI、状态交接和缺失语义的核对。
- 整函数和局部 SVE 候选均在 `plan` 输入增加 `regional_sve: {function_id, region_id, template_id, entry}`。`function_id` 和 `region_id` 绑定源函数及已审阅的区域，`entry` 填实际比较的业务入口。采用模板时填写交接的 `template_id`。模板不适用时保留同一源区域 ID，省略模板 ID。
- `generation.mode` 为 `instantiate`、`compose`、`candidate` 或 `patch`。工具生成指定 `package` 和 `function`。实例化填写 `template_id`，组合填写按配方实例顺序排列的 `blocks`，辅助函数生成还填写 `source_function` 与 `region`，相应代码块条目填写 `region_id`。将返回 `resource_plan` 的路径作为工具参数 `--resource-plan`。配方和模型任务在计划通过后写入隔离目录。独立模板验证仍可调用底层生成器，迁移交付中的普通 Plan 9 产物走计划和归档。
- 例如，源文件第 8 行的 `CRC32L AX, BX` 经 V45 复用时，`resources.mappings` 记录 `{"status":"use","id":"V45","block_id":"crc32c-word","source_lines":[8],"reason":"原始 CRC32C 字更新"}`。`generation.blocks` 填 `["crc32c-word"]`，配方实例的 `template_id` 填 `"crc32c-word"`。`generation.blocks` 表示组合槽位，报告资源类别仍为指令映射。
- `record` 增加 `resource_plan` 和 `resource_use` 摘要引用。实际使用文件含 `plan_sha256`、`result_tree`、`uses` 和 `model_gaps`。每项使用通过 `function_id`、`category`、`id` 和 `source_lines` 对应计划，`target` 给出该候选结果树中的 `.s` 文件、符号、`first_line`、`last_line` 和片段 `sha256`，计算摘要时用 LF 连接各行，不包含末尾换行。同一模板有多个相同的生成片段时，用 `instance_id` 指定配方中的实例。工具核对代码块模板和可执行指令规则在结果树中实际保留的指令及操作数。集成时改过生成文件的条目需要 `integration.generated` 原生成文件引用、`reason` 和 `difference`。模型条目填 `function_id`、计划数组下标 `index`、`reason` 及实际 `target` 或未用的 `disposition`。实际补写的位置也按结果树提供文件、行范围与摘要，汇编文件同时注明符号。补写实际依据的语料写入 `mapping_references`，对应同一源范围的参考条目。模型补写的汇编数据表以 `target.kind: "data"` 标明，并定位对应的 `DATA` 或 `GLOBL` 符号及范围。失败版本提供真实 `failure_log`，无需伪造结果树和使用记录。
- 辅助函数生成返回 `generator` 和 `compose_inputs`。按返回的底层 `compose` 参数和真实配方归档，将 `--recipe` 和实际使用的可选 `--decisions` 路径转成工作目录相对路径。配方和宿主保留在候选输出的 `compose-inputs/`。按同一代次关联 `source_changes.txt`、`fix_history.txt` 和生成记录。

整函数契约匹配时可用 `instantiate`，采用局部模板或可执行规则时可用 `compose`，手写的普通方案用 `patch` 归档。局部 SVE 的模型实现采用 `compose`，没有可用模板时在计划和配方均填写 `blocks: []`，提供实际 Go 声明和含 `// SVE:` 指令的汇编宿主。用相同的项目 Go、包参数和 `--feature sve` 调用生成器，保留本代探针、组装及重放证据。Go 与汇编协同方案在同代登记 Go 调用层、私有 ABI、状态接手和相关构建路径，并把整条可用路径纳入同一结果树。原汇编语义改由 Go 执行时，用 `model_gaps.source_lines` 绑定原位置，`resource_use` 指向实际 Go 文件和行范围。只负责连接且无对应源指令的 Go 改动用 `integration` 登记。同一实现可覆盖多个源入口，各入口分别记录范围和目标。

- `resource_use.entries` 对每个由 Go 与汇编共同实现的源函数填写一项 `{function_id, target, differential_tests, dispatch_tests}`。`target` 使用 `{file, symbol, first_line, last_line, sha256}` 定位该候选结果树中的实际 Go 业务入口，范围包含函数声明与代码。同文件有同名方法时，用 `Receiver.Method` 指定接收者类型与方法。Go 模型补写在 `resource_use.model_gaps[].target` 通过 `symbol` 标明所在 Go 函数，并与该入口核对。两个测试列表填写实际入口的完整 Go 测试名。差分测试同时登记在候选的 `differential_tests` 中。
- `resource_use.retained` 将计划中的保留范围定位到候选结果树。每项填写 `{function_id, index, target}`，其中 `index` 为该函数 `retained` 数组的下标。`target` 使用文件、所在符号、行范围和片段摘要定位实际保留代码。

## 首个真实入口差分通过后推广

先选一个源函数和实际调用它的业务入口。在该函数的阶段 4 资源计划中冻结 `first_entry`。例如：

```json
{
  "first_entry": {
    "file": "codec/encode.go",
    "symbol": "Encoder.Encode",
    "implementation": {"file": "codec/scan_arm64.s", "symbol": "·scanCore"},
    "test": "TestEncode/short_input",
    "overlays": [
      {"source": {"path": "drivers/entry_test.go", "sha256": "<文件摘要>"}, "target": "codec/entry_test.go"}
    ]
  }
}
```

将同一测试名加入 `differential_tests`，将驱动和输入的文件引用加入 `inputs`。仓库已有的测试随结果树锁定，额外添加的测试文件或 testdata 写入 `overlays`。夹具用相同初始数据运行独立参考和业务入口，断言所有可见结果。通过后在该具名测试中输出一行 `PLAN9_FIRST_ENTRY {"entry":"Encoder.Encode","implementation":"·scanCore","candidate_calls":N,"checked_cases":M}`。`N` 取实测候选调用次数，`M` 取完成参考比较的样本数，两项都须为正。可写状态须按[差分夹具要求](plan9-test-templates.md)准备独立副本。

生成并接入这一个入口后，在独立候选仓库暂存改动，把结果树交给执行工具：

```sh
RESULT_TREE=$(git -C "$CANDIDATE_REPO" write-tree)
python3 "$SKILL/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$CANDIDATE_REPO" \
  first-entry --plan "$PILOT_PLAN" --result-tree "$RESULT_TREE" --output reports/pilot/1
```

工具在隔离的结果树运行 ARM64 包的 `asmdecl`、交叉或原生编译、链接符号检查及这一个具名差分。Go 入口用同一次运行产生的行计数核对调用。失败会留下 `failure.json`、实际受测补丁和已产生的原始日志。差分失败时，从 `differential.jsonl` 提取最小反例，与原驱动一起在修复代次重跑。ARM64 原生执行直接用上面的命令。其他平台可加 `--qemu /绝对路径/qemu-aarch64` 做阶段 4 正确性检查。阶段 5 仍使用目标机判定分派和性能。

入口会写数据或缺少整函数只读依据时，按[写缓冲与有状态入口](plan9-test-templates.md#绑定待测入口与参考)冻结 `writable_fixture` 和一个具体子用例。参考与候选独立准备可写存储，等该子用例通过存储及结果比较后再推广。

公开 Go 函数以无函数体声明直接链接 ARM64 汇编时，在 `first_entry` 和 `resource_use.entries[].target` 填 `kind: "assembly_declaration"`。在 `regional_sve.entry` 填已确认负载中的真实入口名称。两处 `file` 和 `symbol` 都指实际参与该包 ARM64 构建的生产 Go 声明，例如 `sum_arm64.go` 的 `Sum`。`target` 的行范围和摘要覆盖完整声明。`first_entry.implementation` 填同包实际实现，例如 `sum_arm64.s` 的 `·Sum`。首例检查项目 Go 选择的声明文件、二进制中的同名汇编符号及来源，并在具名差分中核对实际经过该实现的调用次数。测试从公开声明调用两条路径，测量按相同业务入口记录分派和非零向量工作量。公开入口由 Go 函数体实现时沿用前例和 Go 覆盖证据。

对于已绑定 `business_entries` 的任务，首例还核对候选从该入口实际执行。简单的同包同步转发可用直接调用位置及覆盖证据。条件分派、间接调用或跨包调用等形式，在前台使用同一个 ARM64 测试二进制重跑具名差分并采集 CPU profile，按锁定的 Go 解码，查找同一个样本上的测试、业务入口与目标汇编。若整个入口调用链在测试启动的 goroutine 中执行，外部用例可通过 `pprof.Do` 设置 `plan9.test=t.Name()` 标签，保留样本的测试归属。调用次数为正仍需入口接入证据。原生 Linux/ARM64 若已完成采样但样本未捕获完整调用链，工具保存原始 profile，并用 GDB 在同一 ELF 上重跑原具名差分，核对运行中的完整子用例名、同栈公开入口、目标指令的可执行文件映射与实际单步执行，继续至差分通过。已命中完整调用链的采样直接用于验收。未取得证据的入口保持待验证。采样数据只用来核对调用关系，阶段 5 另测性能。

成功时将输出的 `first_entry_receipt` 文件引用原样填入这代 `record` 的 spec。已登记的业务入口经过原生调用链验证后，`record` 可以从受测结果树中定位实际 Go 方法，补齐 `resource_use.entries`，包括未修改的方法。派生记录保留提交的原始用量和原生收据，引用实际跑过的具名用例。历史归档可以用相同证据重建入口。存在公开类型别名时，以受测树及锁定的目标构建核对别名的方法归属。后续交付仍须完成该树的分派、差分和相应测量。工具绑定资源计划及代次、结果树、Go 和汇编器、编译参数、输入、链接的实际实现、具名测试及其原始日志。旧版归档仍可重放或作历史记录。在当前版继续开发或选择旧候选时，先追加新试点计划并取得证据。

v22 的每个汇编候选在阶段 4 关门前均需证明普通外部应用在生产树实际到达目标。用一份能够在原项目和最终树独立编译的单文件 Go `main`，通过已有公开 API 处理冻结输入。应用接收输入路径、输出路径两个参数，成功时写出可核对的结果并正常退出。运行 `python3 scripts/plan9_public_dispatch.py --work-dir WORK --repo REPO --spec SPEC --output DIR`。规格中的 `resource_plan`、应用源码 `caller`、已冻结输入 `input`、预期结果 `expected` 使用摘要引用。另填 `result_tree`、`function_id`、具体声明 `entry`（`file` 和 `symbol`）与生产开关 `env`。默认分派使用空 `env`。工具在干净树上编译，不加载测试覆盖文件，调试器从 `main.main` 和业务入口核对链接后的目标指令，结果文件须与 `expected` 逐字节一致。阶段 4 状态会自动定位并重验工作目录内已有的 `production.json`。缺失时显示 `prove_public_dispatch`、对应资源和树，并保留已通过的同入口比较。推广和交付填写 `production_dispatch` 引用数组。推广核对试点父树，交付核对最终树。实验和已测未采用的候选保留各自的差分和性能记录。

在同一份任务计划下，把已经通过的实现接入更多源函数时，以**通过试点的结果树**作为新资源检查的 `parent_tree`，保留试点的输入和测试名。将收据填入新资源计划的 `promotion_from`。同时提供 `promotion_targets`，键为本次覆盖的每个源函数 ID，值为其将接入的汇编 `{"file","symbol"}`。多个入口可以共享同一主体。阶段 4 在冻结推广计划时核对父树、原试点、工具链和输入，归档和选入交付时再逐个核对实际使用位置、共享主体或复制的汇编正文。当实现本身发生改变时，另做一次单源试点。推广同一实现的多个入口共用这份试点数据，进入阶段 5 后按最终树验证交付范围。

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
| `generator` | 生成路线提供 `manifest` 和 `arguments`，记录原生成调用的参数数组，省去子命令及重放时重新绑定的 `--output`、`--go`、`--build-cwd`、`--asmflag`、`--encoder`、`--cache-dir` 和 `--resource-plan`。资源计划另填 `resource_plan`。组合输入的 `--recipe` 和显式传入的限制文件 `--decisions` 使用工作目录相对路径。原调用实际使用外部编码器时提供 `encoder`。 |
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

- **阶段 3** 将已确认条件写入工作目录的 `performance_scope` 文件，顶层 `schema_version: 1` 和 `workloads`。每项含 `id`、`entry`、`input_sha256`、`conditions`、完整 `benchmark` 名、`unit`、正整数 `work_per_op`、`role`（`representative`、`boundary`、`diagnostic`）及布尔 `critical`。代表性或关键负载填写 `default_check` 检查 ID。公开默认入口或 benchmark 名与候选对照不同时，另填 `default_entry`、`default_benchmark`。可填 `max_regression`（耗时回退比例，默认 0）。`baseline_kind` 使用 `original_arm64`、`arm64_scalar` 或 `absolute`，可比基线填 `default_baseline` 变体标识。原版可运行性待核实时可留待阶段 4 决定这两个基线字段。可选 `decisions` 仅引用实际用户决定，包含 `id`、`workload`、`kind: mandatory_selection`、`source: user`、`reason` 与原 `evidence` 文件引用。 阶段 3 允许整入口回退时，同步封存[纯 Go 回退的函数与入口授权](#整入口的纯-go-回退)。
- **阶段 4** 使用 `{path, sha256}` 在生效任务计划中封存 `performance_scope` 和通过扫描后获得的 `baseline` 回执。候选比较输入继续沿用对应归档的固定用例。
- **阶段 5** 在 `selection.json` 引用 `performance_policy`（`schema_version: 1`），沿用冻结的负载字段，在各 `workloads` 项增加 `eligible_variants`、`scalar_variants` 与声明的 `best_scalar`。需要时引用已确认决定，`exceptions` 每项含 `workload`、`kind`、对应阶段 3 的 `decision` ID 和 `reason`。在 `performance_comparisons` 列出每组 `{replay, receipt}`，覆盖采用和已测未采用的变体。变体标识与实际代码对应。已归档候选使用 `<candidate_id>.r<revision>`，保留实现以稳定标识区分。`comparison.purpose: selection` 用于性能选型，规格含 `differential_tests`，两种选择开关分别执行归档的具名差分和激活测试后才计时。标量的实际路由使用 `scalar`、`go` 或 `pure_go`。比较项继续使用现有同入口收据。
- **默认入口** 的 `required_checks` 使用 `kind: performance` 和 `intent: public_default`，与候选区域对照使用不同检查 ID。用下节的 `prebuilt` 和 `intent: default` 规格；每个负载的 `default` 填 `{variant, route, test}`，激活用例在测试开关未设置时调用实际入口，从观察结果填入 `variant`、`route`、`calls` 和 `switch_unset: true`。可比负载加入 `baseline: {kind, identity, binary, tree}`，必要时指定工作目录内的独立 `checkout`。标量对照还填 `test` 和 `route`，仅同一二进制上的标量控制可用 `value` 切换。原版以生产配置运行并引用阶段 4 回执封存的原版二进制。需重建时，从相同扫描快照补封存原版构建并更新任务计划的基线引用。无原版时项目级使用绝对值，关键入口用适用的可比标量单独验收。仅测绝对值时省略 `baseline` 与 benchstat 参数。正式样本均由同一驱动按各模式交错采集。

`verify` 从原始证据生成 `performance_selection`，`publish` 复核同一契约并返回该判定。若在代表性负载上将已证实较慢的候选设为默认，或关键默认入口确认回退、对照无效，拒绝当前交付组合。仅保留原路径而尚未接入已证实更快的实现，或选型仍缺决定性的对照时，保留 `partial` 并标明原因。独立合格子集可按原有验收流程交付。恢复历史任务时，沿用仍符合条件的原始样本，按当前规则重算选型结论，仅补缺失的比较。

### 交付验收

将拟交付的公共补丁和选中代次按应用顺序写入 `selection.json`，从 `base_commit` 的树重建候选比较后选定的组合。用下述 `prepare` 和 `run` 统一完成该树的锁定工具链双架构构建、适用 asmdecl、具名实机差分、实际分派与回退、覆盖和性能验收。包括独立子集在内，每个拟交付组合均须有自己的适用验收证据。

- `schema_version` 为 1，`base_commit` 指初始快照。`common` 是已确认的公共改动，每项记录 `id`、`parent_tree`、`result_tree`、`patch`。普通 Plan 9 走 `candidates`，按应用顺序引用选中代次的 `replay.json`。
- 混合路线的公共补丁沿用扫描的[来源清单](migration-workspace.md#按来源准备-devkit-扫描)，补记新增路径时在该条 `common` 的 `assembly_routes` 引用扩充清单。改动 Native 生成物或 CGO/GAS 汇编时在 `assembly_evidence` 中逐项附 `{path, evidence}`。证据文件包含 `schema_version: 1`、`route`、`path`、该补丁的 `parent_tree`、`result_tree`、实际 `method` 和 `log` 引用。Native 的 `method` 填实际使用的生成器或构建目标。来源清单已登记该方法时须一致，未登记时从来源证据或本次执行日志核对。CGO/GAS 记录实际 C 构建方法与日志。为最终树设置 `kind: specialty`、受影响的 `paths` 及相应运行用例。按实际路径和方式验证后交付，旧归档继续支持原有 `native_assembly`。
- 文件引用包含 `path` 和 `sha256`，路径为工作目录相对路径。 `paths` 是预期交付的完整改动路径集合，重命名包含两端，由工具与整棵树的实际差异核对。公共补丁先于候选应用；候选改动以前一棵集成树为起点。共享文件冲突时重新登记集成版本并复验受影响入口。
- 每个未选中的已计划代次写入 `excluded`，填写 `candidate_id`、`revision`、`reason` 和 `status`。未生成用 `not_generated`，生成失败用 `generation_failed`，已测未采用用 `tested_not_selected` 并附 `evidence`，已生成仍待验证用 `unverified`。撤回已集成路径用 `withdrawn`，附 `withdrawal.proposal` 指向曾选中该代的准备记录，`withdrawal.paths` 标出恢复路径涉及的文件。工具核对旧提案、当前树和相关候选差异。
- 汇编实现覆盖按最终 Git 树核对。准备交付时，使用任务计划锁定的 Go、目标 GOOS、arm64 和构建标签读取包的 `SFiles`，再核对每个已选文件内的 `TEXT` 符号和源行。影响文件选取的环境写入 `build_context.env`，例如 `{"CGO_ENABLED":"0","GOARM64":"v8.2","GOFLAGS":"","GOEXPERIMENT":""}`；在阶段 5 验证规格的 `env` 复用对应目标的设置。通用文件名配 `//go:build arm64` 与 `_arm64.s` 走同一规则。阶段 5 使用每个成功的 `arm64_build` 的实际 Go、工作目录、环境、构建参数及目标包，读取目标与依赖包的 `SFiles` 并保存 `assembly-inputs.json`。在这些实测构建中选入的已登记汇编须与准备交付时一致，覆盖范围中的文件也须实际选入。两份清单不一致时，按实测配置核对构建标签、CGO、工作目录及包范围，重新准备并验证交付树。阶段 6 核验同一交付树的构建记录与清单摘要。历史提案缺少实际选中文件的构建记录时，沿用原候选和交付树重新执行 prepare 与阶段 5 验证，再提交发布。
- 多条 ARM64 交付构建使用不同标签或包范围时，在 `build_context.arm64_builds` 以阶段 5 的 `arm64_build` 检查 ID 逐组固定目标，例如 `{"fast":{"args":["-tags=fast","."]},"portable":{"args":["."]}}`。每组使用该构建的完整 `args`，可附仓库相对 `cwd` 和覆盖公共设置的 `env`。工具按每条构建的实际包和依赖独立核对文件，再用并集计算交付覆盖。
- `required_checks` 逐项给出稳定的 `id`、`kind`。构建使用 `amd64_build` 和 `arm64_build`。包含采用的候选时执行 `asmdecl`，并按 `candidate_id`、`revision` 核对各代的 `differential`、`dispatch`、`coverage`、`performance`。差分覆盖该代配方中的 `differential_tests`。组合候选中 `resource_use.entries` 列出的测试须分别出现在同一 `candidate_id` 和 `revision` 的 `differential`、`dispatch` 检查中。实际撤回且回退路径涉及本次交付时，用撤回代次的 `candidate_id` 和 `revision` 关联 `fallback` 检查。测试项的 `tests` 使用完整 Go 测试名称。
- `verify.json` 提供 `schema_version: 1`、`go` 的绝对 `path` 和 `sha256`，以及以检查 ID 为键的 `checks`。可选 `overlays` 按 `target`、`source` 加入新的 `*_test.go` 或 `testdata/` 文件，核对归档输入摘要。构建项提供 `args` 如 `["./..."]`，需留存构建输出时指定本项证据目录下的 `output`。实机测试项提供 `package`、可选 `build_args` 和 `test_args`。省略运行选择器时，验证器只选择本检查所需的具名测试；项目要求更广范围时，可显式设置运行参数，仍核对每个必需测试实际执行。覆盖与性能驱动通过 `argv` 接收 `@BINARY@` 和 `@EVIDENCE_DIR@`，登记驱动 `inputs` 和预期 `artifacts`；受管理交付还需按下节提供 `summary`。

```bash
python3 "$SKILL_DIR/scripts/plan9_patch_gate.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  prepare --selection "$WORK_DIR/build/selection.json" --output "$WORK_DIR/build/delivery"
python3 "$SKILL_DIR/scripts/plan9_verify.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  run --proposal "$WORK_DIR/build/delivery.proposal.json" --spec "$WORK_DIR/build/verify.json" \
  --output "$WORK_DIR/build/delivery-verification.json"
```

校验器从同一树派生验证副本并产出验证回执。同次运行中，构建配置匹配的检查共用测试二进制。执行环境、输入和二进制相同时，已有包测试的逐用例日志可满足后续具名断言，按下节的复用条件核对。每个检查保留自己的 ID、用途及证据引用。覆盖和性能各自取证。该记录关联交付提案、基线和结果树、构建参数、临时驱动、实际测试二进制、执行过的用例、退出状态、日志和其他取证产物。差分、实际入口、回退、覆盖、性能按适用项在 arm64 实机验证。试验性本地依赖映射仅用于诊断；交付配置下的关键入口需复验。在 `fix_history.txt` 关联这些记录和历次失败结果。

### 向量候选对账

新激活的托管任务计划记录 `regional_review_version: 1`。阶段 4 用本轮 `inspect`、实际目标特性和语义证据核对已排定的普通 Plan 9 函数。用 `plan9_replay.py regions --inspection <路径>` 查看本轮检索中的候选队列，结合 `automatic_regions` 和已落盘的语义说明核对宿主条件。逐项处理返回的 `functions[].candidates`，其中包含自动识别的源区域、阶段 2/4 登记的路径，以及已证实等价的整函数 SVE 模板。整函数项用 `scope: "whole_function"`、`region_id: "whole-function-<模板 ID>"` 和 `generation_route: "instantiate"`。整函数检索给出待核对模板时，先处理 `review` 的 `review_template_contract`，核对当前源码的签名、边界及副作用。确有冲突时，在绑定源码摘要的模板审查里记录 `status: "inapplicable"`，用 `mismatch` 指明 `signature`、`boundary` 或 `effects`，并在 `reason` 引用具体差异。已经证实匹配或阶段 2 已独立确认的路径仍须生成。生成候选时沿用工具给出的 ID，填写实际业务入口，即使该函数也有局部候选。可跨区域复用同一内核，每个区域仍要证明真实入口命中。整函数回退时继续处理这份清单。在 `selection.vector_reviews` 为每个已排定的源函数登记一项 `{function_id, inspection, regions}`。`inspection` 使用当前检索的 `{path, sha256}` 引用。

| `regions` 条目 | 字段 |
|---|---|
| 已关联整函数或局部 SVE 候选 | `{region_id, template_id, candidate_id, revision}`。使用该源区域的 ID 与本代实际使用的模板 ID。模型独立实现时省略模板 ID。 |
| 未构成已发现路径的排查项 | `{region_id, template_id, status: "not_applicable", reason, evidence: {path, sha256}}`。仅记录排查结论。已发现路径使用此状态会被工具拒绝。 |

`regions` 为空时在函数条目填写 `reason`，说明检索及人工复核所得结论。清单中已有检测结果时，空数组会列出每个未生成项。局部候选的来源、实际入口和代次由本代 `regional_sve` 及其归档核对。较早失败仍在历史中保留，同一区域的后续修订可补齐原缺口。

实际生成但未接入宿主、尚缺差分或未测量的候选按原因登记为未完成。局部候选使用 `tested_not_selected` 时，在 `selection.excluded` 的 `evidence` 引用该代的[同入口对照收据](#同入口对照收据)。整函数回退、其他 ISA 的数据和内核直调可用于分析，局部选型需要实际入口取证。

`prepare` 将逐区域处置写入 `resource_usage.regional_sve`，保留实际 `status`。有待处理项时通过 `next_stage` 指向补做阶段，缺少或未完成生成时回阶段 4，缺实测证据时回阶段 5。向量候选对账与 `implementation_coverage` 分别核对。缺少阶段 4 所需的生成、检索或入口证据时，`prepare` 拒绝该交付提案。可准备的提案返回 `completion` 和 `pending_sve`。有待办就按 `next_stage` 在本轮继续执行。`publish` 复查最新登记并拒绝带有 SVE 待办的最终发布。客观阻断时保留提案、实际失败记录和阶段性报告。

### 同入口对照收据

对局部 SVE 候选，在已归档的候选树内构建测试二进制。在原生 Linux/arm64 上用同一个二进制按以下规格分派对照和候选。从真实业务入口调用，并以已验证的参照检查结果一致。试验性输入、测试驱动和测量产物留在工作目录。

- 比较规格 JSON 包含 `schema_version: 1`、`check_id`、`candidate_id`、`revision`、`result_tree`、`entry`、`function_id`、`region_id`、适用的 `template_id` 和 `switch_env`。`result_tree` 使用实际受测树。采用候选的最终复验使用交付提案的树，被排除候选的选型证据使用该代归档的树。
- 每条 `workloads` 包含 `id`、`input: {path, sha256}`、`unit`、`work_per_op`、`conditions`、`benchmark` 和 `selector`。`benchmark` 为原始结果中的完整测试名，含 CPU 后缀，`selector` 为传给 `-test.bench` 的选择表达式。`modes.baseline` 与 `modes.candidate` 各填写开关 `value`、期望实际命中的 `route` 及具名 `test`，两条模式使用不同的开关值。整函数和局部 SVE 收据都在规格顶层列出该归档的 `differential_tests`，驱动在两种模式下执行这些用例。同一负载的两个开关均走相同回退时，收据保留分派和差分证据，该行不参与快慢排名。同份收据中其他负载的有效 A/B 仍可用于选型。区域 SVE 对照至少有一个负载实际切换到 SVE。工作负载输入必须与候选归档中固定的验证输入一致，激活测试名与 `resource_use.entries` 的 `dispatch_tests` 一致。
- 驱动用 `PLAN9_ENTRY_WORKLOAD` 和 `PLAN9_ENTRY_INPUT` 选择同一输入。每个激活测试以具名用例调用实际业务入口并核对路径和结果，使用 `fmt.Printf` 输出可由 `test2json` 归于该用例、以 `PLAN9_ENTRY ` 开头的独立 JSON 事件行。JSON 对象包含 `entry`、`workload`、实读的 `input_sha256`、`unit`、`work_per_op`、命中的 `route` 和正整数 `calls`。声称实际命中 SVE 或区域 NEON 候选时分别使用 `route: "sve"`、`route: "neon"`，在负载记录中另报正整数 `vector_work`，并携带规格指定的 `function_id`、`region_id`、`template_id`。在该候选的实际向量循环越过守卫、以非空谓词处理数据后，累加活动元素、处理字节或非空批次，固定单位。在不计时的激活进程读取计数变化或汇编返回的实际进度。入口调用数、输入总长和通用 `committed` 均不能充当该计数。全程走守卫回退时填实际回退路由，`vector_work` 为零或省略。入口、工作量或分派与规格不一致时无法形成可用收据。激活运行已按相同模式、输入、环境及命令执行指定差分且具名断言通过时，可复用其证据。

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

**先明确本轮要证明什么。** 修复迭代先运行已归档的最小失败用例和受影响入口。把参考、输入/种子、启动参数和断言存进工作目录，后续代次直接重放。涉及共享代码、构建标签、ISA 分派或 ABI 的改动扩大到对应调用者和目标配置。收敛的提案再做完整交付验收，给每项检查保留自己的 ID 和事实依据。

| 已有记录 | 下一步 |
|---|---|
| 同一提案已有完整通过回执，只需恢复交付或改报告 | 用下方 `check-existing` 核验当前验收规格、原始日志、二进制及驱动证据。核验通过直接沿用回执；发现缺失、变更或此前有未完成项，进入增量执行。目标机或性能测量条件已变且要证明新条件时，重新测量对应项。 |
| 本轮本来就要跑某个包的原生测试 | 在同类检查中先排这一项，按包用 `test_args: ["-test.run=."]` 指定全套。相同程序、输入、环境的后续具名检查默认可读取同一份 `test2json`。要有该用例或子用例的 `run`、`pass` 和包整体通过；只跑一个子用例产生的父用例 PASS 不能据此认定兄弟用例也跑过。强制复跑、race、不同标签和不同分派分别处理。无需全包时继续选最小具名用例。 |
| 上轮在部分检查后失败或中断并留下回执 | 对输入和状态均已封存的确定性具名测试，在首轮 `verify.json` 的相应检查中设 `"reusable_result": true`。下一轮 `run` 增加 `--resume "$PREVIOUS_RECEIPT"` 并指定**新的** `--output`。验证器重建当前二进制并核对原始执行、输入、配置和主机。可复用项在新回执中指向原始执行，失败、旧格式缺证、条件变化或日志损坏的项实际再跑。需要新随机样本、外部服务或独立重复观测的用例保留实际执行。 |
| 上轮正式 bench 已通过，覆盖等后续检查失败 | 同一 `run --resume` 流程检查 `prebuilt` 的同入口和公开默认态性能收据。在实际运行环境复核构建树、ELF、主机、亲和性、系统公开的测量核调频策略、输入、Go、benchstat 和采样配置，并校验首次执行的激活日志及原始样本。条件一致时直接使用原采样，继续未通过项。旧收据缺少条件、样本损坏或当前配置有变时重新实测。 |
| 实机覆盖已完成一部分 | 用[按已取证结果补缺](plan9-coverage.md#按缺边续跑)核对同一最终二进制和有效轨迹，按具名用例只采仍缺的分支方向。只有普通测试 PASS 时可沿用该输入，分支还要取证。历史记录无法绑定二进制时也只沿用驱动和输入。 |
| 多个候选共同影响一个公开入口 | 功能、分派通过后，对有冻结性能策略的组合先做正式无跟踪交错测量。工具用同一批正式样本作出选型判定。组合被拒收时，将覆盖登记为受阻，改选后对新二进制复验。通过的组合继续补覆盖；仍需满足的代表性负载、样本数和显著性要求依原策略执行。 |

核验同一提案已有的完整结果：

```bash
python3 "$SKILL_DIR/scripts/plan9_verify.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  check-existing --proposal "$PROPOSAL" --spec "$VERIFY_SPEC" --verification "$PREVIOUS_RECEIPT"
```

按项记录实际执行、同轮共用或跨轮引用的来源，以及必须重跑的条件。回执的 `elapsed_seconds` 是本轮该项实际花费，包含核验开销；统计阶段墙钟时保留实测区间和复用项数。历史记录没有分项时间时注明估算。

源码树或交付提案改变时为新树生成验收记录，沿用仍适用的驱动、断言和历史反例。纯 Go/Plan 9 构建可在首轮规格的 `env.GOCACHE` 显式填写工作目录内固定的绝对路径，让 Go 自己按构建输入复用依赖编译结果。含外部 C 库或自定义编译工具时，按这些输入的版本隔离缓存。需要跨轮重建相同二进制时，若项目允许，可从首轮起固定 `build_args: ["-trimpath"]`，并保持构建条件一致。阶段 4 的基线、候选开关测量、最终公开默认态按各自用途记录。正式负载、基线、分派或采样条件变化时，另行同场交错采样；在 `fix_history.txt` 关联原始证据和新运行。

## 阶段 6 的补丁发布

适用本流程时，用准备并验证过的提案生成补丁。工具按基线与交付树生成临时差异，在干净基线的隔离副本实际应用，再用 Git tree ID 核对完整结果。通过后写入 `reports/migration.patch`。`prepare` 固定当时的生效任务计划，`publish` 对账本轮各代记录。生效计划改变后重新准备提案并核验交付树。

未被采用候选覆盖的任务函数写入 `function_dispositions`，每项包含 `function_id`、`status`（`retained`、`not-generated`、`unverified`）和 `reason`。`retained` 提供 `target` 以最终树中的文件、所在符号、行范围和片段摘要定位实际保留实现，另在 `fallback_tests` 列出由不带候选 ID 和代次的 `fallback` 检查覆盖的具名测试。保留 ARM64 汇编时另提供 `asmdecl`，以及不带候选 ID 和代次的 `coverage` 检查。其 `scope` 用 `path`、`symbol`、`variant` 指明最终汇编。缺少对应证据时保留 `partial`。局部 SVE 对账已关闭时，合格子集通过自身交付验收后仍可发布，`completion: partial` 时报告未交付或无法确认的范围。正常完成须满足同一交付树的阶段 5 验收和发布返回的 `completion: complete`。提案的 `completion` 先描述源码对账；发布结果合并性能选型判定。发布返回的 `resource_summary` 提供逐函数核验结果。发布受阻时，从已准备提案的 `resource_usage`、失败记录和实际验证结果汇总第八节。提案尚未生成时直接引用已有原始记录并注明对账缺口。

新任务默认允许 Go 与汇编共同完成各入口。生效任务计划启用 `full_assembly` 时，在源码实现对账之外，`prepare` 和 `publish` 对每个已排定的 AMD64 `TEXT` 输出 `assembly_coverage`，结合实际资源用法、模型补写及最终树中的 ARM64 汇编位置核对源指令范围。Go 接入可登记为零源行的集成改动。仅有 Go 包装、只实现局部、目标在后续改动中失效、或把普通实现登记为只转发或返回的汇编桩，整轮标记为 `partial`。

### 整入口的纯 Go 回退

阶段 3 在同一份 `performance_scope.pure_go_fallbacks` 中按源函数和真实入口记录实际决定。每项填 `id`、`function_id`、`entry`、布尔 `allowed`、`source`（`user` 或 `delegated`）、`reason` 和引用用户决定或委托原文的 `evidence`。委托必须覆盖该回退，保留用户禁止项。阶段 4 从已封存范围取证，继续完成已登记的可行区域。显式全汇编要求沿用全汇编验收。

回退变动仍走 `common`，每个保留的源函数在 `function_dispositions` 中填 `status: retained`、`target`、`reason` 和 `fallback_tests`。在工作目录中为每个绑定的业务入口准备回退规格，填写 `inspection`、`function_id`、`entry` 和本页首例格式的 `first_entry`。其中 `kind` 取 `go_fallback`，`file`、`symbol` 指实际业务入口，`implementation` 与该函数的 `target` 一致，含生产 Go 文件、符号、对应可执行覆盖区间的起止行及片段 SHA-256。复用首例的具名差分、外部测试输入及适用的可写状态隔离用例。

```bash
python3 "$SKILL_DIR/scripts/plan9_patch_gate.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  fallback-entry --spec "$FALLBACK_SPEC" --result-tree "$RESULT_TREE"
```

把返回的 `first_entry_receipt` 依次放入该函数的 `fallback_entries`。工具核对 ARM64 二进制执行过具名差分、生产 Go 入口和目标实现区间有覆盖。直接转发核对调用位置，复杂分派另核对同一次 CPU 采样中的调用链。阶段 4 的 `check` 识别对应回执。准备交付时逐项核对拟交付的最终树、用户决定、保留实现和回退测试，所有可行向量方向仍需独立完成核对；最终树变动后重跑相关入口差分。阶段 5 使用已锁定的 Go、原外部输入和实际入口所属包，在实机运行具名回退用例。首例只需证明所登记的实现确实执行，多出口 Go 函数可由各自用例覆盖适用分支。失败试验、反例和未采用汇编仍留在各自原始归档。

```bash
python3 "$SKILL_DIR/scripts/plan9_patch_gate.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  publish --proposal "$WORK_DIR/build/delivery.proposal.json" \
  --verification "$WORK_DIR/build/delivery-verification.json"
```

阶段 6 对普通 Plan 9 运行 `plan9_patch_gate.py --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" report`，复核由 `publish` 生成的发布回执和实际补丁。只有返回的 `patch` 可列为正式交付物。
