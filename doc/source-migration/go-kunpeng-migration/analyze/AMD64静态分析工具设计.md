# Go Plan 9 amd64 静态分析工具设计

## 入口

阶段 4 由工具解析生效的 amd64 汇编，输出计算语义、算子候选、参数绑定、剩余计算和缺口。无需模型读汇编，不运行项目或生成 ARM64 代码。用法见[测试文档](AMD64静态分析工具测试.md)。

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
3. `static_ir.py` 从 CPG 提取逐条语义。操作 ID 如 `b003/i2`，定义值如 `b003/i2:AX`。合流保留所有到达定义，区分目标旧值、读入值与地址。
4. `plan9_patterns.py` 按依赖顺序编译模式，按块、值和访问顺序匹配。`brief.py` 将模式与区域事实交给三库。索引和候选仅在当前分析中使用。
5. `analysis_report.py` 关联参数和证据，保留冲突及未绑定计算。文件先暂存，索引最后发布。重跑以最新索引为准。

例如指针加上内存中的偏移时，目标旧值仍是指针来源。经结构体字段取指针后写入则标记 `origin.indirect`。裸 SP 只有在可追到入口且访问完全落在已知局部帧内时才计入栈内读写。

## 扩展行为和算子

以下 L2 示例取自 `behaviors/immediate-add.json`。

```json
{
  "schema_version": 1,
  "kind": "immediate-add",
  "components": [{"as": "add", "kind": "add"}],
  "outputs": {"v": "add.old", "amount": "add.constant", "width": "add.width", "result": "add.result"}
}
```

- `components` 按程序顺序声明，别名唯一。L2 引用 L1 操作，L3 至少引用一个行为或模式。`attributes` 比较访存类型、整数或 `{"min":1,"max":31}` 闭区间。
- `relations` 用 `same_value` 连接同一值，`same_number` 比较数值，`no_write_between` 排除中间写内存或未知副作用。每个后续组件必须与前面的组件有值连接。
- `outputs` 通过 `别名.字段` 导出绑定。未知字段、重复键和依赖环会报错。缺少必要值时不命中。寄存器被重新赋值后不能按同名认定等值。
- 算子用 `applicability.requires_patterns` 引用模式。有站点约束时证据须关联至同一站点。原语用 `analysis_binding` 声明模式、参数和结果，仍需满足 `requires`。示例见 `hash_ops.json`。

## 交付文件

`index.json` 记录构建条件、源码和资产摘要、诊断、未生效函数和 `functions[]`。按每项的 `directory` 定位明细。独立命令还写出 `briefs.json` 和 `briefs.md`。

| 函数文件 | 内容 |
|---|---|
| `summary.json` | 函数 ID、状态、事实数量、已绑定资产、覆盖与缺口 |
| `function.json` | 签名、帧、控制流、读写来源、出口与整体契约 |
| `regions.json` | 函数体、循环、基本块、出入口、活跃值和操作集合 |
| `semantics.jsonl` | 每条可达操作的位置、操作数、输入输出和副作用 |
| `dataflow.jsonl` | 定义使用、控制依赖、循环携带和可能别名边 |
| `facts.jsonl` | 行为或区域事实、值绑定、站点和操作证据 |
| `matches.json` | 候选、适用性、实现引用、绑定、冲突及待核条件 |
| `residuals.json` | 块内未绑定区间、操作 ID、跨界值和访存 |
| `coverage.json`、`gaps.json` | 按最高层级去重的覆盖、重叠和未确定项 |

## 判断边界

`complete` 表示没有记录到分析缺口。只有选中的 `full` 内核才覆盖整函数。局部绑定仍须检查边界、别名和副作用，计划校验与差分要求不变。

16 位表与要求至少 32 位表项的骨架不兼容。可单独绑定已证明的哈希计算，保留表读写。若中间值或标志位另有用途，记录 `pending_bindings` 并保留原计算。

JSON 组合模式限同一基本块。跨块依靠区域分析和有限追踪。未知指令、调用效果不明或匹配预算耗尽均报告缺口。新增基础关系可能需要扩展引擎。
