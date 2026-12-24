# ARM64 Plan 9 三库资产结构与维护规范

`$SKILL_DIR/assets/plan9-arm64/` 采用原子库、算子库、优化库三层结构，由 `$SKILL_DIR/scripts/asset_registry.py` 统一加载、校验与匹配，调用时显式传 `--assets-dir` 指向它。

## 1. 三库目录与用途

| 库层级 | 目录 / 文件 | 内容与数量 | 适用时机 |
| :--- | :--- | :--- | :--- |
| 原子库 `atoms` | `atoms/isa-mapping.csv` | 527 条 amd64 → ARM64 Plan 9 指令映射 | 运行 `scripts/isa_lookup.py <OP>` 按需查询 |
| 原子库 `atoms` | `atoms/primitives/` | 9 组 freestanding C99/ACLE 原语头 + `.json` 清单 | `c2plan9.py` 自动 `-I` 挂载，供内核/骨架 `#include` |
| 原子库 `atoms` | `atoms/abi-patterns/` | 7 套 `structure-*` ABI0 模板与 `flush-icache/` | 核对转发、短叶及缓存同步 |
| 算子库 `operators` | `operators/<id>.json` | 整核、参数化骨架和待实现契约 | `plan9_match.py` 与 `asset_registry.py match` 召回并判断适用性 |
| 优化库 `optimizations` | `optimizations/kernels/` | 独立 C 内核（含标量/NEON/SVE/hw 档位） | 候选适用性为 `full` 时直接送 `c2plan9.py` |
| 优化库 `optimizations` | `optimizations/skeletons/` | `meta.json` 的 `header` 指向实际头文件 | 在计划中核对站点与参数后局部复用 |
| 优化库 `optimizations` | `optimizations/playbooks/` | 领域调优手册与 `index.json` 规则 | 需要复杂算法重构思路时选读对应 1 篇 |
| 优化待办台账 | `optimizations/BACKLOG.md` | 缺口记录与待回填算子清单 | 沉淀新算子或补齐历史缺失实现时认领 |
| 通用测试模板 | `tests/` | `cases.json` 与保护页/差分/微基准模板 | `go_verify_gate.py render-*` 生成测试时读取 |

## 2. 召回与适用性

名称、ISA、指令与 SIMD 信号只用于召回。规则词完整匹配驼峰和字母数字段，`ans` 不命中 `Huffmans`。别名与操作事实可补充召回。

| 适用性 | 含义 | 后续动作 |
| :--- | :--- | :--- |
| `full` | 签名兼容，内存效果与依赖相符，语义证据充分 | 内核可直接编译，仍须通过差分 |
| `partial` | 局部条件相符，仍可能缺参数或有共享输出 | 查同站点的 `bindings` 或 `advisory_sites`，保留剩余逻辑 |
| `insufficient` | 缺签名、适用条件声明或数据流证据 | 核对 `facts.jsonl` 和 `gaps.json`，在计划里补证 |
| `incompatible` | 签名、效果、表宽、扫描方向等存在冲突 | 不得使用 |

`full` 需要签名、操作事实、出口和副作用证据。名称和魔数不能单独放行，分析缺口阻止整核替换。

`bindable` 只列有实际绑定的原语，每项 `bindings` 给出站点、参数、结果与覆盖指令。`required_loads` 要求在原位置按原位宽保留加载，未声明 `input_load_bits` 的参数不得依赖被覆盖的加载。绑定、挂起与可选站点的分工、实施路线、参考来源和默认列表的读法见 [plan9-brief-routes.md](plan9-brief-routes.md)。

## 3. 适用性声明

骨架有 `entry_contracts` 时，按[单站点直调](plan9-direct-entry.md)核对完整证据、签名和调用条件。

资产用可选字段写明适用条件，脚本逐项核对；没有可核对条件的骨架按 `insufficient` 处理，不默认兼容。

- 分析库的局部关系由 `requires_patterns` 引用，仍需核对读写范围和别名。要证明无额外路径或副作用，按[完整函数形态](whole-kernel-shapes.md)核对。
- 算子的 `applicability`：`requires_isa`（源函数必须出现的 ISA 标签）、`requires_operations`（必须具备的操作事实）、`conflict_operations`（出现即冲突）、`operations`（只用于召回）、`table_elem_bits`（哈希索引的表项位宽，如 `{"min": 32}`）、`requires_facts`（事实属性必须取某值，如 `{"scan": "forward"}`）、`coverage`（`full` 或 `partial`）、`forbids`（`gc-pointer-writes`、`calls`、`indirect-jump`）。
- 算子的 `input_focus`：只处理整块数据的算子（校验、编解码、压缩）填 `long`，短输入的性能只披露。哈希、比较、查找一类短输入也常用的算子不写这个字段。
- 原语函数的 `operations` 列出操作事实，`requires` 约束属性，`analysis_binding` 指定模式及其输入输出，其 `site_parameters` 把参数与同一站点的属性对应，如 `{"mask":"masks"}`。ARM64 的 `kp_hash4_crc32c` 需要 `crc`，`kp_crc32c_3way_hw` 同时需要 `crc` 和 `crypto`。
- `binding_role` 与 `analysis_binding` 同级，缺省 `managed-region`；无契约的是普通积木，角色用法见[分层与治理](plan9-asset-tiers.md)。`advisory-inline` 只提示已核对的站点：证据在同候选的 `advisory_sites`，不进 `bindable`、`manual_candidates` 和 `primitive:` 路线，不占用操作。多个提示共享操作时按候选和站点顺序保留不重叠的完整窗口，其余列入 `pending_bindings`（`overlap`），不影响受管绑定。

- 正例（Good）：LZ 骨架声明 `"table_elem_bits": {"min": 32}`，源函数的哈希表是 16 位时判为 `incompatible`，摘要给出表宽冲突。
- 反例（Bad）：只凭函数名里有 `lz77` 就把骨架当作可以整体实例化；在 `applicability` 里使用上面没有列出的键；按助记符或指令条数推断角色。

## 4. 资产工具入口与扩展规范

- 校验三库完整性（schema、文件名与 `id`、`uses_atoms` 引用、`applicability` 键名、`binding_role`、分层角色、无具体开源仓名）：
  ```bash
  python3 -B "$SKILL_DIR/scripts/asset_registry.py" --assets-dir "$SKILL_DIR/assets/plan9-arm64" validate --strict
  python3 -B "$SKILL_DIR/scripts/asset_registry.py" --assets-dir "$SKILL_DIR/assets/plan9-arm64" catalog --json
  ```
  数量以 `catalog --json` 为准，增删后同步文档。
- 扩展或独立沉淀 Skill 产出新资产时，按 `schema_version: 1` 直接落盘 `operators/<id>.json`、可选 `optimizations/kernels/<id>/` 或 `atoms/primitives/` 并通过 `validate --strict`，无需改动路由代码。新资产写明适用条件，否则匹配器只能召回、不能判定可用。
- 严禁在 `operators/`、`optimizations/` 或 `atoms/` 中硬编码具体开源项目名或未通过 `go_layout_probe.py` 核实的私有结构体偏移。
