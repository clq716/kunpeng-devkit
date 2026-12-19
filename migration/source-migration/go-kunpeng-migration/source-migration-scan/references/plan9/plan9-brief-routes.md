# Plan 9 函数摘要的路线、参考与候选阅读

读 `*_briefs.md` 时用本篇区分三件事：`migration_route` 说明怎样产出 ARM64 汇编，`c_seed_route` 说明编写 C 时参照什么，`bindable`、`manual_candidates`、`pending_bindings`、`advisory_sites` 说明局部可以复用到什么程度。适用性的含义见 [operator-libraries.md](operator-libraries.md) 第 2 节，命令见 [plan9-operator-workflow.md](plan9-operator-workflow.md)。

## 1. 实施路线与算法参考分开选择

| `migration_route` | 成立条件 | 对应的 `c_seed_route` |
| :--- | :--- | :--- |
| `review-platform` | 可达指令涉及平台查询或计数器，须先[复核平台语义](plan9-source-disposition.md) | `review-platform`，保留待处理 |
| `standard-kernel` | 内核为 `full` | `standard-kernel`：已选内核的 C 源码与档位 |
| `upstream-c` | 上游 C 的 `confidence` 为 `high` 或 `medium` | `upstream-c`：同一份上游 C |
| `short-scalar-plan9` | 不超过 45 行的标量叶子 | 按下一张表 |
| `c2plan9-primitive` | 有受管绑定 | 按下一张表 |
| `c2plan9-skeleton` | 骨架为 `partial` 或 `full` | 按下一张表 |
| `c2plan9-isa-synthesize` | 以上都不成立 | 按下一张表 |

除平台复核外，按下表独立选择参考来源。

| `c_seed_route` | 成立条件 |
| :--- | :--- |
| `standard-kernel` | 已选中 `full` 内核 |
| `upstream-c` | 上游 C 的 `confidence` 为 `high` 或 `medium`；`low`（如只有一条显式引用）不算 |
| `go-pure-fallback` | `pure_go_fallback` 非空且 `fallback_status.verdict` 为 `located` |
| `c2plan9-isa-synthesize` | 以上都没有，`c_seed_reason` 以 `No algorithm reference` 开头 |

`go-pure-fallback` 只表示把 Go 参考译成 freestanding C 再经 `c2plan9.py` 编译。Go 代码是阅读材料和差分对照，交付物仍是 ARM64 汇编。没有参考时必须据 `briefs.json` 与分析目录里的操作、区域和出口实现。单个局部站点不改变参考：有受管绑定的函数照样列出整函数的参考位置。

`Call path: no caller in this build context` 只说明当前构建下没有调用方：先查更高 GOAMD64 档位和其他构建标签下的调用方，不得据此放弃迁移。

`go_references` 按角色列出续写（`post-call-logic`）、互补分支（`alternate-branch-logic`）、调用方基线（`caller-baseline`、`wrapper-baseline`）和分发变量的其他取值（`alternative-implementation`），只说明调用点前后的逻辑。`other_build_implementations` 是其他构建条件下的同名实现。两者都不能选出整函数基线，`c_seed_reason` 只把它们列为阅读线索。

旧摘要可能只有 `pure_go_fallback` 而没有 `fallback_status`。这种回退没有资格记录，可能来自续写：复算时保留文件与函数名作线索，`c_seed_reason` 写明 `re-extract`，重新提取后才有可用的入口基线。

- 正例（Good）：`pure_go_fallback` 非空且 `fallback_status.verdict` 为 `located`，`c_seed_route` 为 `go-pure-fallback`，原因带文件与行号。
- 反例（Bad）：入口只有调用后的续写，就把续写函数当成 `go-pure-fallback`；因为存在一个受管绑定站点，就在摘要里删掉参考位置。

## 2. 局部机会与待补证据

| 字段 | 含义 | 后续动作 |
| :--- | :--- | :--- |
| `bindable` | 已核对通过的受管绑定，`Proven bindings` 行给出站点 | 只替换 `bindings` 列出的操作 |
| `manual_candidates` | 局部条件成立但没有绑定 | 对照站点补证后再绑定 |
| `pending_bindings` | 条件未满足的站点，带 `reasons` 与 `values` | 保留这些计算，按原因核对 |
| `advisory_sites` | 可选原语已核对的站点，只是提示 | 需要时在计划里显式绑定，不计入覆盖 |

四者按资产汇总站点数与操作数，逐站点记录在 `candidates` 的同名字段里。只有受管绑定产生 `primitive:` 建议路线，可选原语不产生。`Local coverage` 行给出绑定替换了多少操作、多少操作在等待或只有提示，其余操作都由入口自己实现。

缺口影响的结论不得靠猜测放行，先查分析目录的 `gaps.json` 与 `facts.jsonl` 补证。

需要逐条操作的计算过程时，读函数小节 `Behavior view` 行指向的 `lifted.txt`。

## 3. 默认列表与隐藏的候选

Markdown 默认最多各显示 10 行冲突和 10 行候选，完整候选与反证在 `briefs.json` 的 `candidates` 和分析目录的 `matches.json`。

- `Key conflicts`：语义召回且判为 `incompatible` 的候选，不得使用。
- `Candidates`：先列可执行绑定，再列可用站点与可补证的候选，同级按适用性、分数、ID 排序，与输入顺序无关。
- 只凭被替换的 x86 指令（`atom:`）或通用信号（`isa:`、`opcode:`、`signal:`）召回、又没有证明局部条件的候选是弱提示，不进入默认列表。
- `Candidate display` 行写出显示数、召回总数、隐藏原因与明细位置，没有候选时不输出。弱提示不会挤掉可用项和冲突。

- 正例（Good）：`Candidate display: 14 of 18 shown, 7 under Key conflicts; hidden: 4 by replaced x86 instruction only; all in `<目录>/matches.json`。
- 反例（Bad）：用召回总数回答展示了多少；为了凑满 10 行把 `atom:` 召回的原语放回默认列表。

## 4. 同族变体

`brief.py` 生成摘要与 `asset_registry.py match --brief-json` 复算共用同一套规则：`review-platform` 入口逐一保留，其他入口在同文件内剥离 x86 档位后缀归为一族，`redundant-x86-tier` 的两个路线字段都是 `skip-redundant-x86-tier`。复算只在完整文档（`briefs` 行数等于 `function_count`）上按分组重算角色；单行或缺成员时不新增跳过结论，也不沿用输入里的角色。`safe`、`unsafe`、`overrun` 等语义不同的变体各自独立，见 [isa-tier-dispatch.md](isa-tier-dispatch.md)。
