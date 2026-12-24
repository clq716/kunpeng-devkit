---
status: current
covers:
  - scripts/plan9-analysis/plan9-cfg/asset_gaps.py
  - assets/plan9-analysis/maintenance/gaps.json
verified: ef740ee4
---
# 阶段 4 的 AMD64 资产缺口与分层验收

只读已有静态分析产物和资产声明。用固定输入判断本层规则是否符合预期，用真实语料统计影响范围。无需连接目标机。下列 Bash 命令在仓库根运行，外置自测目录由 Git 忽略。

## 1. 从资产声明查依赖

```bash
G=migration/source-migration/go-kunpeng-migration
T=migration/source-migration-test/go-kunpeng-migration-selftest
AUDIT="$G/scripts/plan9_target_graph.py"
OUT="$(mktemp -d)"
python3 -B "$T/run_analysis_acceptance.py" --inventory-only > "$OUT/cases.json"
python3 -B "$AUDIT" graph --cases "$OUT/cases.json" > "$OUT/graph.json"
NODE=rule:indexed-read-before-write
python3 -B "$AUDIT" impact --node "$NODE" --direction downstream --cases "$OUT/cases.json"
python3 -B "$T/run_analysis_acceptance.py" --affected-by "$NODE"
```

- `plan9_target_graph.py` 在源端依赖图上加了算子、原语和内核。只查 L0 到 L3 时用 `scripts/plan9-analysis/plan9-cfg/asset_audit.py`，子命令相同。
- 边由提供者指向使用者，沿用 ISA 编译结果、行为和模式声明、识别表、算子及优化注册表。无需另写依赖清单。用 `--direction upstream` 反查，`--direct` 只看一跳。
- `hint` 仅用于召回，`runtime` 需核对动态证据。静态图不推断脚本内部隐式生产者。`unconsumed` 是未发现静态消费者的输出类型，不能据此删除。缺失必需引用或实现时命令失败。
- 无外置测试时可省略 `--cases`。提供清单时，`case_ids` 和 `untested` 仅对清单有效。`--affected-by` 取当前节点及其下游，包含指令形态所属的操作码。变更或删除引用前先保存旧图，删除后再查新图会遗漏旧消费者。

## 2. 确认缺口

`ANALYSIS` 指向 `matching/<tag>/`，由 `plan9_match.py` 生成。换用 `asset_audit.py` 时改为 `analysis/<tag>/`，两者混用会报资产摘要不一致。生成步骤见[工具测试](AMD64静态分析工具测试.md)。`RUN_DIR` 指向已完成的固定语料 `run-*` 目录。

```bash
python3 -B "$AUDIT" gaps --analysis-dir "$ANALYSIS" > "$OUT/gaps.json"
python3 -B "$T/analysis_asset_report.py" --run-dir "$RUN_DIR" --audit > "$OUT/report.json"
```

单项目可加 `--function` 和完整 `function_id`，保留项目诊断和组内首条证据。批量结果在 `audit` 中，项目诊断计全体，函数和操作仅计固定代表。资产摘要不一致时停止，批量还校验引擎摘要。请使用对应版本或重新分析。

`findings` 按来源、原因和资产分组，统计事件及不同项目、函数数。各组可交叠。`sole_reason_functions` 仅统计函数中所有 gap 属同一原因的情况。待绑定、谓词未决、项目诊断与操作缺口分列，不能累加为未知指令数。

| 类别 | 核实依据与处理 |
|---|---|
| G1 缺资产 | 未建模操作码没有声明。先确认合法输入，再补声明 |
| G2 缺形态 | 已有操作码。核对宽度、角色、合法编码和上下文 |
| G3 上游缺口 | 检查前端、帧、定义和传播源。优先修最早失效的证据 |
| G4 通用能力不足 | 固定正确的上游输入，证明现有关系无法表达后再改引擎 |
| G5 契约不满足 | 检查参数、共享输出和冲突。未证明前保留原计算 |
| G6 证据不足 | 缺来源、预算用尽或条件未决时保留未知 |
| G7 明确不覆盖 | 人工说明范围、理由和保留的计算 |

分类和建议优先级由 `assets/plan9-analysis/maintenance/gaps.json` 维护。P0 先查正确性和分析中断，P1 补共用资产，P2 补局部变体，P3 记录低频需求。每条建议需复核。未配置的 gap 和待绑定原因另列 `unclassified`。未命中不自动判为 G1、G4 或 G7。

读写结构已证、计算公式未建模的操作带 `unmodelled-instruction-formula:<助记符>`，属于 L1 的值级缺口，只沿该指令的输出传播。它在 `gaps.json` 归入 L1/G6/P1：保持保守，不为这些指令补造公式。

宿主帧的槽位证据只对 ABI0 入口适用；寄存器 ABI 的入口不借用 ABI0 布局，按 `missing-or-incomplete-go-frame` 保留缺口。槽位缺口单列两类：写回越过声明槽末端（含宽度未知的参数槽写）按写回指令记 `abi-slot-overflow`（L0/G5/P1）；正常出口没有写全结果槽按出口记 `incomplete-exit-result`（L0/G5/P0），`missing` 列出未写全的槽。多次窄写累计覆盖同一槽不产生缺口，覆盖口径由出口位图给出。

`propagation` 依照导出的定义使用边区分唯一来源、多源和未定位，调用处只追到可见边界。谓词样例截断时剩余计数不分配规则。`unobserved_rules` 只说明本批未观察到规则产出。

## 3. 逐层独立验收

```bash
python3 -B "$T/run_analysis_acceptance.py" --layer L1 --asset ADDQ
python3 -B "$T/run_analysis_acceptance.py" --layer L3
python3 -B "$T/run_analysis_acceptance.py" > "$OUT/acceptance.json"
```

在 `$T/testcases/analysis_acceptance/` 增加 JSON。每组含 `schema_version=1`、`layer`、`asset`、`cases`。每例含唯一 `id`、`category`、固定 `input` 和人工核对的 `expect`。补齐 positive、variant、negative、unknown 四类。禁止从当前引擎批量复制预期。

| 层 | 固定输入 | 核对内容 |
|---|---|---|
| L0 | 寄存器及预期存储单元 | 别名、向量宽度和未知单元 |
| L1 | 已分型操作数和待验证语义 | 完整副作用。内存加到寄存器时目的为读改写，纯写断言应拒绝 |
| L2 | 固定 L1 操作 | 只运行目标规则，逐项核对事实、参数与操作位置 |
| L3 | 操作、前置事实和所需控制流 | 不重跑前置规则。核对分支、访存先后、未知关系及缺证行为 |
| L4 | 静态站点、绑定证据与上下文 | 核对候选、适用性、绑定、待核原因和选择 |

预期命中、拒绝和未知分别计分，结论相同但证据错误也失败。预算耗尽不得记为正确未知。显式目标无用例或存在失败时返回非零。未标注资产或缺少类别时报告 `partial`，不得视为全量验收。

`independent_coverage` 按层对操作取并集。L1 计无缺口操作，L2、L3 计已证规则证据，区域分析单列，L4 计实际绑定或选定完整内核。层间可重叠。开发集用于归因，固定版本后才跑验证集。命中量和项目完成率不能代替标注正确性。
