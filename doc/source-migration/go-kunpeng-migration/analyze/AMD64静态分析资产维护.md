---
status: current
covers:
  - assets/plan9-analysis/maintenance/gaps.json
  - scripts/plan9-analysis/plan9_asset_graph.py
verified: ef740ee4
---
# Go Plan 9 AMD64 静态分析资产维护

阶段 4 的路径相对 `migration/source-migration/go-kunpeng-migration/`。JSON 识别条件与 C 实现按标识和契约关联。改动前先看[缺口与分层验收](AMD64资产缺口与分层验收.md)。

## 从缺口定位维护位置

| 现象 | 先核对 | 维护位置 |
|---|---|---|
| 没有入口，或行号与文件不符 | 构建条件、头文件和模板位置 | `scripts/plan9-analysis/plan9-cfg/` 中的 Go 前端 |
| 指令形态不认识，或目的旧值丢失 | `semantics.jsonl` 中的角色、宽度、标志、地址 | `assets/plan9-analysis/architecture/` 和 `instructions/` |
| 操作正确，缺少局部行为 | 同一事件上的输入值、通道、写入和已知常量 | `behaviors/` 的 L2 规则 |
| 行为已识别，缺少跨块关联 | 合流与回边、支配关系、访存范围、预算 | `patterns/` 的 L3 规则 |
| 有事实但未关联算子或实现 | `matching/<tag>/` 下 `matches.json` 中站点、位宽、签名、活跃值和冲突 | `assets/plan9-arm64/operators/` 和 `atoms/primitives/` |

先区分直接缺口与 `depends-on-unknown-value`。后者要沿 `dataflow.jsonl` 找到最早的未建模定义。增加上层匹配条件不能修复不确定的底层读写。

## 先确认输入

`file` 决定构建归属，`source_file` 定位模板。带项目根核对汇编、头与 Go 文件集及摘要。工具链、标签或源码变化须重新提取。越界、循环或缺声明保留诊断。

内置 `textflag.h`、`funcdata.h` 和 `asm_amd64.h`。缺 `go_asm.h` 时默认推导本包的常量、大小与偏移。显式 `--layout-dir` 可核对跨包直接字段偏移。部分槽位不能证明帧或指针跟踪完整。

## 按层扩展

1. L1 复用 `forms` 中的角色和操作数形态，用 `families` 关联操作、位宽、隐式读写和标志。`lane_attributes` 放固定属性。`vector_layouts` 和 `vector_forms` 约束动态布局、位宽和编码。通道布局计算、条件写和数据流由引擎执行。未登记的缺口原因一律按结构未知处理，寄存器改写范围与访存范围视为未知；只有公式缺口（`unmodelled-instruction-formula`，在 `gaps.json` 归入 L1/G6/P1）、传播缺口和排序缺口不扩大读写范围。
2. L2 提取稳定的计算。比如 `word-rotate-right` 与 `word-rotate-right-separate` 共用输出类型，分别从 `old` 和 `src2` 取输入。两者对标志位的影响仍以 L1 为准。
3. L3 连接已证事实，参考[关系规范](AMD64语义关系与资产.md)。例如先以 `memory_relation` 和 `memory_stable` 确定同址读后写，再用 `uniform_source` 要求各分支产生的索引均有一致掩码。中间可能存在别名写时仅保留独立访存。
4. L4 算子声明 `requires_operations` 与 `requires_patterns`。直接消费模式时两处写同一输出类型。原语声明 `analysis_binding`，列出输入、结果和站点约束。已有实现不满足位宽或副作用时保留候选。

同一循环体内的前后关系用 `precedes(...,iteration)`。跨相邻轮次须用 `carried` 并核实值流。CF 和 OF 各自连接。局部进位链无法单独证明迭代次数、最终进位、写回范围和返回值。

字符串传送使用 `repeat` 声明前缀、计数、方向及操作数。只有同一基本块内相邻的合法组合才可配对。不得按元素宽度推断整个访问区间。计数为零时不访问，方向未证实时只保留计数传送行为。

涉及 `CALL`、隐式寄存器和栈槽的规则，先核对[调用与访问边界](AMD64调用与访问边界.md)。调用资产只描述架构约束，不能定义任意函数或执行待测项目。

移位、异常和点积绑定见[指令副作用与点积](AMD64指令副作用与点积.md)。多结果原语、双进位链和整函数遍历证明见[宽乘法与归约判定](AMD64宽乘法与归约判定.md)。

原语若只返回一个结果，其他中间值被切片外或下一轮读取时必须保留计算。内存源参数须在 `input_load_bits` 声明允许的宽度，并按 `required_loads` 在原位置保留读取。未声明、宽度不符或缺少位置证据均不得替换。

由区域间接引用模式时，所有数值参数须通过 `site_parameters` 关联同一站点的 `requires` 字段，例如乘数和移位量。值参数必须能在 `binding_facts.inputs` 或已验证的加载中找到。旧摘要缺少这些证据时重新分析。

仅当已有字段或关系无法表达通用语义，才扩展引擎。先给出应命中和应拒绝的最小样本，明确输入类型、缺值行为、索引方向和工作量。禁止把算法名、项目标识、任意表达式及自定义遍历放进引擎的匹配分支。

已有双架构实现时，按[成对样本](AMD64与ARM64成对样本.md)核对构建条件、访存与数值边界。

## 复测和维护顺序

在仓库根运行[测试文档](AMD64静态分析工具测试.md)的脚本校验、外置回归和固定语料测试。先从开发集选直接缺口，冻结候选后再看验证集的整体变化。不得从验证集具体失败样本提炼规则。

```bash
T=migration/source-migration-test/go-kunpeng-migration-selftest
python3 -B "$T/analysis_asset_report.py" --run-dir "$RUN_DIR"
```

`RUN_DIR` 指向一次固定语料运行的 `run-*` 目录。该命令只读，向标准输出写 JSON，要求保留 `projects.csv`、`scores.json` 和整个 `analysis/`。入口、来源或计数不一致时停止汇总。

- `all_projects` 包含重复副本。`seconds` 是各项目时长之和，并行耗时看 `summary.json` 的 `wall_seconds`。`--jobs` 默认 1，每个项目独立输出，按输入顺序汇总。
- `representatives` 只计固定代表。`L1_gaps` 分直接与传播缺口。L2、L3 按规则统计实例和涉及函数。L4 区分绑定与待核。重叠事实不可直接累加为覆盖量。
- 保留上次代表来源。若新解析出排序更早的副本，见 `origin_selection.overrides`。对比看 `comparison.paired_before` 和 `paired_after`，单列新增和缺失样本。
- 先检查项目异常、代表丢失、可达范围变化和预算耗尽。然后查看新增绑定的输入输出、待核原因和剩余计算。命中率和未记录缺口的比例均不能作为迁移正确率。
