# 计划、生成和记录

## 1. 任务文件

相对 `$WORK_DIR`。模型仅写计划和 C。

| 数据 | 位置 | 写入方 |
| :--- | :--- | :--- |
| 函数摘要 | `reports/<slug>_briefs.json`、`.md` | `plan9-cfg/brief.py` |
| 实现计划 | `build/csrc/<包>/plan.json` | 模型（`plan9_plan.py validate`） |
| 批次清单 | `build/csrc/<包>/<包名>__<输出名>_batch.json`、`materialize.json` | `plan9_plan.py materialize` |
| 生成记录 | `reports/plan9/<包>/<输出名>.build.json` | `c2plan9.py --build-record` |
| 入口映射 | `reports/migration_state.json` 的 `required_targets[].symbol_map` | `state_manager.py entry --source-symbol` |
| 归档 | `reports/csrc/`、`reports/csrc_manifest.json` | `migration_workspace.py patch` |

## 2. plan.json

每个 C 函数生成一入口，可认领多源。注入标记用原语 `id`。

```json
{
  "schema_version": 2, "package": "<包>", "briefs": "reports/<slug>_briefs.json", "cpg": "cpg/<slug>/cpg.json",
  "include_dirs": ["build/layout"],
  "entries": [{
    "target": {"symbol": "hash", "asm_file": "<包>/x_arm64.s", "go_sig": "func hash(v uint32) uint32", "march": "armv8-a+crc+simd"},
    "sources": ["<function_id>"], "c_file": "build/csrc/<包>/x.c", "c_func": "x_impl",
    "regions": [{
      "id": "hash", "region": "slice-hash-table-index@b003/i3", "source": "primitive", "asset": "hash_ops.kp_hash4_crc32c",
      "bindings": {"v": "word", "mask": "mask"}, "evidence": ["b003/i3", "b003/i4"],
      "result": "bucket", "consumer": "history_index"
    }, {
      "region": "loop-b004", "source": "self-written", "evidence": ["b003/i3"],
      "reason": "<为何自写>", "reads": ["..."], "writes": ["..."], "checks": ["..."], "carried": ["BX", "SI"],
      "override": {"asset": "match_ops.kp_match_len_neon", "basis": "<不绑定该资产的依据>", "evidence": ["b035/i0"]}
    }]
  }]
}
```

| 字段 | 要求 |
| :--- | :--- |
| `entries[].strict_fp` | 动态舍入、异常状态或禁隐式融合时填 `true`。显式 FMA 须保留。变体持久化 `-ffp-model=strict -ffp-contract=off`，AST、生成和重建须一致 |
| `entries[].sources` | 认领的计算源 `function_id` 列表 |
| 顶层 `query_sources` | 只列待重验的[私有单特性查询](plan9-source-disposition.md)完整 `function_id`，不得重复或混入计算源 |
| `target.go_sig` | 须兼容各源签名。包装适配另写 `wrapper: {file, function}` |
| `target.asm_file` | 须在 `package` 本层 |
| `regions[].source` | `kernel`、`skeleton`、`primitive`、`project-reference`、`self-written` |
| `regions[].evidence` | 须在切片内且含站点锚点。多站点用 `site_id` 区分 |
| `result`、`consumer` | 绑定原语或骨架时必填，写明结果流向 |
| 自写区域 | 必填 `reason`、`reads`、`writes`、`checks`，有循环携带值须写 `carried` |
| `override` | 放弃适用资产须填资产、依据和指令 |

整核须 `full` 且独占入口，骨架须 `partial` 或 `full`。受管原语须命中本站点 `bindings`，可选原语须命中复算的 `advisory_sites`，放弃免填 `override`。每站最多绑定一个库区域，挂起或未列出站点禁绑。

`validate` 按当前资产从 CPG 重建依赖。漏宽读、旧绑定或图不符须重提并刷新摘要，不得删改消费者。

相邻双字加减须按[进借位传递](plan9-word-arithmetic.md)核对操作数和结果。

## 3. 校验与生成

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9_plan.py" validate --work-dir "$WORK_DIR" --plan build/csrc/<包>/plan.json
python3 -B "$S/plan9_plan.py" materialize --work-dir "$WORK_DIR" --plan build/csrc/<包>/plan.json \
  --project-root "$PROJECT_ROOT" --clang <clang 路径>
python3 -B "$S/c2plan9.py" --batch "$WORK_DIR/build/csrc/<包>/<包名>__<输出名>_batch.json" \
  --go "$PROJECT_GO" --build-record "$WORK_DIR/reports/plan9/<包>/<输出名>.build.json"
```

| 步骤 | 核对项 | 失败 |
| :--- | :--- | :--- |
| `validate` | 来源、签名、包、区域证据、资产、`-march`、站点、自写读写和检查 | 1 差异，2 读取失败 |
| `materialize` | AST 核对原语消费、骨架包含和调用。整核用库源 | 1 不写清单 |
| `--build-record` | 签名、变体、宏、包含目录、工具链、源与头文件及计划摘要 | 不写记录 |

`target` 汇总各入口 `march`、`opt_level`、`target_triple`，值不一写 `mixed`。`native` 指 Clang 默认目标。标签、声明路径据实填。`compiles` 含 `auto` 试编译。

写记录时，`--cflag` 和各级 `cflags` 中 `-march=`、`-O…`、`--target=` 或 `-target` 的末次直接赋值须与每次编译一致。`opt_level=Os` 可传 `-Os`，传 `-Ofast` 报错。`-mcpu` 等见 `compiles[].argv`，不展开响应文件。

## 4. 登记与归档

逐文件传 `--asm-file` 和 `--build-record`，同包共用 `--out` 回执 `$PKG_RECEIPT`。记录变化必须重验。

```bash
python3 -B "$S/state_manager.py" entry --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --pkg "<包>" --symbol <入口> --route c2plan9 --c2plan9-generated --operator-id "<候选或 none>" \
  --selected-isa "<tier>" --status done --asm-file "<包>/x_arm64.s" --abi0-verified --dual-tags-ok \
  --source-symbol <源符号> [--source-symbol <源符号> ...] --build-record "$WORK_DIR/reports/plan9/<包>/x.build.json" \
  --gate-receipt "$PKG_RECEIPT" --fix-note "<说明>"
```

- 计算交付、查询核实且覆盖全部源符号才标 `migrated`。重复登记合并来源，保留记录与计划摘要。
- 安全边界后缀不同（如 `safe` 与 `unsafe`）不得合并。
- 阶段 5 核对记录、汇编、计划摘要与 C 源。阶段 6 递归归档清单和依赖，核对完整性与摘要。
- 混合文件须单独核实登记 CPU 查询。未证明仅用于平台分派不得跳过。

正例。引用摘要指令，自写循环列出写入、携带值与检查。反例。只含头文件或丢弃结果却称复用、改 C 沿用旧记录、重复绑定。

见[算子工作流](plan9-operator-workflow.md)和[失败处理](plan9-failure-handling.md)。
