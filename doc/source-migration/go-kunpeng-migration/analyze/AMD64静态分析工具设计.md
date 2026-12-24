---
status: current
covers:
  - scripts/plan9-analysis/plan9_analyzer.py
  - scripts/plan9-analysis/plan9-cfg/analyze.py
  - scripts/plan9-analysis/plan9-cfg/brief.py
  - scripts/plan9-analysis/plan9-cfg/cpg.py
verified: ef740ee4
---
# Go Plan 9 amd64 静态分析工具设计

## 入口

阶段 4 由工具解析生效且符合准入边界的 amd64 汇编，输出计算语义、算子候选、参数绑定、优化结构证据、剩余计算和缺口。无需模型读汇编，不运行项目或生成 ARM64 代码。验收口径见[测试文档](AMD64静态分析工具测试.md)。

静态分析引擎与规则资产均内置于迁移 Skill `migration/source-migration/go-kunpeng-migration/`：脚本位于 `scripts/plan9-analysis/`，规则资产位于 `assets/plan9-analysis/`。三个入口按顺序使用。`plan9_analyzer.py analyze` 的 `--scope` 默认为 `repo-callstack`，`brief.py` 直接运行时默认为 `all`。

| 入口 | 输入与输出 |
|---|---|
| `scripts/plan9-analysis/plan9_analyzer.py analyze` / `scripts/plan9-analysis/plan9-cfg/analyze.py` | 项目、文件或旧 CPG，可按 `--scope` 筛选并发导出 `analysis/[tag]/`，`--summary-only` 复用同一判定向标准输出写筛查结果 |
| `scripts/plan9-analysis/plan9-cfg/brief.py --analysis-dir` | 已有 CPG。生成摘要，按需导出函数明细，也用于区域查询 |
| `scripts/plan9_match.py --analysis-dir analysis/<tag>` | 读取上面的源端事实，用三库匹配资产并选择路线，写到 `matching/<tag>/` |

## 区域查询

`brief.py --cpg <图> --function <名称或 ID>` 列出可查区域。用 `--region` 指定循环 ID、`body` 或 `slice-<站点 ID>`。每个区域保留全部指令、定义使用、出口和宿主位置。指令带行号、原文及宏调用与模板版本，缺失的宏登记显式标出。

同一函数可重复传 `--region`，例如 `--region "$LOOP" --region "slice-$SITE" --json`。同一进程内只重建一次图并分析一次函数。单个区域返回对象，多个区域按输入顺序返回紧凑 JSON 数组，重复项保留。任一项失败时只返回诊断，退出码非零。

切片重算完整成员与消费者，核对摘要中前 24 条指令和前 12 个消费者是完整集合的前缀，标明截断前后的数量。若操作名对应多个站点，返回全部候选 ID，须用精确站点重查。查询结果只供核对，绑定仍按摘要与资产契约独立复算。

## 资产分级

| 层级 | 资产路径，相对 `assets/` | 引擎职责 |
|---|---|---|
| L0 | `plan9-analysis/architecture/amd64.json` | `plan9_isa.py` 展开寄存器别名、位宽和条件码 |
| L1 | `plan9-analysis/instructions/amd64.json` | `effects.py` 核对操作数形态，计算读写、扩展和标志。复杂向量复用 `avx_effects.py` |
| L2 | `plan9-analysis/behaviors/*.json` | 识别清零、索引读、同块同址字节先读后写、掩码哈希与 `"symmetric"` 对称融合计算等局部行为 |
| L3 | `plan9-analysis/patterns/*.json` | 组合行为，如同址先读后写、同块两字节交换、按查表结果再次索引 |
| 区域与召回 | `plan9-analysis/recognition/*.json` | `plan9_regions.py` 分析跨块站点、访存来源、循环和出口。指令族信号只辅助召回 |
| L4 | `plan9-arm64/operators/`、`plan9-arm64/atoms/primitives/` | `asset_registry.py` 核对签名、效果、站点和适用性。通过 `optimization_ref` 或原语清单定位实现 |

分析资产只使用 JSON，禁止脚本、表达式求值、任意函数调用、自定义循环、递归规则和任意图遍历。

## 数据流

1. `scripts/plan9-analysis/plan9-cfg/prepare.py` 用随附 vendor 离线构建 Go 前端。`run.py` 校验选中文件、构建条件与 `cross_package_call_sha256`。`hosts.go` 与 `repo_callers.go` 提取操作数、基本块、Go 声明、ABI0 槽位与仓内同包/跨包调用方。
2. `cpg.py` 计算可达性、活跃集、到达定义、控制依赖和自然循环。`plan9_frame.py` 校验单函数 ABI0 帧、`runtime·memmove(SB)` 特例、单指令 `JMP` 转发与 `--scope` 准入分类；`plan9_flow.py` 索引图边，`may_alias` 不能证明同址。
3. `static_ir.py` 从 CPG 提取逐条语义。操作 ID 如 `b003/i2`，定义值如 `b003/i2:AX`。合流保留全部到达定义。读改写拆成同源事件，加载的值与运算结果分开。
4. `plan9_query.py` 编译带类型的查询并在编译期展开 `"symmetric"` 交换律规则。`plan9_patterns.py` 按索引连接并以规范 `id` 去重输出。`plan9_provenance.py` 验证值流与合流来源。`plan9_relations.py` 检查控制路径和访存范围。各函数独立计费和缓存。
5. `plan9_loop_opt.py` 计算单函数 `optimization` 证据（循环角色、访存步长、多指针别名风险、跨调用方守卫交集与展开/跨 ISA 提示）。普通摘要和明细共用 `analysis_report.py`。`asset_registry.py`、`plan9_match.py` 与 `plan9_plan.py` 短路跳过 `out-of-scope` 与 `hw-probe` 条目并对 `in-scope` 函数复算绑定。

例如指针加上内存中的偏移时，目标旧值仍是指针来源。经结构体字段取指针后写入则标记 `origin.indirect`。裸 SP 只有在可追到入口且访问完全落在已知局部帧内时才计入栈内读写。

汇编使用宏时，函数带宏定义和调用索引，展开出的指令引用所属调用。字段和读取规则见[宏来源字段](AMD64宏来源字段.md)。

## Go 参考与入口基线

摘要的 `go_references` 按关系标注阅读角色：`entry-baseline`、`caller-baseline`、`wrapper-baseline`、`alternative-implementation`、`alternate-branch-logic`、`post-call-logic`。续写与互补分支里的函数是调用点前后的逻辑，不是入口的纯 Go 对照。

`pure_go_fallback` 只取入口基线，并要求同包同名实现唯一、基线构建排除汇编文件及其无体声明、实现不转发到其他汇编入口、签名与入口声明兼容。任一条件不满足就留空，原因写在 `fallback_status.reasons`。

只在其他架构或未配置标签下生效的同名实现列在 `other_build_implementations`，并给出所需条件。沿调用链无法唯一回查的位置列在 `reference_gaps`。定位到基线只说明可以构造差分对照，独立性与输出等价仍须实测；Go 代码用于阅读和做测试对照，不是 ARM64 交付物。

## 扩展行为和算子

扩展规则见 [v2 查询格式](AMD64语义关系与资产.md)和[资产维护](AMD64静态分析资产维护.md)。

- 两个地址交换字节时，先写回的地址记为 A。两次读取均须先于首次写回，值流交叉且期间没有覆盖对应字节的写入。高字节寄存器与低字节共用寄存器 ID，无法确定位段时保留访存范围，停止推断传值。
- 位移分别为 0、2 的局部交换可以召回通道交换候选。位移 0、1 不满足该条件。整函数替换还需要证明入口长度条件、步长、整段写入范围和循环次数。
- 在 L2 提取操作及访存事件的角色，在 L3 声明值依赖、控制条件、合流约束和输出。位宽或寄存器变体可共享同一个输出类型。
- 已有区域站点由 `applicability.requires_patterns` 限定模式。多条必要模式须在同一站点命中。对新行为，在 `requires_operations` 和 `requires_patterns` 同时声明输出类型，即可从 `pattern_sites` 直接核对绑定字段。示例见 `hash-index-update.json`。
- 原语用 `analysis_binding` 声明模式、参数和结果，须满足 `requires`。可用 `site_parameters` 核对参数与站点属性。`operations` 含同名模式时可直接使用其站点。

## 交付文件

`index.json` 记录构建条件、源码/跨包调用/资产摘要、准入模式 `scope`、排除列表 `out_of_scope`、`hw_probes`、诊断、未生效函数和 `functions[]`，`go_source_sha256` 含主构建与基线构建读取过的 Go 文件。按每项的 `directory` 定位明细。独立命令还写出 `briefs.json` 和 `briefs.md`。

`analysis/<tag>/` 只有源端事实。`matching/<tag>/` 另有自己的 `index.json`、`migration-briefs.json` 和 `migration-briefs.md`，每个函数的目录名与源端相同。下面各节提到的绑定、候选和路线字段都在 `matching/<tag>/` 里。

| 函数文件 | 内容 |
|---|---|
| `summary.json` | 函数 ID、状态、事实数量、覆盖与缺口；`lifted` 指向行为视图。匹配目录里的同名文件另有已绑定资产 |
| `function.json` | 签名、帧、控制流、读写来源、出口、整体契约与优化证据 `optimization`；汇编使用宏时带 `macro_templates`、`macro_calls`、`macro_incomplete` |
| `lifted.txt` | 由下列事实排成的逐语句行为视图，每条语句以操作 ID 开头；读法与省略规则见[函数行为视图](AMD64函数行为视图.md) |
| `regions.json` | 函数体、循环、基本块、出入口、活跃值和操作集合 |
| `semantics.jsonl` | 可达操作、输入输出、访存事件及副作用；宏展开出的操作带 `macro_id` |
| `dataflow.jsonl` | 定义使用、控制依赖、循环携带和可能别名边 |
| `facts.jsonl` | 行为、区域事实、值绑定、操作 ID 和来源事实 ID |
| `relations.json` | 预算、已消耗工作量、关系求证计数和最多 32 条未决样例 |
| `matches.json`（匹配目录） | 识别结果、实现适用性、引用、绑定、冲突及待核条件；可选原语已核对的站点在 `advisory_sites` |
| `bindings.json`（匹配目录） | 可绑定站点的输入、输出、加载宽度和活跃值 |
| `residuals.json`（匹配目录） | 块内未绑定区间、操作 ID、跨界值和访存 |
| `coverage.json`、`gaps.json` | 按最高层级去重的覆盖、重叠和未确定项 |

## 判断边界

`complete` 表示没有记录到分析缺口。只有选中的 `full` 内核才覆盖整函数。局部绑定仍须检查边界、别名和副作用，计划校验与差分要求不变。

`partial` 只表示局部兼容。仅有实际 `bindings` 的原语进入 `bindable`。无绑定的局部候选列入 `manual_candidates`，声明 `binding_role: advisory-inline` 的可选原语除外：它只把核对通过的站点列入同一候选的 `advisory_sites`，不占用操作。中间值或标志位另有用途、多个替换争用同一指令时，记录 `pending_bindings`，保留整组计算。

`migration_route` 只说明实施路线：整核、上游 C、短叶、局部原语、骨架或自写，取值里不再有 `go-pure-fallback`。`c_seed_route` 独立选择编写 C 的参考：已选的 `full` 内核、`confidence` 不低于 `medium` 的上游 C、`fallback_status.verdict` 为 `located` 的入口基线（`go-pure-fallback`）。都没有时为 `c2plan9-isa-synthesize`，`c_seed_reason` 写明须据行为证据实现。旧摘要只有 `pure_go_fallback` 而没有 `fallback_status` 时，只保留线索并要求重新提取。续写、互补分支、调用方基线与其他构建下的实现只列为阅读线索。

摘要另有函数级的 `pending_bindings` 与 `advisory_sites`，按资产汇总站点数、操作数与原因，与 `bindable`、`manual_candidates` 分开，逐站点记录仍在 `candidates`。只凭被替换的 x86 指令或通用信号召回、又未证明局部条件的候选是弱提示：不进入 Markdown 默认列表，也不进入 `suggested_routes` 和 `matched_operator`。判为 `incompatible` 的非弱提示单列为 `Key conflicts`，有候选时 `Candidate display` 行给出显示数、召回总数与隐藏原因。完整候选与反证保留在 `migration-briefs.json` 和 `matches.json`，展示不改变选中内核、档位与覆盖。

`plan9_match.py` 生成摘要与 `asset_registry.py match --brief-json` 共用变体规则：完整文档按分组重算角色，冗余档位的两个路线字段都是 `skip-redundant-x86-tier`；单行或缺成员时不新增跳过结论，也不沿用输入里的角色。

16 位表与要求至少 32 位表项的骨架不兼容。可单独绑定已证明的哈希计算，保留表读写。

首差和汉明距离仍缺完整的边界与返回语义证明，当前只报告线索或局部行为。64 位乘移也不能直接绑定 32 位乘法原语，`kp_hash6_mul` 还要求乘法前左移 16 位。

`recognition` 区分线索 `hint` 和行为命中 `matched`。即使行为已确认，签名、访问范围或最终结果没有证据时，实现仍可能为 `insufficient`。未知指令、调用效果不明和预算耗尽会进入缺口。某条可选查询无法求证只记入关系诊断。
