# Go 源码迁移 Skill 演进优化步骤

对照目标流程架构与当前仓库（`tools/plan9-analyzer/` 与 `migration/source-migration/go-kunpeng-migration/`）最新状态，阶段一（P0）已于提交 `416ef91f` 完成落地，阶段二（步骤 2.0 至 2.4）也已落地，均通过外置自测回归。后续阶段三起按「归因差分矩阵、最小反例与鲲鹏多长度择优」展开，步骤 2.0 的非阻断基线度量已给出完整仓分布，不设交互审批卡点，全程保持外置自测同步回归。

## 1. 现状基线与核心差距

| 维度 | 当前仓库现状 | 目标架构要求 | 差距影响与关键文件 |
| :--- | :--- | :--- | :--- |
| 静态优化提示与常量解码 | **阶段一已完成（`416ef91f`）**：已落地 [readonly.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/readonly.go) 同文件静态（`name<>` 与当前包 `·name<>`）`<=64B` RODATA 表解码、[plan9_loop_opt.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_loop_opt.py) CFG 可达偏序角色/`LEAQ`/分支步长区间/共享变址展开，以及 [plan9_routes.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_routes.py) `refine_strategy` 消费 | 保持阶段一产出稳定；依据完整仓实证决定是否继续扩展 `>64B` 或非静态只读表支持 | 基本满足阶段 4 C/ACLE 合成所需结构简报；仅超大表与非静态表暂留在观察边界（[plan9_regions.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_regions.py)、[brief.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/brief.py)、[lift.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/lift.py)、[plan9_match.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_match.py)） |
| 阶段 4 输入定位与无 C 兜底 | [asset_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py) 将 `go-pure-fallback` 仅记作参考线索；[brief.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/brief.py#L484-L497) 把 CPUID 同族 Go 对照拦在 `pure_go_fallback` 之外；`c2plan9-isa-synthesize` 缺少两阶段标量验证流与 `needs-human-signoff` 门禁阻断；`out-of-scope` 缺少 Skill 侧受控引导 | 并列建设通道 B 与通道 C：同包/同族 Go 基线经 `oracle_consistency` 核验后进入通道 B；无可用基线或分歧入口走通道 C `scalar.c` 对拍，缺预言机写入 `needs-human-signoff` 阻断 [state_manager.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) `gate`；为同包 `has-call` 与屏障/时钟原语提供受控降级 | 伪孤岛拉高通道 C 占比，真孤岛缺少对拍与阻断机制（[asset_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py)、[plan9_plan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py)、[preflight_scan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/preflight_scan.py)、[state_manager.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py)） |
| 差分验证与反例收敛 | 已有 `go_verify_gate.py`、`go_dual_build_diff.py` 与 `plan9_verify_entries.py`（`TIERS` 为 `scalar`/`neon`/`sve`）；但缺少按 `oracle_consistency` 生成矩阵、`failure_class` 分流反例，且 [state_manager.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py#L1795-L1805) 门禁一刀切拒绝退化或纯 Go 交付 | 输出带 `failure_class` 最小反例在 3 轮内分流修复；复用 `cutoff_applied` 支持短长分流；同步改造 `_apply_target_updates`、`_check_target_abba` 与最终验收以支持退化披露与三锁 `perf-justified-pure-go`，严禁生成后手改 `.s` | 越界误差缺少分流，退化场景与现有 SHA-256 溯源和门禁直接冲突（[go_verify_gate.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_verify_gate.py)、[plan9_verify_entries.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_verify_entries.py)、[state_manager.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py)） |
| 三库匹配与资产体系 | `atoms/primitives/` 共 219 函数仅 33 个有 `analysis_binding`（其中 20 个 `managed-region`）；[plan9_plan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py#L1872-L1883) 对无绑定原语仍会触发 `override` 约束；`operators/` 272 个；`optimizations/` 含 205 整核（88 无 `applicability`）等 | `managed-region` 保留受控生成，普通积木原语与 `advisory-inline` 按 `#include` 自由调用且免除 AST 调用检查与 `override` 要求；优化库分 Tier-A 与 Tier-B，按真实语料统计动态晋升 | 无约束核产生 `insufficient` 噪声，普通积木原语存在无谓计划声明摩擦（[asset_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py)、[plan9_plan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py)、[go-kunpeng-asset-harvester](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/go-kunpeng-asset-harvester)） |
| 跨包前提与大图预算 | [repo_callers.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/repo_callers.go) 仅认仓库根单 `go.mod`；`go_preconditions` 仅字符交集；[plan9_patterns.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_patterns.py) 单函数共享 250000 固定预算 | 支持 `go.work`/子模块、调用点条件归一化与单跳包装传递，以及按区域优先分片预算调度 | 多模块仓漏采跨包调用、大函数触发 `budget-exhausted` 丢失核心事实（[repo_callers.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/repo_callers.go)、[plan9_patterns.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_patterns.py)） |

```mermaid
flowchart LR
    P0A["阶段一 P0 (已完成 416ef91f): 静态缺陷修复与 DATA 表解码接入"] --> P2_0["步骤 2.0 (非阻断度量): c_seed_route 主口径加 roles/reason 二次拆桶"]
    P0A --> P0B["阶段二 P0 (并行双主线): 通道 B 同族 Go 扩编加通道 C 两阶段与门禁阻断"]
    P2_0 --> P1B["阶段四 P1: 三库分层瘦身、原语简化与语料晋升"]
    P0B --> P1A["阶段三 P1: 归因反例矩阵、三档多长度择优与 state_manager 门禁改造"]
    P0B --> P1B
    P1A --> P2["阶段五 P2: 多模块、前提归一化、预算分片与文档同步"]
    P1B --> P2
```

## 2. 阶段一（P0，优化项 b，已完成，提交 `416ef91f`）：补齐静态引擎直接缺口并接通下游消费

本阶段聚焦最小改动收益最高的静态精度问题，实际落地并已合入提交 `416ef91f`，未重构三库目录。

### 步骤 1.1（已完成）：修复 `plan9_loop_opt.py` 算法与结构判定缺陷
1. 地址步进识别修复：在 [plan9_loop_opt.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_loop_opt.py) 的 `_constant_gpr_step` 中改匹配静态 IR 实际产出的 `"address"`，仅在无 `index`、基址等于目标寄存器且带非零整数 `offset` 时提取指针步长。
2. 控制流偏序循环角色判定：物理靠前且由入口短跳直达的尾部循环，其入口 BFS 距离可能小于向量主循环，因此新增 `_execution_order` 与 `_scalar_role`，按 CFG 可达严格偏序拓扑排序（A 可达 B 且 B 不可达 A 时 A 前置；入口距离与块号仅作平局项），准确识别 `align-prolog` 与 `scalar-tail`。
3. 共享变址展开与分支步长区间：`_unroll_hints` 按 `(mode, base, index, scale, width_bytes)` 统计带变址连续偏移展开倍数；`_memory_strides` 新增 `_per_iteration_steps` 与 `min`/`max` 提取互斥同向多分支下界 `step_bytes` 及 `step_range` 区间（支持三分支及以上）。

### 步骤 1.2（已完成）：提取并解码 `DATA`/`GLOBL` 只读常量表进结构化视图
1. 在 [readonly.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/readonly.go) 复用 `fileStaticTables` 与 `attachStaticTables`，扩展同时支持同文件 `bare` 符号 `name<>` 与当前包 `package` 前缀符号 `·name<>` 的静态 `RODATA` 常量表提取（当前设置 `<=64B` 上限）。
2. 在 [plan9_regions.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_regions.py) 新增 `data_tables(fn, data_reads)`，按 `symbol.static is True` 精确关联读站点并生成整除表长的 `u8`/`u16`/`u32`/`u64` 小端视图。
3. 进程内重放与渲染接入：由于 `plan9_match.build_briefs` 以 `path=None` 构造且不执行 `Report.write()`，改为在 [analysis_report.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/analysis_report.py)（导出）与 [brief.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/brief.py) 的 `build_single_brief`（摘要行）挂载 `data_tables`；在 [lift.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/lift.py) 输出 `data-table` 表头摘要与带越界校验（`0 <= start`、`width > 0`、`start + width <= size`）的加载旁注。

### 步骤 1.3（已完成）：接通 `plan9_routes.py` 对 `optimization` 与 `data_tables` 的消费
1. 在 [plan9_routes.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_routes.py) 新增 `vector_evidence`、`_simd_tiers`、`refine_strategy`、`_render_optimization` 与 `_render_data_tables`，并在 [plan9_match.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_match.py) 的 `build_briefs` 与 `match` 两条路径上幂等调用 `refine_strategy`。
2. 当源端向量主循环宽度 `>=128b` 时自动升级策略为 `direct-simd-port`，源端主循环 `>=256b` 时候选档位按 `sve > neon` 排序（其余按 `neon > sve`）；`migration-briefs.md` 对无习语命中但策略已升级的函数同样输出 `SIMD Profile` 行、结构优化摘要与只读常量表。

### 阶段一验收与已落地测试（含边界备注）
- `go vet`（`tools/plan9-analyzer/src/plan9-cfg`）零告警、[plan9_analyzer.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/plan9_analyzer.py) `audit graph` 0 errors/0 warnings；注：`test_routes.py` 实测 `preflight_scan` 路线阻塞，本阶段实际通过以下三组对应外置自测验证：
  - [test_loop_opt_leaq_cfg_indexed.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools-test/plan9-analyzer-selftest/test_loop_opt_leaq_cfg_indexed.py)
  - [test_data_tables_view.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools-test/plan9-analyzer-selftest/test_data_tables_view.py)
  - [test_plan9_optimization_brief.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_plan9_optimization_brief.py)
- 已知保留边界：[readonly.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/readonly.go) 当前限制单表 `<=64B` 且仅收文件内 `static`（`<>`）声明。步骤 2.0 的抽样见第 3 节：未解码的静态读取 211 处，是否放宽留待步骤 5.3 决策。

## 3. 阶段二（P0，优化项 a，已完成）：基线度量、通道 B 扩编与通道 C 两阶段并行落地

本阶段已落地并通过外置自测回归。扩展后的通道 B 与强化后的通道 C 并行建设，非阻断度量同步给出完整仓基线分布。静态工具 `tools/plan9-analyzer` 未改动：其全部源码计入 `engine_sha256`，改动会让现存语料分析结果过期，所以定级、降级与门禁全部落在 Skill 侧，x86 原语分类复用分析器加载的 ISA 资产。

### 步骤 2.0（已完成，非阻断基线度量）：复用 `c_seed_route` 与二次拆桶统计
1. 新增外置自测工具 [report_channel_baseline.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration-test/go-kunpeng-migration-selftest/report_channel_baseline.py)：只读语料运行目录，用当前 Skill 的 `asset_registry.match_function` 逐行重算 `c_seed_route`、通道、一致性准入与范围外降级，不另写判定规则。按（源文件内容摘要, 符号）去重，vendored 副本只计一次。
2. 项目定位用内容证据：以分析索引记录的汇编与 Go 源文件摘要对照 `projects.csv` 列出的仓库。被评测框架判为 error 的行没有回填编号，编号也不连续，不能按行号对应。
3. 输出[三通道基线度量报告](file:///home/ashes/Workspace/kunpeng-devkit_dev/doc/source-migration/go-kunpeng-migration/Go源码迁移Skill三通道基线度量报告.md)。145 个项目、3202 条函数行、去重后 2489 个目标，可实施目标 1111 个：通道 A 112（10.1%）、通道 B 77（6.9%，全部来自同族参考）、通道 C 922（83.0%）。通道 B 与 C 按参考构成：同族参考准入通过 77 个、判为语义分歧 72 个、只有续写等非同族参考 185 个、没有任何参考 665 个。
4. 范围外起因：`no-go-declaration` 335、`exported-no-repo-caller` 242、`has-call` 204、`incomplete-go-frame` 137、`no-repo-go-caller` 96、`hw-probe` 91、`x86-system-primitive` 81、`function-value-only` 15。按降级路径：架构不兼容 161（阻断）、先迁叶函数或内联 178、平台原语映射 14、CPU 探测留在 Go 79、准入过滤 769。
5. 附加抽样：同族参考 199 行里写回核对 `match` 150、`mismatch` 40、`unknown` 9；通道 C 候选不超过 200 条指令的 705 个；1193 个通道 C 函数读取静态符号但未解码出表 211 处，是步骤 5.3 表扩容规模的上界。

### 步骤 2.1（已完成）：同族 Go 参考一致性准入与上下文包
1. [asset_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py) 新增 `oracle_consistency`：静态核对签名、经参数的写回与调用守卫，任一项分歧判 `semantic-mismatch`，参考降级为阅读线索，入口转通道 C。签名核对区分参数个数不同（分歧）与仅间接层或方法接收者不同（`adapter`，差分时按位置适配）；写回按参数位置比较，参数名可以不同；调用守卫拆出依赖数据的 `domain-restricted` 与消费入口结果的 `continuation`。
2. 写回核对由新模块 [go_param_effects.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_param_effects.py) 扫描 Go 函数体得出，结果作为事实存入摘要行的 `reference_effects`。进程内匹配、文件流水线与 `asset_registry.py match --brief-json` 读同一份事实，结论一致。
3. `_select_c_seed_route` 改为公开的 `select_c_seed_route`，新增 `go-family-reference` 路线；`match_function` 输出 `channel`、`oracle_consistency` 与 `degradation`。探针定级经 `plan9_match.py --oracle-probes` 接入，以 `function_id` 为键。静态分级只决定差分采用的比较方式，不证明等价。
4. 新增 [plan9_context.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_context.py)：为包内通道 B 入口写 `build/csrc/<包>/<入口>.context.json`，合并五类材料。读法见 [plan9-channels.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-channels.md)。
5. 边界：QEMU 探针的执行器属于阶段三步骤 3.1 与 3.2，本阶段只定回执契约与接入点。已定位基线与上游 C 在语料上仍为 0，[旧口径实测报告](file:///home/ashes/Workspace/kunpeng-devkit_dev/doc/source-migration/go-kunpeng-migration/Go源码迁移Skill三通道覆盖实测报告.md) 指出的两个回归（审计一致性、上游 C 注入）不在本阶段范围。

### 步骤 2.2（已完成）：通道 C 两阶段字段与 `needs-human-signoff` 门禁阻断
1. 计划条目可声明 `scalar_oracle`（`scalar_oracle_src`、`oracle_mode`、`verification_status`、`oracle_receipt`），`scalar_verified` 与 `review_required` 由状态推出。[plan9_plan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py) 只校验声明的一致性：`verified` 须附通过的回执且覆盖来源，`signed-off` 须有状态文件里的人工签收；`pending` 与 `needs-human-signoff` 可如实声明，计划照常物化。结论写入 `materialize.json` 的 `scalar_oracles`。
2. [state_manager.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) 的 `entry` 新增 `--scalar-oracle-src`、`--oracle-mode`、`--verification-status`、`--oracle-receipt`；按源符号登记为完成的通道 C 入口按物化记录补录，没有放行记录时拒绝登记。
3. 新增 `state_manager.py signoff`：只对等待签收的入口生效，须在环境设置 `KUNPENG_MIGRATION_HUMAN_SIGNOFF=1`，模型不得代签。
4. `gate` 新增 `_check_scalar_oracles`：`review_required` 且 `verification_status == "needs-human-signoff"` 的入口一律阻断；`verified` 复核回执仍通过且覆盖该入口，`signed-off` 复核状态文件里的签收。
5. 放行规则只维护一份（`script_common.oracle_record_problem`），计划校验、登记与门禁各自读取最新证据。字段、命令与拒绝项见 [plan9-scalar.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-scalar.md)。
6. 边界：`scalar_oracle` 是可选声明。通道 C 入口完全不声明时，物化照常通过，门禁没有依据拦截；是否改为强制声明，留待阶段三探针执行器落地后决定，届时已有工具能产出回执。

### 步骤 2.3（已完成）：`plan9-analyzer` 范围外入口的 Skill 侧受控降级
1. `asset_registry.scope_degradation` 为 `out-of-scope` 与 `hw-probe` 行给出 `degradation`，五条路径：`leaf-first-or-inline`、`platform-primitive-map`（索引 `atoms/isa-mapping.csv` 的行，子项排在父项之前）、`arch-incompatible`（阻断）、`cpu-probe-in-go`、`admission-review`。
2. 特权指令先于范围原因判定：分析器只报第一个范围原因，带 `SYSCALL` 的桩函数可能先被记为 `has-call` 或 `no-go-declaration`。屏障助记符取自 ISA 资产的 `families`，不另抄指令表。
3. 简报为范围外入口输出 `Controlled degradation` 行；同族变体的归组规则并入 [isa-tier-dispatch.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/isa-tier-dispatch.md)。四份既有参考文档都贴近 6 KB 上限，新增说明放进两篇新文档，原文件只留指针。

### 步骤 2.4（已完成）：阶段 1 增加可选 `qemu-x86_64` 只读环境探测
1. `preflight_scan.probe_qemu_x86_64` 只执行 `--version` 与 `-cpu help`，记录路径、版本与 `max` 型号是否可用，状态为 `available`、`limited` 或 `absent`，写入 `host.tools.qemu_x86_64`、阶段 1 环境报告与摘要行。
2. [tool_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/tool_registry.py) 新增 `qemu_x86_64` 键，登记路径失效时列入缺失项。未安装不产生待确认项，不阻塞主流程。

### 阶段二验收与已落地测试（含边界备注）
- `tools/plan9-analyzer` 未改动，`engine_sha256` 保持 `38eb4ce752f4`，现存语料分析结果继续有效。
- 新增外置自测 [test_stage2_channels.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_stage2_channels.py) 共 48 条。真实提取覆盖同族参考进入通道 B、`semantic-mismatch` 转派通道 C、同包 CALL 的降级指引、探针记录覆盖分级、上下文包五类材料；纯函数用例覆盖 QEMU 三态探测、降级五条路径、Go 参数写回扫描、标量验证记录、人工签收与 `gate` 拦截、基线度量工具。
- 文档卫生检查通过：无断链、无孤儿文档，参考文档不超过 100 行与 6 KB。外置自测原先把 `qemu-x86_64` 列为过时工具引用，与本阶段设计冲突，已从过时列表移除。
- B1 回归的夹具随之调整：基线须与汇编入口写回同一个参数，否则按新规则判为语义分歧。
- 全量回归（最终代码，外置自测 `test_scripts` 全部脚本用例加 `test_assets`、`test_evals`）：2148 通过、36 失败、8 跳过（跳过的用例依赖本机没有的环境）。36 条失败与干净基线逐条一致，都是阶段二之前已有的：`test_analysis_vector_assets` 23、`test_analysis_hash_width` 6、`test_analysis_dot_assets` 3，`test_analysis_push_inputs`、`test_workflow_v9`、`test_zcode_a3`、`test_zcode_b1::test_full_kernel_is_its_own_reference` 各 1。干净基线另有 `test_import_and_cli` 1 条失败，登记新模块后转为通过。基线取自 `HEAD` 的独立工作树。
- 未验证范围：真实鲲鹏目标机；QEMU 探针的执行（属阶段三）；已定位基线与上游 C 注入两条路线在语料上为 0，没有得到真实数据的检验。

## 4. 阶段三（P1，优化项 c）：固化归因差分矩阵、最小反例与鲲鹏多长度择优

本阶段直接复用现有 [go_verify_gate.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_verify_gate.py)、[go_dual_build_diff.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_dual_build_diff.py) 与 [plan9_verify_entries.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_verify_entries.py)，封装确定性的验证与调优主循环。

### 步骤 3.1：基于分析证据与一致性分级的差分矩阵生成
扩展 [go_verify_gate.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_verify_gate.py)（或共模块驱动）：
1. 读取函数签名、`function.json["optimization"]` 与上下文包 `oracle_consistency`，提取 `alias_risks` 与 `go_preconditions.guaranteed`。
2. 确定性生成覆盖边界长度（`0, 1, 2, 3, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129, 255, 257, 4095, 4096`）、模 16/64 非对齐切片偏移、前向/后向/同址重叠用例及特殊极值输入矩阵；依据 `oracle_consistency` 选用逐位比对、ULP 容差对比或往返不变量对比。

### 步骤 3.2：纯鲲鹏三档预言机调度
1. 存在通过准入的纯 Go 基线：直接在鲲鹏本机通过双构建标签或同进程比对目标汇编与纯 Go 基线。
2. 无纯 Go（含 `semantic-mismatch` 降级）且 `preflight.json` 显示 `qemu-x86_64` 可用：交叉编译静态测试桩后以 `GOMAXPROCS=1 GODEBUG=asyncpreemptoff=1 qemu-x86_64 -cpu max` 导出黄金输入输出数据文件供鲲鹏原生回放比对；捕获 `SIGILL` 等模拟报错时自动降级第 3 档。
3. 无纯 Go 且无可用模拟器：运行仓内既有 `go test` 与不变式核对，写入 `oracle_mode: "pkg-tests-only"`、`review_required: true` 与 `verification_status: "needs-human-signoff"` 交由状态门禁拦截。

### 步骤 3.3：归因分流的结构化最小反例抽取与有界修复
1. 失败时收缩至最小失败用例并写入 JSON，包含 `entry`、`oracle_mode`、`failure_class`（`local_boundary_or_alias`、`compile_or_lowering`、`whole_semantic_mismatch`）、`case_kind`、`length`、`overlap`、`input_hex`、`expected_hex`、`actual_hex`、`first_diff_offset`、`attempt` 与 `max_attempts`（默认 3）。
2. 模型按 `failure_class` 分流修改：局部边界/重叠错误直接修补对应 C/ACLE 守卫或指针分支；编译或降低报错切换 ACLE 写法或降档至 `NEON`/`scalar` 而非乱改算法；首轮整段语义错位则立即中止向量层微调，退回通道 C 复查标量还原或基线一致性。总尝试超过 `max_attempts` 立即停机转人工。

### 步骤 3.4：三档多长度测速、分段分派与 `state_manager.py` 门禁同步改造
1. 延续 [plan9_verify_entries.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_verify_entries.py#L43) 现行 `TIERS = ("scalar", "neon", "sve")` 三档体系（暂不扩展 `sve2` 档位）；`quick-verify` 按短、中、长多长度采样在鲲鹏实测各档位与 `-tags noasmtest` 纯 Go 基线，输出几何平均速度与分段赢输边界。
2. 短慢长快场景直接复用 [state_manager.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py#L2118-L2122) 与 [L3176-L3178](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py#L3176-L3178) 既有的 `micro_regressions`、`cutoff_applied`、`exempt_reason` 字段在 Go 分派侧落地长度阈值切分。
3. 同步改造 [state_manager.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) 的三处阻塞门禁：
   - `_apply_target_updates`（[L1795-L1805](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py#L1795-L1805)）与最终目标验收（[L3179-L3183](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py#L3179-L3183)）：仅当 `delivery_policy == "perf-first"`、附有至少一份功能通过的 ARM64 汇编候选全区间退化 ABBA 回执且有显式确认记录时，方允许登记 `perf-justified-pure-go`。
   - `_check_target_abba`（[L2099-L2135](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py#L2099-L2135)）：严格汇编模式下保持 [L363-L371](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/state_manager.py#L363-L371) 的 `output.sha256` 校验不变，严禁生成后手改 `.s`；必须经 C/ACLE、编译参数或 `c2plan9.py` 重编调优并补交一轮重测回执后，方可将全区间退化由 `failures` 降为报告强制披露的 `warnings`。

### 阶段三验收方式与成功条件
- 编写合成缺陷测试覆盖 `failure_class` 三类分流与 3 轮上限拦截，确认精准产出最小反例 JSON 且不会死循环或错修层位。
- 构造缺失/`SIGILL` QEMU 桩测试，确认三档预言机均正常降级且无对照路径正确触发 `needs-human-signoff` 门禁阻断。
- 回归 [test_opt_verify.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_opt_verify.py) 与 [test_state_manager_gate.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_state_manager_gate.py)，验证阈值分派、严格模式调优后降级 `warnings`、无 ABBA 证据强填 `perf-justified-pure-go` 被拦截，以及篡改 `.s` 仍被 `output.sha256` 准确拒绝。

## 5. 阶段四（P1，优化项 d）：三库（原子库、算子库、算子优化库）分层瘦身与语料晋升

### 步骤 4.1：重定位原子库 `atoms/primitives/` 与兼容受控生成
1. 通过 [asset_registry.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py) 从 9 个头文件与元数据提取精简机器可读目录供通道 B/C 查阅；保留现有 20 个 `managed-region` 原语在 [plan9_plan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py#L2177-L2243) 中的证据绑定与 `/* @kp-call <region id> */` 受控注入。
2. 冻结为剩余未绑定原语扩写 `analysis_binding`；无 `analysis_binding` 的普通积木原语与 `advisory-inline` 在通道 B/C 中通过标准 `#include` 直接调用，免除 `plan.json` 逐项 `primitive` region 声明与 Clang AST 调用可达检验，同步修改 [plan9_plan.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py#L1872-L1883) 的 `check_overrides`，使其只对 `managed-region` 原语要求 `override`，同时继续把实际 `#include` 的非系统头文件 SHA-256 记入生成记录。

### 步骤 4.2：划分优化库 `optimizations/` 为 Tier-A 与 Tier-B
1. 在 `optimizations/kernels/*/meta.json`（及对应 `operators/*.json`）增设 `tier_role`（`"fast-path"` vs `"reference-only"`）：
   - Tier-A（规模不预设机械上限，由阶段 2.0 完整仓实证统计与真实项目复用数据共同确定）：仅保留具备可机检 `applicability`、独立正反验收样例与无缺陷实测记录的高频稳定核走通道 A 直出。
   - Tier-B（包括 88 个缺 `applicability` 整核、26 个缺 `applicability` 骨架及全部 63 份 `playbooks`）：退出自动打分与 `insufficient` 噪声报告，改为依据领域标签、指令信号与魔数常量 Top-K 召回给通道 B/C 参考。

### 步骤 4.3：算子库 `operators/` 瘦身与语料驱动晋升协议
1. 在 [go-kunpeng-asset-harvester](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/go-kunpeng-asset-harvester) 与 `asset_registry.py validate --strict` 中明确治理规则：禁止为偶发长尾函数编写刚性 `plan9_whole.py` 模板与无可用约束的 `operators/*.json` 壳文件。
2. 依据真实语料统计与通道 B/C 线上表现设定四项晋升标准：多仓真实复用频次达标（由语料统计标定而非固定常数）；线上合成历史返工率、编译失败率或性能波动偏高从而具备明显固化收益；Go 签名及副作用契约稳定且能编写不依赖函数名的 L2/L3 `applicability` 与正反验收样例；维护开销可控且鲲鹏实机对比通用 C 合成与纯 Go 具稳定加速。

### 阶段四验收方式与成功条件
- 运行 `python3 -B migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py validate --strict` 与 `plan9_target_graph.py` 全量通过。
- 回归 [test_analysis_acceptance.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration-test/go-kunpeng-migration-selftest/testcases/test_scripts/test_analysis_acceptance.py) 与全部相关分析测试，确认 Tier-A 正常直出，Tier-B 可按领域稳定召回且不再输出未绑定噪声。

## 6. 阶段五（P2，优化项 e）：跨仓扩展、大图预算、条件表扩容与文档同步

### 步骤 5.1：Go 前置条件归一化与多模块仓调用采集
1. 在 [plan9_loop_opt.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_loop_opt.py) 的 `_go_preconditions` 对常见整型守卫做等价归一化（如 `len(s) > N` 化为 `len(s) >= N+1`），并支持跨 1 跳同包薄包装函数继承守卫条件。
2. 扩展 [repo_callers.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/repo_callers.go) 支持 `go.work` 工作区与嵌套子模块 `go.mod`，补全多模块仓跨包调用识别。

### 步骤 5.2：大型函数 L2/L3 查询预算分片调度
调整 [plan9_patterns.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9_patterns.py) 的预算机制：把单一 250000 步全局预算拆为按自然循环与块优先级分组的子预算配额，避免展开规模超过两千行的函数在局部耗尽预算而丢失主循环与尾部事实。

### 步骤 5.3：按实证驱动扩展只读表边界与长尾 ISA 规则
1. 若步骤 2.0 实证显示 `>64B` 或跨函数非静态只读 `DATA`/`GLOBL` 表占比较高且未提前在阶段二扩展，在本步扩展 [readonly.go](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/src/plan9-cfg/readonly.go) 覆盖范围并为大表配置截断摘要策略以控制 JSON 体积。
2. 坚持在 `tools/plan9-analyzer/assets/plan9-analysis/instructions/amd64.json` 按真实项目出现频度增补 EVEX 写掩码与广播修饰资产规则，禁止在 Python 代码中新增单助记符特判分支。

### 步骤 5.4：主 Skill 文档同步与全量回归
1. 待步骤二至五代码全部落地后，同步修订 [SKILL.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/SKILL.md)（重点协调第 3 条原则与分段阈值分派、性能优先模式及 `needs-human-signoff` 规则）、[source-migration-scan/SKILL.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/source-migration-scan/SKILL.md) 与 [plan9-operator-workflow.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-operator-workflow.md)，清理被新架构替代的冗余规则与 0 引用孤儿文件。
2. 运行 `tools-test/plan9-analyzer-selftest/` 与 `migration/source-migration-test/` 全量回归，并在真实鲲鹏环境做阶段 1 至阶段 6 端到端核验。

## 7. 实施排期与验收总表

| 阶段 | 优先级 | 核心产出与改动位置 | 依赖前置 | 关键验收标准 |
| :--- | :--- | :--- | :--- | :--- |
| 阶段一 | P0（已完成） | `416ef91f`：`plan9_loop_opt.py` 修复、静态 `<=64B` `DATA` 解码（`readonly.go`/`brief.py`/`lift.py`/`plan9_regions.py`）、`plan9_routes.py` `refine_strategy` | 无 | `go vet` 零告警；`audit graph` 零错误；`test_loop_opt_leaq_cfg_indexed.py`、`test_data_tables_view.py` 与 `test_plan9_optimization_brief.py` 通过 |
| 阶段 2.0 | P0（已完成，非阻断） | `report_channel_baseline.py` 复用 `c_seed_route` 主口径，按参考构成与 `scope_reason` 二次拆桶，输出[三通道基线度量报告](file:///home/ashes/Workspace/kunpeng-devkit_dev/doc/source-migration/go-kunpeng-migration/Go源码迁移Skill三通道基线度量报告.md) | 阶段一 | 1111 个可实施目标：A 10.1%、B 6.9%、C 83.0%；用于校准阶段四 Tier-A 与阶段五表扩容需求 |
| 阶段二 | P0（已完成） | `oracle_consistency` 准入与 `go-family-reference`、`plan9_context.py` 上下文包、`scalar_oracle` 记录与 `signoff` 命令、`gate` 阻断、受控降级、QEMU 探测 | 阶段一 | 同入口与同族 Go 准确分级；`state_manager.py gate` 拦截未签收；`test_stage2_channels.py`、`test_analysis_export.py`、`test_plan9_for_plan.py`、`test_plan9_optimization_brief.py` 与 `test_state_manager_gate.py` 通过 |
| 阶段三 | P1 | 归因最小反例分流、三档多长度测速与 `state_manager.py`（`_apply_target_updates`/`_check_target_abba`/最终验收）同步改造 | 阶段二 | `failure_class` 分流与 3 轮拦截正常；`SIGILL` 降级正常；`perf-justified-pure-go` 三锁与 `output.sha256` 校验在 `test_opt_verify.py` 及 `test_state_manager_gate.py` 通过 |
| 阶段四 | P1 | `managed-region` 与普通积木原语分层解耦、`optimizations` 分 Tier-A/Tier-B、基于真实语料的晋升规则 | 阶段 2.0、阶段二 | `asset_registry.py validate --strict`、`test_plan9_for_plan.py` 与 `test_analysis_acceptance.py` 全通过 |
| 阶段五 | P2 | `repo_callers.go` 多模块支持、前置条件归一化、预算分片、按需只读表扩展与主 Skill 文档全量同步 | 阶段二至四 | 全量 `plan9-analyzer-selftest` 与 `migration/source-migration-test` 通过且 `SKILL.md` 无规则冲突 |
