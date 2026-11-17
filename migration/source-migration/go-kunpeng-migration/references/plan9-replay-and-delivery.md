# 普通 Plan 9 候选重放与补丁准入

适用于主项目中的普通 Plan 9 迁移与优化。生成、取证和补丁校验均在项目外的同一轮 `WORK_DIR` 内执行。始终使用独立候选仓库中的 `MIGRATION_BASE_REV`，原项目和 `BASELINE_ROOT` 只读。独立源码根和 Native 沿用各自的迁移及交付流程。

## 阶段 4 的检索与生成检查

阶段 2 的 CFG 及任务线索交给[并行转换](plan9-parallel-migration.md)。阶段 4 成功运行 DevKit 后，使用 `plan9_tasks.py plan` 冻结 `asm_graph/task-plan.json`。普通 Plan 9 主项目统一用下面的入口，包括手写、模型补写和规划后撤回的候选。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  inspect --spec "$WORK_DIR/build/inspect.json" --output "$WORK_DIR/asm_graph/inspect-decode-1.json"
python3 -B "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  plan --spec "$WORK_DIR/build/resource-plan.json"
```

- `inspect` 输入包含 `schema_version: 1`、`task_plan` 摘要引用、`task_id`、`parent_tree`、`go_version`、实际 `features` 和 `functions`。每个函数有任务中的 `id`、整函数语义 `query`、可选 `abi` 和 `signature`、已审核 `semantics` 摘要引用或 `region_queries`。CFG 缺失时提供 `cfg_gap` 及基于源码的区域查询。输出绑定源指令、可达范围、事实文件、区域发现、三类检索结果和耗时。
- `plan` 输入包含 `inspection` 摘要引用、`candidate_id`、`revision`、`functions`、`generation`、`differential_tests` 和固定 `inputs` 摘要引用。每个函数用 `id` 关联检索，填写 `resources.templates`、`resources.blocks`、`resources.mappings` 和 `model_gaps`。三个数组中的条目填写 `status`、`reason`，采用或参考时填写检索得到的 `id`。块和映射注明 `source_lines`，采用映射时同时指定关联的 `block_id`。主动更换算法时，在对应参考规则记录 `alternative`、源位置及选择依据。模型区域写 `source_lines` 和 `reason`，纯接入任务用 `integration` 说明。局部候选以 `retained` 标出保留原实现的 `source_lines` 及 `reason`。宿主仍负责 ABI、状态交接和缺失语义的核对。
- `generation.mode` 为 `instantiate`、`compose`、`candidate` 或 `patch`。工具生成指定 `package` 和 `function`。实例化填写 `template_id`，组合填写按配方实例顺序排列的 `blocks`，辅助函数生成还填写 `source_function` 与 `region`，相应代码块条目填写 `region_id`。将返回 `resource_plan` 的路径作为工具参数 `--resource-plan`。配方和模型任务在计划通过后写入隔离目录。独立模板验证仍可调用底层生成器，迁移交付中的普通 Plan 9 产物走计划和归档。
- `record` 增加 `resource_plan` 和 `resource_use` 摘要引用。实际使用文件含 `plan_sha256`、`result_tree`、`uses` 和 `model_gaps`。每项使用通过 `function_id`、`category`、`id` 和 `source_lines` 对应计划，`target` 给出最终 `.s` 文件、符号、`first_line`、`last_line` 和片段 `sha256`，计算摘要时用 LF 连接各行，不包含末尾换行。集成时改过生成文件的条目需要 `integration.generated` 原生成文件引用、`reason` 和 `difference`。模型条目填 `function_id`、计划数组下标 `index`、`reason` 及实际 `target` 或未用的 `disposition`。失败版本提供真实 `failure_log`，无需伪造结果树和使用记录。
- 辅助函数生成返回 `generator` 和 `compose_inputs`。按返回的底层 `compose` 参数和真实配方归档，将其中的 `--recipe`、`--decisions` 路径转成工作目录相对路径。配方和宿主保留在候选输出的 `compose-inputs/`。按同一代次关联 `source_changes.txt`、`fix_history.txt` 和生成记录。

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
| `generator` | 生成路线提供 `manifest` 和 `arguments`，记录原生成调用的参数数组，省去子命令及重放时重新绑定的 `--output`、`--go`、`--build-cwd`、`--asmflag`、`--encoder`、`--cache-dir`。组合输入的 `--recipe` 和授权 `--decisions` 使用工作目录相对路径。原调用实际使用外部编码器时提供 `encoder`。 |
| `differential_tests`、`inputs` | 固定的 Go 测试名称及验证文件。每个文件为工作目录相对路径，或含 `path` 和项目相对 `target` 的对象。修复保留此前的用例和输入，可追加反例。三类资源及依据仍写入 `source_changes.txt` / `fix_history.txt`。 |

新增临时 `*_test.go` 或 `testdata/` 文件时，用 `{path, target}` 固定归档文件与测试包中的目标路径。交付验收通过 `verify.json` 的 `overlays` 将同一文件装入该路径，保留归档摘要。

生成失败时也运行 `record`，以 `failure_log` 指向该轮真实错误日志，`inputs` 指向留存的部分产物。本代归档标为生成失败。成功归档包含原生成清单、输出和输入的摘要、Go/汇编器指纹及普通 Plan 9 所需的授权证据。重放以原参数调用同一个生成入口，按文件比对生成结果和实际编码路线，再把接入补丁应用到隔离起点，核对整棵结果树。手写路线直接恢复同一完整差异。补齐材料或修改输入时写入新代次。

```bash
python3 "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  record --spec "$WORK_DIR/build/record-decode-2.json"
python3 "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  replay --recipe "$WORK_DIR/reports/plan9-candidates/decode-arm64/2/replay.json" \
  --output "$WORK_DIR/build/decode-replay-2"
```

## 阶段 5 的交付树与验证记录

### 候选比较

用阶段 5 现有的构建、差分和 benchmark 入口在各候选的隔离副本串行验证。先执行共有的最小差分和适用的关键边界用例，修复后先复跑该候选已知反例。正确性失败时记录并修复或撤回，性能测量留给通过正确性验证的适用候选。以相同对照、输入、工作量和测量条件按[性能规则](kunpeng-920b-performance.md#测量与接受)比较后决定采用。按候选和版本保存源码、二进制身份及结果；可行但尚未完成验证的路线保留待验证。完整分支取证和 `prepare` / `run` 交付准入安排在选定交付组合之后。

### 交付验收

将拟交付的公共补丁和选中代次按应用顺序写入 `selection.json`，从 `base_commit` 的树重建候选比较后选定的组合。使用下述 `prepare` 和 `run` 对确切的交付树完成双架构构建、差分、实际分派与回退、覆盖和性能验收。即使只交付独立子集，也须验收该子集的实际组合。

- `schema_version` 为 1，`base_commit` 指初始快照。`common` 是已确认的公共改动，每项记录 `id`、`parent_tree`、`result_tree`、`patch`。同一主源码根的公共补丁如有 Native 汇编新增或修改，按 `native_assembly` 列出 `path` 和 `evidence` 引用。普通汇编走 `candidates`，按应用顺序引用选中代次的 `replay.json`。同一基线其余已归档版本写入 `excluded`，记录 `candidate_id`、`revision`、`reason`，可附验证记录的 `evidence`。缺历史归档时提供证据引用。
- 文件引用包含 `path` 和 `sha256`，路径为工作目录相对路径。 `paths` 是预期交付的完整改动路径集合，重命名包含两端，由工具与整棵树的实际差异核对。公共补丁先于候选应用；候选改动以前一棵集成树为起点。共享文件冲突时重新登记集成版本并复验受影响入口。
- `required_checks` 逐项给出稳定的 `id`、`kind`。构建使用 `amd64_build` 和 `arm64_build`。包含采用的候选时执行 `asmdecl`，并按 `candidate_id`、`revision` 核对各代的 `differential`、`dispatch`、`coverage`、`performance`。差分覆盖该代配方中的 `differential_tests`。撤回某候选的所有版本时，以其 `candidate_id` 关联 `fallback` 检查。测试项的 `tests` 使用完整 Go 测试名称。
- `verify.json` 提供 `schema_version: 1`、`go` 的绝对 `path` 和 `sha256`，以及以检查 ID 为键的 `checks`。可选 `overlays` 按 `target`、`source` 加入新的 `*_test.go` 或 `testdata/` 文件，核对归档输入摘要。构建项提供 `args` 如 `["./..."]`，需留存构建输出时指定本项证据目录下的 `output`。实机测试项提供 `package`、可选 `build_args` 和 `test_args`。覆盖与性能沿用现有断言和测量流程，通过驱动 `argv` 接收 `@BINARY@` 和 `@EVIDENCE_DIR@`，登记驱动 `inputs` 和预期 `artifacts`。驱动用机器可判定的退出状态返回覆盖和性能验收结果。

```bash
python3 "$SKILL_DIR/scripts/plan9_patch_gate.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  prepare --selection "$WORK_DIR/build/selection.json" --output "$WORK_DIR/build/delivery"
python3 "$SKILL_DIR/scripts/plan9_verify.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  run --proposal "$WORK_DIR/build/delivery.proposal.json" --spec "$WORK_DIR/build/verify.json" \
  --output "$WORK_DIR/build/delivery-verification.json"
```

校验器从同一树派生验证副本，按锁定 Go 实际执行并产生验证记录。该记录关联交付提案、基线和结果树、构建参数、临时驱动、实际测试二进制、执行过的用例、退出状态、日志和其他取证产物。差分、实际入口、回退、覆盖、性能按适用项在 arm64 实机验证。试验性本地依赖映射仅用于诊断；交付配置下的关键入口需复验。在 `fix_history.txt` 关联这些记录和历次失败结果。

### 结果复用与复测

| 情形 | 证据处理 |
|---|---|
| 比较新候选或修复版本 | 沿用仍适用的用例、输入、断言、对照、benchmark 和覆盖驱动。旧代失败反例先复验。 |
| 同一验证对象和条件 | 候选代次、受测源码及二进制摘要、实际入口、工具链与构建参数、目标机及适用 ISA/VL、用例输入和断言均一致时，可引用该次对应检查的原始证据。性能还须核对负载、采样条件、对照及样本可比性。 |
| 源码、声明、共享分派、依赖或构建配置变化 | 核对受影响函数、调用链、实际分派及二进制，复测适用的构建、差分、回退、覆盖或性能。交付提案或源码树改变后，针对新提案和交付树生成验证记录。 |
| 新增或改变用例、对照、运行环境或测量口径 | 重跑受影响的断言、覆盖或性能比较。最佳标量对照、实际入口或负载变化时，重新建立相应的可比性能证据。 |

恢复同一交付提案或仅修订报告时，可沿用仍符合本轮验收条件、能通过准入校验的验证记录及其原始证据。候选比较记录继续用于选型和历史，交付准入以绑定本次提案和交付树的验证记录为准。引用既有证据和重新执行的项目均在 `fix_history.txt` 写明对象、理由或变更原因。

## 阶段 6 的补丁发布

适用本流程时，用准备并验证过的提案生成补丁。工具核对提案、候选、验证记录及证据摘要，按基线与交付树全量生成临时差异。在干净基线的隔离副本检查并实际应用，再用 Git tree ID 核对完整结果。通过的产物才写入 `reports/migration.patch`，以本轮工具结果为准。无合格补丁时仍生成阶段性报告，第八节列出阻断证据和各轮候选历史。受管理的普通 Plan 9 交付由 `prepare` 和 `publish` 对账本轮所有已登记计划。未归档的已计划代次写入 `excluded` 并引用计划或失败证据。未被采用候选覆盖的任务函数写入 `function_dispositions`，每项包含 `function_id`、`status`（`retained`、`not-generated`、`unverified`）和 `reason`。发布返回的 `resource_summary` 指向第八节所需的核验结果。

```bash
python3 "$SKILL_DIR/scripts/plan9_patch_gate.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  publish --proposal "$WORK_DIR/build/delivery.proposal.json" \
  --verification "$WORK_DIR/build/delivery-verification.json"
```
