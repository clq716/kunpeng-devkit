# 三库分层与资产治理

三库的目录与适用性取值见[三库资产结构](operator-libraries.md)。资产分直出层与参考层，原语分三种角色；规则由 `asset_registry.py` 维护，`validate --strict` 把关，收割工具入库时调用同一条规则。

## 1. 直出层与参考层

算子的 `tier_role` 写在 `operators/<id>.json` 与对应的 `meta.json`，两处须一致。

| `tier_role` | 哪些资产 | 匹配时 | 摘要里的位置 |
| :--- | :--- | :--- | :--- |
| `fast-path` | 已实现且声明了可机检 `applicability` 的内核与骨架 | 判适用性，`full` 即通道 A 直出 | `Candidates` 与 `FAST PATH` |
| `reference-only` | 没有适用性的内核与骨架、全部手册、待回填契约 | 不判适用性；按名称词元、指令信号、魔数常量与领域标签打分，取前 10 项 | `References` 行 |

参考层只作阅读材料：照它的 C 源或手册写通道 B/C 的 C，不能当整核直接编译，也不产生 `insufficient` 候选。领域标签取算子的 `domain` 与骨架的 `traits`；某领域的算子声明过的指令信号命中时，该领域的参考加分，低于名称与魔数命中。各层数量看 `asset_registry.py catalog --json` 里每个算子的 `tier_role`，或 `validate` 输出的 `kernels_fast_path` 与 `kernels_reference_only`。

- 正例（Good）：函数名含 `popcount`、签名是 `[]uint64`，摘要的 `References` 列出按字节数位数的 `popcount-bitset`，模型照它改写出适配 64 位元素的 C，并跑差分。
- 反例（Bad）：把 `References` 里的内核当作 `full` 候选直接送 `c2plan9.py`；因为参考清单里没有想要的核就给它补一条带 `applicability` 的声明而不做验收。

## 2. 摘要里的候选列表

Markdown 各列前 10 行冲突与候选，详见 `migration-briefs.json` 的 `candidates` 和匹配目录的 `matches.json`。参考层不判适用性，列于 `References` 行。

- `Key conflicts`：语义召回且判为 `incompatible` 的候选，不得使用。
- `Candidates`：先列可执行绑定，再列可用站点与可补证的候选，同级按适用性、分数、ID 排序，与输入顺序无关。
- 只凭被替换的 x86 指令（`atom:`）或通用信号（`isa:`、`opcode:`、`signal:`）召回、又没有证明局部条件的候选是弱提示，不进入默认列表。
- `Candidate display` 行写出显示数、召回总数、隐藏原因与明细位置，没有候选时不输出。弱提示不会挤掉可用项和冲突。

- 正例。召回 18 项且展示 14 项，其中冲突 7 项。另 4 项只有被替换的指令证据，查函数目录的 `matches.json`。
- 反例（Bad）：用召回总数回答展示了多少；为了凑满 10 行把 `atom:` 召回的原语放回默认列表。

## 3. 原语的三种角色

| 角色 | 判定 | 用法 |
| :--- | :--- | :--- |
| `managed-region` | 有 `analysis_binding`，`binding_role` 缺省 | 证据绑定与受控 `/* @kp-call */` 注入；未绑定时，与它重叠的自写区域须写 `override` |
| `advisory-inline` | `binding_role` 为可选，且有 `analysis_binding` | 只提示站点，可直接 `#include` |
| `building-block` | 没有 `analysis_binding` | 普通积木：C 源直接 `#include` 调用，不声明 `primitive` 区域，不做 AST 调用可达检查，不要求 `override` |

受控注入与计划声明见[计划与生成记录](plan9-plan-records.md)。实际 `#include` 的非系统头文件摘要记在生成记录的 `dependencies` 里，普通积木也不例外。查目录用 `asset_registry.py catalog --primitives`，或读上下文包的 `primitives.headers`，每个函数带 `role`、签名、档位与 `requires`。

`analysis_binding` 已冻结：`maintenance/analysis-bindings.lock.json` 列出带契约的原语，增删都要在同一提交里改锁。不再为长尾原语补写契约，缺的积木直接 `#include`。

## 4. 治理规则

`validate --strict` 拒绝四类问题：`tier_role` 缺失或与规则推出的不一致；`meta.json` 与算子的 `tier_role` 不同；已实现的算子既无 `applicability`、`match_rules` 又只有 `priority`（壳文件）；锁文件与带契约的原语集合不一致。

新资产走收割工具 `go-kunpeng-asset-harvester`：入库时核对可机检适用性、正反路由样例与 920B 实测，缺任一项时把适用性草案移到不参与匹配的 `applicability_pending`，算子按 `reference-only` 入库；草案与生效的 `applicability` 不得并存。禁止为偶发长尾函数写整核模板或壳算子；四项晋升标准与复核报告见该工具的 `asset-abstraction-rules.md`。

```bash
python3 -B "$SKILL_DIR/scripts/asset_registry.py" --assets-dir "$SKILL_DIR/assets/plan9-arm64" validate --strict
python3 -B "$SKILL_DIR/scripts/asset_registry.py" --assets-dir "$SKILL_DIR/assets/plan9-arm64" catalog --primitives [--domain <领域>]
python3 -B "$SKILL_DIR/scripts/plan9_target_graph.py" impact --node <类型:ID> --direction downstream
```

改资产前后用 `plan9_target_graph.py graph` 核对依赖图，用 `impact --node <类型:ID>` 查某个规则、算子或原语的上游、下游与受影响的用例。
