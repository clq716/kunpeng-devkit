# 普通 Plan 9 候选重放与补丁准入

适用于主项目中的普通 Plan 9 迁移与优化。生成、取证和补丁校验均在项目外的同一轮 `WORK_DIR` 内执行。始终使用独立候选仓库中的 `MIGRATION_BASE_REV`，原项目和 `BASELINE_ROOT` 只读。独立源码根和 Native 沿用各自的迁移及交付流程。

## 阶段 4 与 5 的候选归档

首次生成前按[逐函数记录要求](../source-migration-scan/references/plan9-corpus-integration.md#阶段-4--5--6-的记录)登记三类资源和拟运行的用例。给每个候选预留 `reports/plan9-candidates/<candidate_id>/<revision>/`，由工具写入封存清单。先保留候选起点的 Git tree ID，再在隔离副本生成及接入。阶段 5 每次修复前追加新代次及计划，使用同一候选 ID，并保留此前的反例。修复可以沿用前代代码，归档时仍保存从起点到该代的完整差异。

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

生成失败时也运行 `record`，以 `failure_log` 指向该轮真实错误日志，`inputs` 指向留存的部分产物。本代归档标为生成失败。成功归档包含原生成清单、输出和输入的摘要、Go/汇编器指纹及普通 Plan 9 所需的授权证据。重放以原参数调用同一个生成入口，按文件比对生成结果和实际编码路线，再把接入补丁应用到隔离起点，核对整棵结果树。手写路线直接恢复同一完整差异。补齐材料或修改输入时写入新代次。

```bash
python3 "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  record --spec "$WORK_DIR/build/record-decode-2.json"
python3 "$SKILL_DIR/scripts/plan9_replay.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  replay --recipe "$WORK_DIR/reports/plan9-candidates/decode-arm64/2/replay.json" \
  --output "$WORK_DIR/build/decode-replay-2"
```

## 阶段 5 的交付树与验证记录

先在候选副本复跑旧代反例，记录产物、日志和结果。验证一个可能失败的接入时，可用下述 `prepare` 和 `run` 构造同一树的记录。采用前按既有正确性、覆盖和性能规则选型。将拟交付的公共补丁和选中代次按应用顺序写入 `selection.json`，从 `base_commit` 的树重建待验证源码。即使只交付独立子集，也为实际交付的组合重建并复验。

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

## 阶段 6 的补丁发布

适用本流程时，用准备并验证过的提案生成补丁。工具核对提案、候选、验证记录及证据摘要，按基线与交付树全量生成临时差异。在干净基线的隔离副本检查并实际应用，再用 Git tree ID 核对完整结果。通过的产物才写入 `reports/migration.patch`，以本轮工具结果为准。无合格补丁时仍生成阶段性报告，第八节列出阻断证据和各轮候选历史。

```bash
python3 "$SKILL_DIR/scripts/plan9_patch_gate.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  publish --proposal "$WORK_DIR/build/delivery.proposal.json" \
  --verification "$WORK_DIR/build/delivery-verification.json"
```

## Huffman 解码失败反例

修复一代时归档其解码汇编、Go 声明、架构标签和分派。差分驱动固定压缩输入、切块方式及输出容量，比较输出内容、写入量、错误和契约规定的续跑状态。原 fastgo v03 记录的 360 KB 多块流在偏移 `49764` 首次不同，汇编写出 `58417` 字节，Go 写出 `58425` 字节。差分失败的版本及专属分派从交付组合排除，恢复 `decode_other.go` 的纯 Go 入口并复验。第八节仍关联这一代的生成、修复和失败。

v03 已留存最后一代候选源码和历史差分记录，原 360 KB 输入、完整驱动及各轮快照缺失。追溯时注明缺口，新构造的回归输入使用独立用例 ID。
