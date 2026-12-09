# ARM64 Plan 9 三库资产结构与维护规范

`$SKILL_DIR/assets/plan9-arm64/` 采用原子库、算子库、优化库三层结构，由 `scripts/asset_registry.py` 统一加载与校验。

## 1. 三库目录与用途

| 库层级 | 目录 / 文件 | 内容与数量 | 适用时机 |
| :--- | :--- | :--- | :--- |
| 原子库 `atoms` | `atoms/isa-mapping.csv` | 396 条 amd64 → ARM64 Plan 9 指令映射 | 运行 `scripts/isa_lookup.py <OP>` 按需查询 |
| 原子库 `atoms` | `atoms/primitives/` | 9 组 freestanding C99/ACLE 原语头 + `.json` 清单 | `c2plan9.py` 自动 `-I` 挂载，供内核/骨架 `#include` |
| 原子库 `atoms` | `atoms/abi-patterns/` | 6 套 `structure-*` ABI0 模板 + `flush-icache/` | 编写 `<= 45` 行短叶或缓存同步例程时参照 |
| 算子库 `operators` | `operators/<id>.json` | 92 份独立 JSON（56 `kernel` + 17 `skeleton` + 19 `backlog`） | `brief.py` 与 `asset_registry.py match` 自动匹配 |
| 优化库 `optimizations` | `optimizations/kernels/` | 56 套零宿主独立 C 内核（含标量/NEON/SVE/hw 档位） | `fast_path=true` 命中时直接送 `c2plan9.py` |
| 优化库 `optimizations` | `optimizations/skeletons/` | 17 套带参数骨架（`skeleton.h` + `meta.json`） | `matched_skeletons` 命中复杂状态机时复用 |
| 优化库 `optimizations` | `optimizations/playbooks/` | 9 篇领域调优手册与 `index.json` 规则 | 需要复杂算法重构思路时选读对应 1 篇 |
| 优化待办台账 | `optimizations/BACKLOG.md` | 四分桶缺口记录与待回填算子清单 | 沉淀新算子或补齐历史缺失实现时认领 |
| 通用测试模板 | `tests/` | `cases.json` 与保护页/差分/微基准模板 | `go_verify_gate.py render-*` 生成测试时读取 |

## 2. 资产工具入口与扩展规范

- 校验三库完整性（schema、文件名与 `id` 一致性、`uses_atoms` 引用、无具体开源仓名）：
  ```bash
  python3 -B "$SKILL_DIR/scripts/asset_registry.py" validate --strict
  python3 -B "$SKILL_DIR/scripts/asset_registry.py" catalog --json
  ```
  上表的数量以 `catalog --json` 的输出为准，资产增删后先跑 `catalog` 再改文档。
- 后续扩展或独立沉淀 Skill 产出新资产时，只需按 `schema_version: 1` 直接落盘 `operators/<id>.json`、可选 `optimizations/kernels/<id>/` 或 `atoms/primitives/` 并通过 `validate --strict`，无需改动任何 Python 路由代码。
- 严禁在 `operators/`、`optimizations/` 或 `atoms/` 中硬编码具体开源项目名或未通过 `go_layout_probe.py` 核实的私有结构体偏移。
