# Go Plan 9 amd64 静态分析工具设计

## 入口

阶段 4 由工具解析生效的 amd64 汇编，输出计算语义、算子候选、参数绑定、剩余计算和缺口。无需模型读汇编，不运行项目或生成 ARM64 代码。参见[优化方案](AMD64静态分析优化方案.md)和[测试文档](AMD64静态分析工具测试.md)。

路径相对 `migration/source-migration/go-kunpeng-migration/`。两个入口共用分析引擎。

| 入口 | 输入与输出 |
|---|---|
| `scripts/plan9-cfg/analyze.py` | 项目、文件或旧 CPG，可指定函数。写入工作目录的 `analysis/[tag]/` |
| `scripts/plan9-cfg/brief.py --analysis-dir` | 阶段 4 的当前 CPG。保留摘要和计划接口，额外导出函数明细 |

## 资产分级

| 层级 | 资产路径，相对 `assets/` | 引擎职责 |
|---|---|---|
| L0 | `plan9-analysis/architecture/amd64.json` | `plan9_isa.py` 展开寄存器别名、位宽和条件码 |
| L1 | `plan9-analysis/instructions/amd64.json` | `effects.py` 核对操作数形态，计算读写、扩展和标志。复杂向量复用 `avx_effects.py` |
| L2 | `plan9-analysis/behaviors/*.json` | 识别清零、索引读、掩码哈希等局部行为 |
| L3 | `plan9-analysis/patterns/*.json` | 组合行为，如同址先读后写、按查表结果再次索引 |
| 区域与召回 | `plan9-analysis/recognition/*.json` | `plan9_regions.py` 分析跨块站点、访存来源、循环和出口。指令族信号只辅助召回 |
| L4 | `plan9-arm64/operators/`、`plan9-arm64/atoms/primitives/` | `asset_registry.py` 核对签名、效果、站点和适用性。通过 `optimization_ref` 或原语清单定位实现 |

分析资产只使用 JSON，禁止脚本、表达式求值、任意函数调用、自定义循环、递归规则和任意图遍历。

## 数据流

1. `prepare.py` 用随附 vendor 离线构建 Go 前端。`run.py` 校验选中文件和构建条件。前端提取操作数、基本块、Go 声明和 ABI0 槽位。
2. `cpg.py` 计算可达性、活跃集、到达定义、控制依赖和自然循环。`plan9_flow.py` 索引图边。`may_alias` 不能证明同址。
3. `static_ir.py` 从 CPG 提取逐条语义。操作 ID 如 `b003/i2`，定义值如 `b003/i2:AX`。合流保留全部到达定义。读改写拆成同源事件，加载的值与运算结果分开。
4. `plan9_query.py` 编译带类型的查询。`plan9_patterns.py` 按索引连接。`plan9_provenance.py` 验证值流与合流来源。`plan9_relations.py` 检查控制路径和访存范围。各函数独立计费和缓存。
5. 普通摘要和明细共用 `analysis_report.py`。重放 CPG 时从 AST 重建依赖。`asset_registry.py` 用站点和 `binding_facts` 复算绑定。明细先暂存，最后发布索引。

例如指针加上内存中的偏移时，目标旧值仍是指针来源。经结构体字段取指针后写入则标记 `origin.indirect`。裸 SP 只有在可追到入口且访问完全落在已知局部帧内时才计入栈内读写。

## 扩展行为和算子

扩展规则见 [v2 查询格式](AMD64语义关系与资产.md)和[资产维护](AMD64静态分析资产维护.md)。

- 在 L2 提取操作及访存事件的角色，在 L3 声明值依赖、控制条件、合流约束和输出。位宽或寄存器变体可共享同一个输出类型。
- 已有区域站点由 `applicability.requires_patterns` 限定模式。多条必要模式须在同一站点命中。对新行为，在 `requires_operations` 和 `requires_patterns` 同时声明输出类型，即可从 `pattern_sites` 直接核对绑定字段。示例见 `hash-index-update.json`。
- 原语用 `analysis_binding` 声明模式、参数和结果，须满足 `requires`。可用 `site_parameters` 核对参数与站点属性。`operations` 含同名模式时可直接使用其站点。

## 交付文件

`index.json` 记录构建条件、源码和资产摘要、诊断、未生效函数和 `functions[]`。按每项的 `directory` 定位明细。独立命令还写出 `briefs.json` 和 `briefs.md`。

| 函数文件 | 内容 |
|---|---|
| `summary.json` | 函数 ID、状态、事实数量、已绑定资产、覆盖与缺口 |
| `function.json` | 签名、帧、控制流、读写来源、出口与整体契约 |
| `regions.json` | 函数体、循环、基本块、出入口、活跃值和操作集合 |
| `semantics.jsonl` | 可达操作、输入输出、访存事件及副作用 |
| `dataflow.jsonl` | 定义使用、控制依赖、循环携带和可能别名边 |
| `facts.jsonl` | 行为、区域事实、值绑定、操作 ID 和来源事实 ID |
| `relations.json` | 预算、已消耗工作量、关系求证计数和最多 32 条未决样例 |
| `matches.json` | 识别结果、实现适用性、引用、绑定、冲突及待核条件 |
| `residuals.json` | 块内未绑定区间、操作 ID、跨界值和访存 |
| `coverage.json`、`gaps.json` | 按最高层级去重的覆盖、重叠和未确定项 |

## 判断边界

`complete` 表示没有记录到分析缺口。只有选中的 `full` 内核才覆盖整函数。局部绑定仍须检查边界、别名和副作用，计划校验与差分要求不变。

`partial` 只表示局部兼容。仅有实际 `bindings` 的原语进入 `bindable`。无绑定的局部候选列入 `manual_candidates`。中间值或标志位另有用途、多个替换争用同一指令时，记录 `pending_bindings`，保留整组计算。

16 位表与要求至少 32 位表项的骨架不兼容。可单独绑定已证明的哈希计算，保留表读写。

首差和汉明距离仍缺完整的边界与返回语义证明，当前只报告线索或局部行为。64 位乘移也不能直接绑定 32 位乘法原语，`kp_hash6_mul` 还要求乘法前左移 16 位。

`recognition` 区分线索 `hint` 和行为命中 `matched`。即使行为已确认，签名、访问范围或最终结果没有证据时，实现仍可能为 `insufficient`。未知指令、调用效果不明和预算耗尽会进入缺口。某条可选查询无法求证只记入关系诊断。
