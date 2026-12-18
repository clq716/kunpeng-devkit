# 实现计划、受控生成与生成记录

见 [算子工作流](plan9-operator-workflow.md)。

## 1. 文件

相对 `$WORK_DIR`。模型只写计划和 C 源。

| 数据 | 位置 | 写入方 |
| :--- | :--- | :--- |
| 函数摘要 | `reports/<slug>_briefs.json`、`.md` | `plan9-cfg/brief.py` |
| 实现计划 | `build/csrc/<包>/plan.json` | 模型写，`plan9_plan.py validate` 校验 |
| 批次清单 | `build/csrc/<包>/<包名>__<输出名>_batch.json`、`materialize.json` | `plan9_plan.py materialize` |
| 生成记录 | `reports/plan9/<包>/<输出名>.build.json` | `c2plan9.py --build-record` |
| 入口映射 | `reports/migration_state.json` 的 `required_targets[].symbol_map` | `state_manager.py entry --source-symbol` |
| 归档 | `reports/csrc/`、`reports/csrc_manifest.json` | `migration_workspace.py patch` |

## 2. plan.json

每个 C 函数生成一个入口，可认领多个源函数。原语 `id` 对应 `/* @kp-call hash */`。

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
| `sources` | 摘要的 `function_id` 列表 |
| `target.go_sig` | 须兼容各源签名。包装适配另写 `wrapper: {file, function}` |
| `target.asm_file` | 直接位于 `package` 目录下 |
| `regions[].source` | `kernel`、`skeleton`、`primitive`、`project-reference`、`self-written` |
| `regions[].evidence` | 证据须在切片内并含站点锚点。多站点用 `site_id` 区分 |
| `result`、`consumer` | 绑定原语或骨架时必填，写明结果流向 |
| 自写区域 | 必填 `reason`、`reads`、`writes`、`checks`，有循环携带值须写 `carried` |
| `override` | 放弃适用区域和 ISA 的资产须填资产、依据和指令 |

整核须 `full` 且独占入口，骨架须 `partial` 或 `full`。受管原语须命中本站点 `bindings`，可选原语须命中复算的 `advisory_sites`，放弃时免写 `override`。挂起或未列出站点不得绑定，每站点最多绑定一个库区域。

`validate` 按当前资产从 CPG 重建依赖。摘要遗漏宽读、保留旧绑定或与图不符时重新提取并生成摘要，不得删改消费者。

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
| `validate` | 源函数认领、签名、包路径、区域证据、资产适用性、`-march`、原语站点、自写区域读写与检查 | 1 列出差异，2 无法读取计划 |
| `materialize` | Clang AST 确认原语结果被消费、骨架被包含和调用。整核用库内 C 源 | 1 不写清单 |
| `--build-record` | 入口签名与变体、宏、包含目录、工具链、源与头文件摘要、计划摘要 | 不写记录 |

各模式的 `target` 汇总 `entries` 已选的 `march`、`opt_level`、`target_triple`，值不一写 `mixed`。`native` 指 Clang 默认目标。标签和声明路径取实际值。`compiles` 含 `auto` 试编译。

写记录时，`--cflag` 和各级 `cflags` 中 `-march=`、`-O…`、`--target=` 或 `-target` 的末次直接赋值须与每次编译一致。`opt_level=Os` 可传 `-Os`，传 `-Ofast` 报错。`-mcpu` 等见 `compiles[].argv`，不展开响应文件。

## 4. 登记与归档

按算子工作流第 3 节逐文件传 `--asm-file` 和 `--build-record`，同包共用 `--out` 回执 `$PKG_RECEIPT`。记录变化必须重验。

```bash
python3 -B "$S/state_manager.py" entry --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --pkg "<包>" --symbol <入口> --route c2plan9 --c2plan9-generated --operator-id "<候选或 none>" \
  --selected-isa "<tier>" --status done --asm-file "<包>/x_arm64.s" --abi0-verified --dual-tags-ok \
  --source-symbol <源符号> [--source-symbol <源符号> ...] --build-record "$WORK_DIR/reports/plan9/<包>/x.build.json" \
  --gate-receipt "$PKG_RECEIPT" --fix-note "<说明>"
```

- 源符号均有 `done` 入口才标文件 `migrated`。重复登记合并来源，保留记录与计划摘要。
- 安全边界后缀不同（如 `safe` 与 `unsafe`）不得合并。
- 阶段 5 核对记录、汇编、计划摘要与 C 源的一致性。
- 阶段 6 递归归档清单和依赖到 `reports/csrc/`，核对完整性与摘要。
- 与计算同文件的 CPU 查询须按[查询函数登记条件](plan9-source-disposition.md)单独核实登记。未证明仅用于平台分派不得跳过。

- 正例（Good）区域引用摘要指令，自写循环列明写入点、携带值与独立检查。
- 反例（Bad）只含头文件或丢弃结果却声称复用、改 C 沿用旧记录、重复绑定同一站点。

见[失败处理](plan9-failure-handling.md)。
