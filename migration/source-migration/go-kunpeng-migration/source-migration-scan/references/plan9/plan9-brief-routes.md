# Plan 9 路线与候选

在 `matching/<tag>/migration-briefs.md` 中，`migration_route` 选实施路线，`c_seed_route` 选 C 参考。见第 2 节、[算子库](operator-libraries.md)第 2 节及[操作说明](plan9-operator-workflow.md)。

## 1. 实施路线与参考

| `migration_route` | 成立条件 | 对应的 `c_seed_route` |
| :--- | :--- | :--- |
| `review-control-flow` | 未还原控制转移或[直接外跳](plan9-external-jumps.md) | `review-control-flow`，保留待处理 |
| `review-platform` | 平台查询或计数器，先[复核](plan9-source-disposition.md) | 同左，待处理 |
| `review-symbol-address` | 结果写入[符号地址](plan9-symbol-address.md) | 同左，待处理 |
| `standard-kernel` | 内核 `full`，见[整核入口](plan9-direct-entry.md#整核入口) | `standard-kernel`：已选内核的 C 源码与档位 |
| `upstream-c` | 上游 C 的 `confidence` 为 `high` 或 `medium` | `upstream-c`：同一份上游 C |
| `c2plan9-skeleton` | 有 `entry_point`，先核对[直调前提](plan9-direct-entry.md) | 见下表 |
| `short-scalar-plan9` | 不超过 45 条指令且无循环的标量叶函数，按 C 批次生成 | 见下表 |
| `c2plan9-primitive` | 有受管绑定 | 见下表 |
| `c2plan9-skeleton` | 骨架为 `partial` 或 `full` | 见下表 |
| `c2plan9-isa-synthesize` | 以上都不成立 | 见下表 |

遇到 `review-control-flow`，用同一构建上下文的源端反汇编对照指令、分支、读写与返回点。涉及平台操作须复核平台语义。补证前禁止整核替换、合并变体或选档。已证绑定限原站点。

正例。原始字节已完整还原并验证后继，再按可达操作选择路线。反例。只见加载参数和首条 `BYTE`，随后汇编未解析。此时 `SCALAR`、`register-only` 和写入数 0 仅描述可见部分，禁止推断整函数是无写回的短叶。

除上述两条复核路线外，按下表独立选择参考来源。

| `c_seed_route` | 成立条件 |
| :--- | :--- |
| `standard-kernel` | 已选中 `full` 内核 |
| `upstream-c` | 上游 C 的 `confidence` 为 `high` 或 `medium`；`low`（如只有一条显式引用）不算 |
| `go-pure-fallback` | `pure_go_fallback` 非空且 `fallback_status.verdict` 为 `located` |
| `go-family-reference` | 有同族角色的参考并通过[一致性准入](plan9-channels.md) |
| `c2plan9-isa-synthesize` | 以上都没有，`c_seed_reason` 以 `No algorithm reference` 开头 |

`go-pure-fallback` 与 `go-family-reference` 都要求将 Go 参考译成 freestanding C，用 `c2plan9.py` 生成 ARM64 汇编。Go 只供阅读和差分。无参考时按 `migration-briefs.json` 与源端的操作、区域和出口实现。局部绑定不改变整函数参考。

`Call path: no caller in this build context` 只说明本构建无调用方。须查更高 GOAMD64 档位和其他标签，不得放弃迁移。

`go_references` 包含尾跳目标、后续逻辑、互补分支、调用方或包装层基线和其他分发实现。`other_build_implementations` 是其他构建的同名实现。未通过准入的都只作阅读线索，不能作为整函数参考。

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

缺口影响的结论不得靠猜测放行，先在 `analysis/<tag>/` 下按函数查 `gaps.json`、`facts.jsonl` 补证。

逐条计算过程见源端的 `lifted.txt`。

## 3. 默认列表与隐藏的候选

Markdown 各列前 10 行冲突与候选，详见 `migration-briefs.json` 的 `candidates` 和匹配目录的 `matches.json`。参考层不判适用性，列于 `References` 行，见[分层与治理](plan9-asset-tiers.md)。

- `Key conflicts`：语义召回且判为 `incompatible` 的候选，不得使用。
- `Candidates`：先列可执行绑定，再列可用站点与可补证的候选，同级按适用性、分数、ID 排序，与输入顺序无关。
- 只凭被替换的 x86 指令（`atom:`）或通用信号（`isa:`、`opcode:`、`signal:`）召回、又没有证明局部条件的候选是弱提示，不进入默认列表。
- `Candidate display` 行写出显示数、召回总数、隐藏原因与明细位置，没有候选时不输出。弱提示不会挤掉可用项和冲突。

- 正例。召回 18 项且展示 14 项，其中冲突 7 项。另 4 项只有被替换的指令证据，查函数目录的 `matches.json`。
- 反例（Bad）：用召回总数回答展示了多少；为了凑满 10 行把 `atom:` 召回的原语放回默认列表。

## 4. 同族变体

各 `review-*` 入口逐一保留；分族、冗余档位跳过与复算条件见[档位分发](isa-tier-dispatch.md)。`Channel`、`Oracle consistency` 与 `Controlled degradation` 行见[三通道与准入](plan9-channels.md)。
