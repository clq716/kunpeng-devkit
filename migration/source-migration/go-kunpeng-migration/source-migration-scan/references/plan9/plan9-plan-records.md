# 实现计划、受控生成与生成记录

当入口不能由内核整核替换、多个源符号要归并成一个 ARM64 入口，或需要写 `plan.json`、读生成记录、按源符号登记时读取。摘要读法与编译命令见 [plan9-operator-workflow.md](plan9-operator-workflow.md)。

## 1. 数据落点

路径相对 `$WORK_DIR`。模型只写计划与 C 源，清单、生成记录与登记状态都由脚本计算。

| 数据 | 位置 | 写入方 |
| :--- | :--- | :--- |
| 函数摘要 | `reports/<slug>_briefs.json`、`.md` | `plan9-cfg/brief.py` |
| 实现计划 | `build/csrc/<包>/plan.json` | 模型提出，`plan9_plan.py validate` 校验 |
| 批次清单 | `build/csrc/<包>/<包名>__<输出名>_batch.json`、`materialize.json` | `plan9_plan.py materialize` |
| 生成记录 | `reports/plan9/<包>/<输出名>.build.json` | `c2plan9.py --build-record` |
| 入口映射 | `reports/migration_state.json` 的 `required_targets[].symbol_map` | `state_manager.py entry --source-symbol` |
| 归档 | `reports/csrc/`、`reports/csrc_manifest.json` | `migration_workspace.py patch` |

## 2. plan.json

一个入口由一个 C 函数生成，可以认领多个源函数；一个输出文件可以容纳多个入口。区域是源函数里的一段循环或一个操作切片。

```json
{
  "schema_version": 1, "package": "<包>", "briefs": "reports/<slug>_briefs.json", "cpg": "cpg/<slug>/cpg.json",
  "include_dirs": ["build/layout"],
  "entries": [{
    "target": {"symbol": "<入口>", "asm_file": "<包>/x_arm64.s", "go_sig": "func(...)", "march": "armv8-a+crc+simd"},
    "sources": ["<function_id>"], "c_file": "build/csrc/<包>/x.c", "c_func": "x_impl", "defines": {"KP_HASH_BITS": 12},
    "regions": [{
      "region": "slice-hash-table-index", "source": "primitive", "asset": "hash_ops.kp_hash4_crc32c",
      "operation": "hash-table-index", "evidence": ["b003/i2", "b003/i3", "b003/i4", "b005/i2"],
      "result": "bucket", "consumer": "history_index"
    }, {
      "region": "loop-b004", "source": "self-written", "evidence": ["b003/i3"],
      "reason": "<为何自写>", "reads": ["..."], "writes": ["..."], "checks": ["..."], "carried": ["BX", "SI"],
      "override": {"asset": "match_ops.kp_match_len_neon", "basis": "<不绑定该资产的依据>", "evidence": ["b035/i0"]}
    }]
  }]
}
```

| 字段 | 取值与要求 |
| :--- | :--- |
| `sources` | 摘要里的 `function_id`，多个源函数可共用一个入口 |
| `target.go_sig` | 与每个源函数的 Go 签名兼容；经 Go 包装层适配时另写 `wrapper: {file, function}` |
| `target.asm_file` | 直接位于 `package` 目录下 |
| `regions[].source` | `kernel`、`skeleton`、`primitive`、`project-reference`、`self-written` |
| `regions[].evidence` | 摘要或 `brief.py --function --region` 列出的指令 ID，如 `b003/i3`；库实现的证据必须落在该操作的数据流切片内 |
| `result`、`consumer` | 绑定原语或骨架时必填，写明结果流向 |
| 自写区域 | 必填 `reason`、`reads`、`writes`、`checks`；循环区域有循环携带值时还要写 `carried` |
| `override` | 摘要里已有 `partial` 或 `full` 的资产却不绑定时必填：资产、依据与证据指令 |

一个入口的区域要么全部绑定同一个内核，要么都不绑定内核。`kernel` 要求该内核在摘要里的适用性为 `full`，`skeleton` 要求为 `partial` 或 `full`。

## 3. 校验与生成

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9_plan.py" validate --work-dir "$WORK_DIR" --plan build/csrc/<包>/plan.json
python3 -B "$S/plan9_plan.py" materialize --work-dir "$WORK_DIR" --plan build/csrc/<包>/plan.json \
  --project-root "$PROJECT_ROOT" --clang <clang 路径>
python3 -B "$S/c2plan9.py" --batch "$WORK_DIR/build/csrc/<包>/<包名>__<输出名>_batch.json" \
  --go "$PROJECT_GO" --build-record "$WORK_DIR/reports/plan9/<包>/<输出名>.build.json"
```

| 步骤 | 核对内容 | 不通过时 |
| :--- | :--- | :--- |
| `validate` | 每个待迁移源函数都有入口认领；签名、包路径、区域与证据指令存在；资产适用性与 `-march` 特性；自写区域的读写、检查与绕过依据 | 退出码 1 并按入口与区域列出预期与实测；退出码 2 表示计划读不出来 |
| `materialize` | 用 Clang AST 核对绑定的原语结果是否被消费、骨架是否被包含并调用；内核区域改用库里的 C 源 | 退出码 1，不写出清单 |
| `--build-record` | 记录入口的 Go 签名与变体、宏、包含目录、工具链版本、实际读取的源与头文件及其摘要、计划摘要 | 编译失败时不落盘 |

## 4. 登记与归档

```bash
python3 -B "$S/state_manager.py" entry --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --pkg "<包>" --symbol <入口> --route c2plan9 --c2plan9-generated --operator-id "<候选或 none>" \
  --selected-isa "<tier>" --status done --asm-file "<包>/x_arm64.s" --abi0-verified --dual-tags-ok \
  --source-symbol <源符号> [--source-symbol <源符号> ...] --build-record "$WORK_DIR/reports/plan9/<包>/x.build.json" \
  --fix-note "<说明>"
```

- 源文件列出的每个符号都有 `done` 入口后，该文件才变为 `migrated`。重复登记同一入口会合并来源并保留已有的生成记录与计划摘要。
- 安全边界后缀（如 `safe` 与 `unsafe`）不同的源符号不得登记到同一入口。
- 阶段 5 的 `gate` 核对生成记录：存在、输出与当前 `*_arm64.s` 一致、计划摘要齐全、C 源在生成后未改动。
- 阶段 6 导出时递归登记批次清单，把布局头等依赖归档到 `reports/csrc/_deps/`；闭合前核对这些输入与依赖都在归档里且摘要一致。

- 正例（Good）：入口签名与三个源函数一致；区域引用摘要里存在的指令；自写循环列出写入点、循环携带值与独立检查。
- 反例（Bad）：只 `#include "hash_ops.h"` 或调用后丢弃结果就声称复用了原语；生成后又改了 C 源却沿用旧的 `.build.json` 登记。

失败处理见 [plan9-failure-handling.md](plan9-failure-handling.md)。
