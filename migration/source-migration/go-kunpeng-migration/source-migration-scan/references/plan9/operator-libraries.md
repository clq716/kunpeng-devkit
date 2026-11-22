# 三库架构：原子库、算子库与算子优化库

普通 Plan 9 的语义匹配资产按"识别什么 / 怎么识别 / 怎么实现"分为三个库。本文说明三库的结构、
schema、新增算子的步骤与双引擎回归方法；匹配流程本身见
[属性图、原子规则及算子生成流程](../../../references/plan9-operator-workflow.md)。

> **不变式**：验证管线不随三库变化。obligations 补证、区域闭合检查、效果矛盾检查、
> protected 接管互斥、模板绑定校验与 SVE 编码核验始终是准入的唯一裁决者。
> 识别引擎（无论声明式 pattern 还是手写识别器）只能产出提案。

## 1 概念与分层

```
原子库 atoms/atoms.json             算子库 operators/<family>.json           算子优化库 optimizations/
指令级：语料 ID、操作数形式、     语义级：算子契约 + 识别 pattern            目标级：scalar/neon/sve
ARM64 展开引用                   （源端形状，amd64 世界）                  模板 + features + 测试套件
        │  多个原子组成                │  契约唯一权威                        │
        └────────────→ 一个算子 ←────────────┘                一个算子 → 多档实现
```

- **原子库**回答"这条指令有哪些可执行形式、需要什么证据"。`atoms.json` 由
  `plan9_atoms.py export` 从语料 CSV、助记符索引和 FORMS 目录生成，是生成物，不手改；
  权威源仍是 `assets/plan9-arm64/go-plan9-amd64-arm64-mapping.csv` 与 `scripts/plan9_atoms*.py`。
- **算子库**回答"这个算子的语义契约是什么、在源码里长什么形状"。每个 family 一个 JSON，
  `contract` 是契约唯一权威：已迁移 family 的模板 `region_match.required` 必须与其逐字段一致
  （加载校验强制）。
- **算子优化库**回答"识别出来后在 ARM64 上怎么实现"。就是现有
  `optimizations/kernels.json`（整函数模板，正文在 `optimizations/kernels/<id>/`）与
  `optimizations/regions.json`（区域模板，正文在 `optimizations/regions/<id>.s.tmpl`），
  其 `region_match.required` / `semantic` / `variant` / `features` 即实现档位声明，
  本轮不迁移文件、只做字段级引用。

## 2 算子库条目 schema

```jsonc
{
  "schema_version": 1,
  "id": "u64-sum",                       // 语义身份，也是模板 region_match.family
  "contract": { ... },                   // 契约事实；与 region_match.required 逐字段一致
  "recognition": {
    "patterns": [
      {
        "id": "u64-sum-single-block-loop",
        "kind": "proof",                 // proof：谓词足够强，提案即等价旧识别器
        "scope": "loop",                 // function | loop | chunk
        "shape": {
          "kind": "loop-tail",           // loop-tail（单块循环体+锁存尾）或 chain（def-use 链）
          "single_block": true,
          "tail":   [ {"node": "step", "op": "INCQ", "args": {"0": "index"}}, ... ],
          "body":   [ {"node": "acc",  "op": "ADDQ", "memory": {...}, "writes": ["accumulator"]} ]
        },
        "edges": [["load", "acc", "loaded"]],     // chain 形：reaching-def 边（可指名值/flag）
        "predicates": ["closed_region", "distinct_from:accumulator,base,index,count", ...],
        "facts": {"base": {"node": "acc", "field": "base"}, "element_bits": 64},
        "requirements": ["zero-or-contract-initializer", ...]   // proof 形必填；recall 形自动合成
      }
    ]
  }
}
```

**两级 pattern**：

- `proof`：形状绑定 + 谓词足以完成旧识别器的全部静态检查，提案 requirements 与旧识别器
  一致（如 u64-sum 单块循环）。双引擎差分要求 proof 级匹配逐字段一致。
- `recall`：只证明声明的值链，提案保持 `pending`，requirements 由引擎按 anchors 规则合成
  （`graph-observable-result`（结果流族）+ `fact.<契约键>` + `host-binding-and-exits`），
  与 anchors 对同一区域产出的提案 id、字段完全一致。补证仍走 proofs.json 的 obligations。

**谓词字典**（`scripts/plan9_recognition.py` 的 `PREDICATES` 注册表，按需扩充）：
`closed_region`、`no_unresolved_gaps`、`no_forbidden_effects`（包裹既有矛盾效果检查）、
`distinct_regs` / `distinct_from` / `distinct_pair`（参数化判断，新 pattern 改用约束表达）、
`isolated_control_regs`（控制寄存器不被未绑定指令改写）、`no_gc_pointer_writes`。
带参谓词写作 `名字:参数1,参数2`。

**shape 节点术语**：`op` 为归一化 opcode 的正则（或 `op_class` 引用条目级 `op_classes`
指令组）；`memory` 支持 `access/scale/base/index`（绑定或断言）、`width_bits`（字面量，
或 `{"bind": "变量"}` 从源指令绑定访问宽度）、`disp`（字面量或表达式）；`args` 按位置绑定，
负位置从末尾计数；`imm: {"bind": 变量, "absent_value": n}` 绑定立即数（无立即数时取缺省值，
如 `INCQ` 等价步长 1）；`writes` 断言写入值。链式边不指名值时取"生产者写入 ∩ 消费者读取
且 reaching-def 唯一"的值；`loop-tail` 的 `body_repeat` 用量词展开循环体（`times`/`range`），
单元内 `disp` 表达式的 `{{k}}` 为重复计数。

## 2.5 形状与参数分离：variables / constraints / derives

三库只描述**形状**；参数按三类显式流动，全部在 pattern 条目上声明：

```jsonc
{
  "variables": {                      // 形状变量：匹配时从源码绑定
    "E": {"const": 8},                          // 常量
    "index": {"domain": "gpr64"},               // 寄存器类
    "step_elems": {"domain": "imm", "range": [1, 16]},   // 立即数 + 值域
    "times": {"domain": "int", "range": [1, 16]}
  },
  "constraints": [                    // 跨变量约束（求值失败即拒绝提案）
    "step_elems == times",
    "distinct_from(accumulator, base, index, count)",
    "index != count"
  ],
  "derives": {                        // 生成参数：求值后随提案流入优化库
    "unroll": "times", "step": "step_elems"
  }
}
```

约束/推导表达式支持 `+ - * / == !=`、`distinct(...)`、`distinct_from(a, 其余...)`，
纯整数算术，寄存器值只参与比较；`derives` 可回填同名变量（先求值、后校验，如
`"W": "W_bits / 8"` 把从访问宽度绑定的 `W_bits` 换算成字节宽度）。求值在**最终绑定**
和**每个重复单元环境**上分别进行，别名（如临时寄存器撞累加器）在任一单元失败即整体拒绝。

参数的三个去向：

1. **识别判断** → `constraints`（替代谓词携带参数的旧写法，谓词库只留形状无关的语义判断）
2. **提案输出** → match 的 `bindings`（形状变量）与 `derives`（生成参数），随候选清单
   进入 components，供阶段 5/6 溯源
3. **优化库消费** → 模板条目 `consumes: {模板参数: "derives.<键>"}`：generate 装配
   bindings 时自动注入（recipe 人工绑定优先），`param_domains` 复用模板参数既有的
   uint min/max 域机制。旧的三处参数特判（混合编码 layout、packing split 校验、
   查表 elements 前导）保留为权威，与声明做一致性核对（双轨）。

**原子库域表（双轨）**：`atoms.json` 顶层 `domains` 节声明操作数取值域（立即数 range、
立即数谓词、寄存器别名表、向量宽度与寄存器上限、结构类清单），由 `plan9_atoms.py export`
从解析器常量生成；`--check` 除再生一致外，还对每个域取边界值跑解析器做行为一致性抽样
（声明是权威，解析器是执行器，两者漂移即失败）。

**门禁基线**（自带回归资产，全部仓内输入）：识别引擎与手写识别器差分
`changed=0`（`python3 -B scripts/plan9_pipeline.py library-diff --cpg <fixtures CPG>
--strict`，语料 `assets/plan9-arm64/fixtures/`）；展开循环正例获得 proof 级提案
（`bindings/derives` 完整）、步长不匹配负例被拒；掩码扫描参数化 pattern 以宽度
绑定命中 16/32 字节两种 ISA 拼写（bounded-first-difference 召回不减，已有证明
不被降级）；`python3 -B scripts/plan9_atoms.py export --check` 全绿（域表再生
一致 + 边界行为抽样）；用例集 `optimizations/tests/cases.json` 可加载。基线最初
在实际项目迁移中校准，校准结论已沉淀为上述仓内资产；**不得以"曾在其他项目跑过"
替代门禁执行**。

## 3 识别引擎与接入

`scripts/plan9_recognition.py` 是解释执行 pattern 的通用引擎：按 CPG 区域
（function/loop/block）× pattern scope 遍历，产出与旧识别器完全相同的 proposal 结构，
直接进入既有 `build_match` / `resolve` 管线。

`plan9_operators.py match` 的三档模式（`plan9_pipeline.py match --engine`）：

| 模式 | 行为 |
|---|---|
| `default`（默认） | 有库条目的 family 先走引擎，其余全部走旧识别器——生产路径行为不变 |
| `library` | 已迁移 family 由引擎独占（识别器与 anchors 对其静默），其余同 default |
| `legacy` | 完全历史路径 |

## 4 双引擎差分回归

```bash
# 对fixtures出图后，对比两种引擎在同一 CPG 上的匹配
python3 -B scripts/plan9_pipeline.py library-diff --cpg "$WORK_DIR/cpg/cpg.json" [--strict]
```

报告 `added/removed/changed` 三段。解读：

- **回归信号**：`removed`/`changed` 中出现 `status=matched` 条目、facts 或 requirements
  变化、proof 级匹配不再逐字段一致。
- **预期差异**：library 模式下迁移 family 由引擎独占，legacy 模式 anchors 的宽松召回
  （例如 ADDQ 环携带自消费产生的 chunk/function 级 pending）会从 library 侧消失——
  `removed` 中全部为 `status=pending` 的 anchors 条目属预期；引擎较 anchors 多接受的
  形状出现在 `added`（如 ADDB 计数环）。
- `--strict` 在存在任何差异时非零退出；出现预期差异时先核对上述分类再决定是否收紧 pattern。

回归语料在 `assets/plan9-arm64/fixtures/`（每个试点 family 正例 + 负例，
见其 README）。负例标准：两引擎都不得产生 `matched` 接管。

## 5 新增一个算子的步骤

1. 在 `operators/<family>.json` 写契约与 pattern（契约复制该 family
   `region_match.required`，逐字段一致是加载校验的硬条件）。
2. 若模板/测试尚缺，按既有资产约定补 `optimizations/regions.json` 条目与三档 `.s.tmpl`、
   `optimizations/tests/cases.json` 套件（算子优化库职责，与识别解耦）。
3. 在 `assets/plan9-arm64/fixtures/<场景>/` 加正负例汇编，跑 `library-diff` 至
   proof 级逐字段一致或 recall 级与 anchors 对齐。
4. **语义差分门禁（z04 强制）**：每个 region 模板入库时必须附带最小语义差分
   fixture——正例 = 契约语义（如"每单元复位"），负例 = 违反契约（如"循环外
   一次清零+体内链接"）；门禁命令 = `plan9_tests.py select --semantics <该族
   语义> --reuse <正例套件> && render && go test`——**语义差分不通过不入库**
   （实测教训：模板语义缺陷在项目级差分测试才暴露，返工 43 分钟；入库时一例
   即可拦截）。
5. `python3 -B scripts/plan9_pipeline.py coverage` 通过（含三库审计段：
   每族的 pattern 数、三档实现有无、契约一致性、无悬空引用）。
6. 扩充谓词或 shape 能力时改 `plan9_recognition.py`，并同步本文第 2 节的字典。

## 6 缺失沉淀流程（项目迁移的持续飞轮）

每次真实项目迁移结束（阶段 6），把 `library-diff` 的 removed/changed 与阶段 5
端到端 profile 的残余瓶颈，按归纳决策树分四桶写入 backlog：

| 桶 | 判定 | 沉淀动作 |
|---|---|---|
| 算子 family | 源形状可用契约描述 | `operators/<family>.json`（§5 五步） |
| 优化模板 | 仅实现侧手法，源形状多样 | `optimizations/regions|kernels` 模板 + recall pattern |
| 定式指引 | 多状态机内核，无法形状化 | arm64-performance-patterns.md / isa-tier-dispatch |
| 流程闭环 | 阶段性缺口而非资产缺口 | workflow 文档阶段闭环 |

每桶按"实证频次 x 收益"排优先级；`fixtures/` 同步补正负例；
入库即受双引擎差分与三库审计门禁约束。

桶 2/桶 3 已机器初筛：`plan9_pipeline.py profile-triage --matches <match 输出> [--results <results.json>]`
输出四桶 backlog JSON（桶 2 缺档列表来自三库审计、桶 3 撤回候选来自 verify_entries 的
dominates 判据、桶 1/4 附原子提示待 agent 判断）。配套**活值归宿 lint**：pattern 的
`carried: {模板输出参数: 形状变量}` 声明在 generate 时强制"内核产出 = 源侧活值归宿"
一一对应，违反即拒绝出候选。

**L1/L2/L3 分诊纪律**：扩展失败先归层——L1 数据扩展（缺 family JSON，最常见）、
L2 引擎能力扩展（pattern 语言缺构造，如 phases/宽度绑定/角色不变量）、L3 范式边界
（状态机内核，走定式）。同一项目连续多个缺口落在 L2 时，优先补引擎构造而非堆积定式。


**边界**：结果流族（byte-count-equal、bounded-first-difference）与打包、混合编码族
的完整证明依赖路径敏感分析或结果流核对，现阶段以 recall pattern + obligations 补证
接入；`GRAPH_ONLY` 底线（引用不能代替结果流证明）不变。**多状态机内核**（LZ77 parse、
Huffman 表构建等数据依赖复杂、无法用形状+契约描述的内核）明确不做算子化，走
arm64-performance-patterns.md 的定式指引与 agent 设计。

**算法级替换算子**（如 hash-index-update 的 MUL+LSR → CRC32C）引入新义务类型
`rehash_equivalence`：输出允许随多项式不同，但哈希仅用于候选筛选、表内自洽、
命中后全值比较的宿主契约不变——该义务作为 contract 事实键（`fact.rehash_equivalence`）
经 proofs.json 补证，验证管线零特判。
