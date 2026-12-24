# Go 源码迁移 Skill 演进优化步骤

> 已归档，仅供追查历史。状态和替代文档见[归档索引](README.md)。

对照目标流程架构与当前仓库（`migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/` 与 `migration/source-migration/go-kunpeng-migration/`）最新状态，五个阶段与随后的收口修补都已落地，均通过外置自测回归。阶段一于提交 `416ef91f`，阶段二 `056ea723`，阶段三 `c8c3440f`，阶段四 `05596786`，阶段五 `6e860a95`；收口修补 WP1 至 WP4 见第 8 节。本文只保留步骤、约束与结论。各阶段的实测数字、回归明细与决策依据见[五阶段交付](zcode/演进优化五阶段交付-20261223.md)与[收口修补交付](zcode/演进优化五阶段收口修补交付-20261223.md)，三通道占比以[基线度量报告](../reports/Go源码迁移Skill三通道基线度量报告.md)为准。全程不设交互审批卡点，每一步都同步外置自测回归。

## 1. 现状基线与核心差距

五个阶段启动时的差距与落地结果如下。关键文件在各阶段的步骤里给出链接。

| 维度 | 启动时的差距 | 落地结果 |
| :--- | :--- | :--- |
| 静态优化提示与常量解码 | 地址步进与循环角色误判，只读常量表没有解码，`plan9_routes.py` 拿不到循环结构摘要 | **阶段一已完成**：修正步进识别，按控制流可达偏序判定循环角色，统计展开倍数与步长区间；解码同文件不超过 64 字节的静态只读表；源端向量主循环不小于 128 位时策略升级为 `direct-simd-port` |
| 阶段 4 输入定位与无 C 兜底 | Go 参考只记作线索，同族对照被拦在基线之外；`c2plan9-isa-synthesize` 没有两阶段标量验证与门禁；范围外入口没有受控引导 | **阶段二已完成**：`oracle_consistency` 准入与分级，通道 C 两阶段记录与 `needs-human-signoff` 阻断，范围外五条受控降级路径，可选的 `qemu-x86_64` 探测；**收口修补 WP2、WP3 接续**：通道 C 记录改为强制，跨构建孪生经准入进入通道 B |
| 差分验证与反例收敛 | 差分失败没有归因分流，退化场景与生成记录的溯源校验冲突 | **阶段三已完成**：`go_diff_matrix.py` 生成矩阵，`go_oracle.py` 三档预言机输出带 `failure_class` 的最小反例并在 3 次尝试内分流，`quick-verify` 给出 `cutoff`，`gate` 支持调优重测后的退化披露与三把锁的 `perf-justified-pure-go` |
| 三库匹配与资产体系 | 无约束核产生 `insufficient` 噪声，普通积木原语有无谓的计划声明摩擦 | **阶段四已完成**：算子按 `tier_role` 分直出层与参考层，参考层只召回不打分；原语分受管、可选内联与普通积木，只有受管原语要求 `override`；`validate --strict` 拒绝壳算子、分层漂移与未入锁的契约；收割工具按三项证据入库 |
| 跨包前提与大图预算 | 调用方守卫写法不一，同包薄包装遮住真实调用点，多模块仓算不出导入路径，大函数可能耗尽匹配预算 | **阶段五已完成**：守卫归一化后取交集，薄包装跨一跳，`go.work` 与嵌套模块，主预算耗尽后的尾段调度；只读表与 EVEX 规则实测后不扩 |

## 2. 阶段一（P0，优化项 b，已完成，提交 `416ef91f`）：补齐静态引擎直接缺口并接通下游消费

本阶段聚焦最小改动收益最高的静态精度问题，实际落地并已合入提交 `416ef91f`，未重构三库目录。

### 步骤 1.1（已完成）：修复 `plan9_loop_opt.py` 算法与结构判定缺陷
1. 地址步进识别修复：在 [plan9_loop_opt.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_loop_opt.py) 的 `_constant_gpr_step` 中改匹配静态 IR 实际产出的 `"address"`，仅在无 `index`、基址等于目标寄存器且带非零整数 `offset` 时提取指针步长。
2. 控制流偏序循环角色判定：物理靠前且由入口短跳直达的尾部循环，其入口 BFS 距离可能小于向量主循环，因此新增 `_execution_order` 与 `_scalar_role`，按 CFG 可达严格偏序拓扑排序（A 可达 B 且 B 不可达 A 时 A 前置；入口距离与块号仅作平局项），准确识别 `align-prolog` 与 `scalar-tail`。
3. 共享变址展开与分支步长区间：`_unroll_hints` 按 `(mode, base, index, scale, width_bytes)` 统计带变址连续偏移展开倍数；`_memory_strides` 新增 `_per_iteration_steps` 与 `min`/`max` 提取互斥同向多分支下界 `step_bytes` 及 `step_range` 区间（支持三分支及以上）。

### 步骤 1.2（已完成）：提取并解码 `DATA`/`GLOBL` 只读常量表进结构化视图
1. 在 [readonly.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/readonly.go) 复用 `fileStaticTables` 与 `attachStaticTables`，扩展同时支持同文件 `bare` 符号 `name<>` 与当前包 `package` 前缀符号 `·name<>` 的静态 `RODATA` 常量表提取（当前设置 `<=64B` 上限）。
2. 在 [plan9_regions.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_regions.py) 新增 `data_tables(fn, data_reads)`，按 `symbol.static is True` 精确关联读站点并生成整除表长的 `u8`/`u16`/`u32`/`u64` 小端视图。
3. 进程内重放与渲染接入：由于 `plan9_match.build_briefs` 以 `path=None` 构造且不执行 `Report.write()`，改为在 [analysis_report.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/analysis_report.py)（导出）与 [brief.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/brief.py) 的 `build_single_brief`（摘要行）挂载 `data_tables`；在 [lift.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/lift.py) 输出 `data-table` 表头摘要与带越界校验（`0 <= start`、`width > 0`、`start + width <= size`）的加载旁注。

### 步骤 1.3（已完成）：接通 `plan9_routes.py` 对 `optimization` 与 `data_tables` 的消费
1. 在 [plan9_routes.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_routes.py) 新增 `vector_evidence`、`_simd_tiers`、`refine_strategy`、`_render_optimization` 与 `_render_data_tables`，并在 [plan9_match.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_match.py) 的 `build_briefs` 与 `match` 两条路径上幂等调用 `refine_strategy`。
2. 当源端向量主循环宽度 `>=128b` 时自动升级策略为 `direct-simd-port`，源端主循环 `>=256b` 时候选档位按 `sve > neon` 排序（其余按 `neon > sve`）；`migration-briefs.md` 对无习语命中但策略已升级的函数同样输出 `SIMD Profile` 行、结构优化摘要与只读常量表。

### 阶段一验收与已落地测试
- `go vet`（`migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/src/plan9-cfg`）零告警，`plan9_analyzer.py audit graph` 零错误零警告。外置自测 `test_loop_opt_leaq_cfg_indexed.py`、`test_data_tables_view.py` 与 `test_plan9_optimization_brief.py` 通过。
- 已知边界：只读表解码限单表不超过 64 字节且只收文件内 `static` 声明。是否放宽由步骤 5.3 按语料实测决定，结论是不扩。

## 3. 阶段二（P0，优化项 a，已完成）：基线度量、通道 B 扩编与通道 C 两阶段并行落地

本阶段已落地并通过外置自测回归。扩展后的通道 B 与强化后的通道 C 并行建设，非阻断度量同步给出完整仓基线分布。静态工具 `migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis` 未改动：其全部源码计入 `engine_sha256`，改动会让现存语料分析结果过期，所以定级、降级与门禁全部落在 Skill 侧，x86 原语分类复用分析器加载的 ISA 资产。

### 步骤 2.0（已完成，非阻断基线度量）：复用 `c_seed_route` 与二次拆桶统计
1. 新增外置自测工具 report_channel_baseline.py：只读语料运行目录，用当前 Skill 的 `asset_registry.match_function` 逐行重算 `c_seed_route`、通道、一致性准入与范围外降级，不另写判定规则。按（源文件内容摘要, 符号）去重，vendored 副本只计一次。
2. 项目定位用内容证据：以分析索引记录的汇编与 Go 源文件摘要对照 `projects.csv` 列出的仓库。被评测框架判为 error 的行没有回填编号，编号也不连续，不能按行号对应。
3. 输出[三通道基线度量报告](../reports/Go源码迁移Skill三通道基线度量报告.md)，它是三通道占比的唯一权威基线。145 个项目、去重后 2489 个目标，可实施目标 1111 个：通道 A 112（10.1%）、通道 B 291（26.2%）、通道 C 708（63.7%）。通道 B 里跨构建孪生 224 个、同族参考 67 个；跨构建孪生由收口修补 WP3 接入，接入前通道 B 为 77 个（6.9%）。范围外起因、降级路径与附加抽样见该报告。

### 步骤 2.1（已完成）：同族 Go 参考一致性准入与上下文包
1. [asset_registry.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py) 新增 `oracle_consistency`：静态核对签名、经参数的写回与调用守卫，任一项分歧判 `semantic-mismatch`，参考降级为阅读线索，入口转通道 C。签名核对区分参数个数不同（分歧）与仅间接层或方法接收者不同（`adapter`，差分时按位置适配）；写回按参数位置比较，参数名可以不同；调用守卫拆出依赖数据的 `domain-restricted` 与消费入口结果的 `continuation`。
2. 写回核对由新模块 [go_param_effects.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/go_param_effects.py) 扫描 Go 函数体得出，结果作为事实存入摘要行的 `reference_effects`。进程内匹配、文件流水线与 `asset_registry.py match --brief-json` 读同一份事实，结论一致。
3. `_select_c_seed_route` 改为公开的 `select_c_seed_route`，新增 `go-family-reference` 路线；`match_function` 输出 `channel`、`oracle_consistency` 与 `degradation`。探针定级经 `plan9_match.py --oracle-probes` 接入，以 `function_id` 为键。静态分级只决定差分采用的比较方式，不证明等价。
4. 新增 [plan9_context.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_context.py)：为包内通道 B 入口写 `build/csrc/<包>/<入口>.context.json`，合并五类材料。读法见 [plan9-channels.md](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-channels.md)。
5. 边界：QEMU 探针的执行器属于阶段三步骤 3.1 与 3.2，本阶段只定回执契约与接入点。已定位基线与上游 C 在语料上为 0：上游 C 的 0 已在收口修补 WP3 查明是冻结语料快照不含 `.c` 文件，检测链路没有缺陷；已定位基线在语料上仍为 0。

### 步骤 2.2（已完成）：通道 C 两阶段字段与 `needs-human-signoff` 门禁阻断
1. 计划条目可声明 `scalar_oracle`（`scalar_oracle_src`、`oracle_mode`、`verification_status`、`oracle_receipt`），`scalar_verified` 与 `review_required` 由状态推出。[plan9_plan.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py) 只校验声明的一致性：`verified` 须附通过的回执且覆盖来源，`signed-off` 须有状态文件里的人工签收；`pending` 与 `needs-human-signoff` 可如实声明，计划照常物化。结论写入 `materialize.json` 的 `scalar_oracles`。
2. [state_manager.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) 的 `entry` 新增 `--scalar-oracle-src`、`--oracle-mode`、`--verification-status`、`--oracle-receipt`；按源符号登记为完成的通道 C 入口按物化记录补录，没有放行记录时拒绝登记。
3. 新增 `state_manager.py signoff`：只对等待签收的入口生效，须在环境设置 `KUNPENG_MIGRATION_HUMAN_SIGNOFF=1`，模型不得代签。
4. `gate` 新增 `_check_scalar_oracles`：`review_required` 且 `verification_status == "needs-human-signoff"` 的入口一律阻断；`verified` 复核回执仍通过且覆盖该入口，`signed-off` 复核状态文件里的签收。
5. 放行规则只维护一份（`script_common.oracle_record_problem`），计划校验、登记与门禁各自读取最新证据。字段、命令与拒绝项见 [plan9-scalar.md](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-scalar.md)。
6. 边界：本阶段 `scalar_oracle` 是可选声明，通道 C 入口完全不声明时门禁没有依据拦截。收口修补 WP2 已改为强制：物化记录固定每个入口是否属于通道 C，登记为完成缺记录即拒绝，门禁核对所有交付了汇编的通道 C 入口。

### 步骤 2.3（已完成）：`plan9-analyzer` 范围外入口的 Skill 侧受控降级
1. `asset_registry.scope_degradation` 为 `out-of-scope` 与 `hw-probe` 行给出 `degradation`，五条路径：`leaf-first-or-inline`、`platform-primitive-map`（索引 `atoms/isa-mapping.csv` 的行，子项排在父项之前）、`arch-incompatible`（阻断）、`cpu-probe-in-go`、`admission-review`。
2. 特权指令先于范围原因判定：分析器只报第一个范围原因，带 `SYSCALL` 的桩函数可能先被记为 `has-call` 或 `no-go-declaration`。屏障助记符取自 ISA 资产的 `families`，不另抄指令表。
3. 简报为范围外入口输出 `Controlled degradation` 行；同族变体的归组规则并入 [isa-tier-dispatch.md](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/isa-tier-dispatch.md)。四份既有参考文档都贴近 6 KB 上限，新增说明放进两篇新文档，原文件只留指针。

### 步骤 2.4（已完成）：阶段 1 增加可选 `qemu-x86_64` 只读环境探测
1. `preflight_scan.probe_qemu_x86_64` 只执行 `--version` 与 `-cpu help`，记录路径、版本与 `max` 型号是否可用，状态为 `available`、`limited` 或 `absent`，写入 `host.tools.qemu_x86_64`、阶段 1 环境报告与摘要行。
2. [tool_registry.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/tool_registry.py) 新增 `qemu_x86_64` 键，登记路径失效时列入缺失项。未安装不产生待确认项，不阻塞主流程。

### 阶段二验收与已落地测试
- `migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis` 未改动，`engine_sha256` 保持 `38eb4ce752f4`，现存语料分析结果继续有效。
- 新增外置自测 `test_stage2_channels.py`：真实提取覆盖同族参考进入通道 B、`semantic-mismatch` 转派通道 C、同包 CALL 的降级指引、探针记录覆盖分级、上下文包五类材料；纯函数用例覆盖 QEMU 三态探测、降级五条路径、Go 参数写回扫描、标量验证记录、人工签收与 `gate` 拦截、基线度量工具。
- 文档卫生检查通过。B1 回归的夹具随之调整：基线须与汇编入口写回同一个参数，否则按新规则判为语义分歧。
- 回归的失败项与干净基线逐条一致，明细见[五阶段交付](zcode/演进优化五阶段交付-20261223.md)。

## 4. 阶段三（P1，优化项 c，已完成）：固化归因差分矩阵、最小反例与鲲鹏多长度择优

本阶段已落地。差分复用现有 `go_verify_gate.py` 的保护页长度表与进程执行，测速与门禁复用 `plan9_verify_entries.py` 与 `state_manager.py`，新增两个脚本和一份按签名生成的差分驱动模板。`migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis` 仍未改动，`engine_sha256` 不变。

### 步骤 3.1（已完成）：基于分析证据与一致性分级的差分矩阵生成
1. 新增 [go_diff_matrix.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/go_diff_matrix.py)：读取入口的 Go 签名、`function.json["optimization"]` 的 `alias_risks` 与 `go_preconditions.guaranteed`，以及上下文包的 `oracle_consistency`，确定性生成四类用例。边界长度直接复用 `go_verify_gate.GUARD_DEFAULT_LENGTHS`（与保护页测试同一张表），另加向量宽度前后格和一个 1000 的常规长度；非对齐用例的起始地址余数同时避开 16 与 64 字节；重叠用例按别名对生成前向、后向、同址三种视图，错开 1 个元素或一个向量；极值用例让整数与浮点极值集合逐位旋转。
2. 比对方式取一致性分级：`bit-exact` 逐位，`float-ulp` 按容差（默认 8），`round-trip` 须提供 `--invariant`。没有分级时沿用 `asset_registry.static_grade`，分级规则只维护一份。守卫只识别 `len(x) >= N`、`n <= len(x)` 一类：不满足的用例记为契约之外，只统计不判失败，其余守卫原样列出。签名含结构体、接口等无法生成的参数时拒绝生成，退回 `render-diff` 手写驱动。
3. 差分驱动 [oracle_test.go.tmpl](../../../../migration/source-migration/go-kunpeng-migration/assets/plan9-arm64/tests/oracle_test.go.tmpl) 按签名用反射生成输入与比对，不依赖泛型；切片末尾留 64 字节守卫区，越界写入表现为差异。同一份驱动支持同进程对拍、黄金导出、原生回放与不变式四种运行方式；每个用例执行前先把输入写进结果文件，进程崩溃时不丢崩溃用例的输入。

### 步骤 3.2（已完成）：纯鲲鹏三档预言机调度
1. 新增 [go_oracle.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/go_oracle.py) 的 `verify`。有通过准入的纯 Go 参考时走 `pure-go`（目标机同进程对拍）；否则预检显示装有 `qemu-x86_64` 时走 `qemu-golden`：以 `CGO_ENABLED=0 GOARCH=amd64` 交叉编译测试桩，在 `GOMAXPROCS=1 GODEBUG=asyncpreemptoff=1 qemu-x86_64 -cpu max` 下导出黄金输入输出，再在目标机原生回放比对；都不可用走 `pkg-tests-only`，只跑仓内 `go test` 与不变式核对，回执记 `verification_status: needs-human-signoff`、`review_required: true`，由 `gate` 拦截到人工签收。
2. `SIGILL`、其他信号、超时和交叉编译失败自动降到下一档，原因写入回执的 `downgrades`。退出码 0 表示通过或只有包单测而等待签收，2 表示候选失败并已记录最小反例，3 表示尝试用尽停机。
3. 回执 `build/verify/oracle/<包>__<入口>.oracle.json` 满足阶段二的回执契约（预言机一致、`passed`、函数 ID 或符号加包），并记录受测候选文件的摘要；`state_manager.py` 登记与门禁在信息具备时核对摘要，别的候选跑出的回执不放行改过的汇编。
4. 边界：本机没有 `qemu-x86_64` 和鲲鹏。模拟器路径用替身脚本（直接原生执行来宾程序）验证了交叉编译、导出、回放与 `SIGILL` 降档；真实模拟下的黄金导出未验证。鲲鹏实机上的链路核验在收口修补 WP4.1 完成，见第 8 节。

### 步骤 3.3（已完成）：归因分流的结构化最小反例抽取与有界修复
1. 失败时在失败用例里收缩出最小的一个：同进程模式由驱动二分出最小失败长度，其次取无重叠、对齐、非极值的用例。最小反例写入 `build/verify/oracle/<包>__<入口>.counterexample.json`，含 `entry`、`oracle_mode`、`failure_class`、`case_kind`、`length`、`overlap`、`input_hex`、`expected_hex`、`actual_hex`、`first_diff_offset`、`attempt` 与 `max_attempts`。
2. 归因是确定性规则：编译失败、信号、超时归 `compile_or_lowering`；常规长度用例通过，或最长失败长度用例的差异字节占比不超过 5%，归 `local_boundary_or_alias`；其余归 `whole_semantic_mismatch`。每类带 `next_action`：修补守卫或指针分支；换 ACLE 写法或降档；停止向量层微调，退回通道 C 复查标量还原或基线一致性。
3. 同一入口默认最多 3 次失败尝试，候选文件摘要变了才计一次，同一候选重复失败只刷新；第 3 次失败返回退出码 3，之后拒绝再跑；候选通过后历史清零。提高上限须由人显式传 `--max-attempts`。

### 步骤 3.4（已完成）：三档多长度测速、分段分派与 `state_manager.py` 门禁同步改造
1. `quick-verify` 为每个候选记录 `length_profile` 与 `regression_scope`（`whole-range`、`partial`、`winning`、`unclear`、`unknown`），为胜出者给出 `segments`、`geomean_speed` 与 `cutoff`（从它起每个实测长度都更快）。长度从基准名读取（`64B`、`16KB`、`size=1024`）。短慢长快时把 `cutoff.length` 写进 Go 分派，再登记 `--cutoff-applied`。每个候选记录受测文件摘要，`--retune-of` 记录上一轮回执。
2. `_check_target_abba`：候选在每个实测长度上都输给基线时，只有 `_retune_problem` 核对通过才降为警告。条件是上一轮回执仍在且未改、同一入口同样全区间退化、候选摘要在两轮之间变过、本轮测的是当前交付的汇编。披露写入 `gate.disclosures`，总结报告新增「性能退化披露」。生成记录的 `output.sha256` 校验未改。
3. `_apply_target_updates` 与最终验收：新增 `perf-justified-pure-go`，三把锁由 `perf_justified_problem` 一处判定，登记与门禁各自重读证据。交付策略默认 `strict`，`decision --id delivery_policy --choice perf-first` 才允许登记；回执须有功能通过且全区间退化的 ARM64 汇编候选；人工确认经 `signoff --kind perf-justified-pure-go` 录入，须环境变量 `KUNPENG_MIGRATION_HUMAN_SIGNOFF=1`，只录一次。

### 阶段三验收与已落地测试
- 新增外置自测 `test_stage3_oracle.py`：纯函数用例覆盖矩阵四类用例与守卫、驱动渲染、三档调度、结论归类、三类失败分流、最小反例收缩与尝试上限；真实 Go 用例在临时模块里覆盖同进程对拍、尾部缺陷收缩、整体语义错位、崩溃用例保留输入、编译失败、替身模拟器的黄金导出与原生回放、`SIGILL` 降档、三次尝试后停机、通过后清零、浮点容差、回执绑定受测候选。
- `test_opt_verify.py` 覆盖长度画像、退化范围、`cutoff`、调优来历核对与 `--retune-of`；`test_state_manager_gate.py` 覆盖未调优的全区间退化阻断、核对属实的调优重测降为披露、三把锁逐把核对、门禁重读回执与篡改 `.s` 被 `output.sha256` 拒绝。
- 读法见[差分预言机](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-diff-oracle.md)。全量回归的失败项与干净基线逐条一致，阶段三引入的 1 条夹具回归已修，明细见[五阶段交付](zcode/演进优化五阶段交付-20261223.md)。
- 未验证范围：真实的 `qemu-x86_64` 模拟与真机性能收益。

## 5. 阶段四（P1，优化项 d，已完成）：三库分层瘦身与语料晋升

本阶段已落地。分层与治理规则只在 [asset_registry.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py) 维护一份，收割工具入库时调用同一条规则；`migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis` 仍未改动。

### 步骤 4.1（已完成）：重定位原子库与兼容受控生成
1. 新增 `primitive_catalogue` 与 `catalog --primitives`：从 9 个头文件及其清单提取精简的机器可读目录，每个函数给出签名、档位、`requires` 与角色。通道 B 的上下文包直接用这份目录。
2. 原语分三种角色，由 `primitive_role` 判定：有分析契约且未声明为可选的是 `managed-region`，保留 [plan9_plan.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py) 里的证据绑定与 `/* @kp-call <region id> */` 受控注入；`advisory-inline` 只提示站点；没有 `analysis_binding` 的是普通积木 `building-block`，通道 B/C 的 C 源直接 `#include` 调用，不声明 `primitive` 区域，也不做 Clang AST 调用可达检查。实测 219 个函数里受管 20、可选内联 13、普通积木 186。
3. `check_overrides` 只对受管原语要求 `override`。按旧规则给普通积木或可选原语写过的 `override` 视为多余而非错误，既有计划继续有效。实际 `#include` 的非系统头文件摘要本来就由 `c2plan9.py` 记入生成记录的 `dependencies`，普通积木也不例外。
4. 分析契约冻结在 [analysis-bindings.lock.json](../../../../migration/source-migration/go-kunpeng-migration/assets/plan9-arm64/maintenance/analysis-bindings.lock.json)：带契约的 33 个原语与锁文件不一致时 `validate --strict` 拒绝，增删须在同一提交里改锁。读法见 [plan9-asset-tiers.md](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-asset-tiers.md)。

### 步骤 4.2（已完成）：划分优化库为 Tier-A 与 Tier-B
1. 272 个算子与对应的 `meta.json` 写入 `tier_role`。Tier-A（`fast-path`）是已实现且声明了可机检 `applicability` 的 117 个整核与 22 个骨架；Tier-B（`reference-only`）是没有适用性的 88 个整核、26 个骨架、全部 63 份手册与 19 个待回填契约。外置自测要求每个声明语义条件的核都有真实正例，所以分层以适用性为准。
2. Tier-B 退出适用性打分：不再评估 `_kernel_applicability` 与 `_structure_applicability`，不再作为 `insufficient` 候选。匹配结果新增 `references`，按名称词元、指令信号与魔数常量打分，领域标签只给已召回的参考加分，取前 10 项。简报新增 `References` 行，上下文包的参考清单来自同一份结果。
3. 收割工具的第 4 道门禁随之调整：参考层资产以出现在参考清单里为准，被挤掉或被别的算子直出都算抢占，新入库的参考层算子以被召回为通过。
4. 边界：139 个直出层资产里，来源账本只有 13 个带 920B 实测记录，其余未记录而非有缺陷（账本最后一次审计早于多数核入库）。按现有验收用例保持直出；新晋升资产须三项证据齐备。

### 步骤 4.3（已完成）：算子库瘦身与语料驱动晋升协议
1. 实测 272 个算子里没有壳文件：88 个缺适用性的整核与 26 个缺适用性的骨架都带有可用的召回规则，所以没有删除任何资产。治理规则落在 `validate --strict`：已实现的算子既无 `applicability`、`match_rules` 又只有 `priority` 即拒绝。
2. 收割工具 [go-kunpeng-asset-harvester](../../../../tools/go-kunpeng-asset-harvester)：模板带 `tier_role`；第 1 道门禁给影子目录里的负载盖上规则推出的角色；第 4 道门禁记录每个算子的正反路由样例数；`asset_promoter.py` 入库时核对可机检适用性、正反样例与 920B 实测，角色仍只由登记表的规则推出：缺任一项时把适用性草案移到不参与匹配的 `applicability_pending`，算子按 `reference-only` 入库；负载里的算子与 `meta.json` 一起盖角色后才落盘，证据与缺项写入来源账本的 `tier_role` 与 `tier_evidence`。
3. 新增 [promotion_report.py](../../../../tools/go-kunpeng-asset-harvester/scripts/promotion_report.py)：读取语料运行目录、来源账本与登记表，按四项标准给出复核建议，不自动改角色。复用下限由语料标定：取已直出内核复用仓库数的下四分位且不低于 2。145 个项目的语料上，114 个参考层资产里 28 个进入晋升复核（如 `bytes-xor` 在 16 个仓库被召回），35 个保留为参考，51 个从未被召回也无手册关联，列为退役复核。
4. 治理规则与晋升协议写在收割工具的 [asset-abstraction-rules.md](../../../../tools/go-kunpeng-asset-harvester/references/asset-abstraction-rules.md)：禁止为偶发长尾函数写整核模板或壳算子，低于复用下限的函数族交给通道 C 的通用合成。

### 阶段四验收与已落地测试
- `asset_registry.py validate --strict` 通过，`errors=0`，直出层整核 117 个、参考层 88 个；`plan9_target_graph.py graph` 退出码 0。
- 新增外置自测 `test_stage4_libraries.py`：登记表分层与规则一致、参考层只召回不打分、参考清单排序与上限、原语角色与目录、严格校验、四类治理问题、绑定锁、`check_overrides` 只管受管原语、简报与上下文包、真实提取加 `plan9_target_graph.py gaps`。收割工具新增 `test_tier_governance.py`：按行写入角色、盖章、晋升三项标准、晋升报告的复用下限与决策、命令行、模板。既有用例按分层语义调整。
- 定向回归（涉及登记表、匹配与路由的 117 个用例文件，加 `test_assets`、`test_evals`）的失败项全部在阶段三记录的既有失败集合里。收割工具端到端自测暴露出 promoter 在证据不全时直接覆盖角色、与登记表规则不一致的缺陷，修正为步骤 4.3 的做法后通过；另有 2 条端到端用例在阶段四之前的提交上同样失败，是既有失败。明细见[五阶段交付](zcode/演进优化五阶段交付-20261223.md)。
- 未验证范围：收割工具第 5 道门禁与晋升流程没有真实 920B 环境可跑，入库判定只用构造的验证报告核对；线上合成历史（返工率、编译失败率、性能波动）没有数据源，晋升报告记为未记录。

## 6. 阶段五（P2，优化项 e，已完成）：跨仓扩展、大图预算、条件表扩容与文档同步

本阶段改动了 `migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis`（阶段二至四都没有碰它；提取器的 [hosts.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/hosts.go)、[repo_callers.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/repo_callers.go) 与 Python 侧的 [plan9_loop_opt.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_loop_opt.py)、[plan9_patterns.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_patterns.py)、[brief.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/brief.py)），`engine_sha256` 随之变化，存量语料分析要重新提取后才能重放。两项扩容先量语料再决定，结论都是不扩。

### 步骤 5.1（已完成）：Go 前置条件归一化与多模块仓调用采集
1. 守卫归一化落在 [plan9_loop_opt.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_loop_opt.py) 的 `_format_guards`。先把条件切成词法单元，去掉注释、多余括号与空白，再写成唯一形式：镜像写法 `16 < len(s)` 翻成 `len(s) > 16`；能证明是整型的比较（任一侧在自己的最外层调用 `len` 或 `cap`，或两侧都是整数字面量）把 `>`、`<` 化为 `>=`、`<=`，字面量写成十进制；else 分支与前置的 `!(...)` 取反，简单比较换成取反后的比较，其余保留 `!(...)`；then 分支的顶层合取拆成单项，含 `||` 的整条保留。浮点比较只镜像不移位，因为 `x > 16` 与 `x >= 17` 对浮点不等价；嵌在调用或下标里的 `len`（`m[len(k)] > 8`）证明不了外侧的类型；括号决定结合顺序的操作数原样保留（`(a > b) == (c > d)`）。
2. 同包薄包装：[hosts.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/hosts.go) 识别无接收者、非泛型、函数体只有一条把形参原样转给直接调用的汇编入口的语句（直接返回或没有结果）的函数，宿主记录带 `wrapper_for`、`wrapper_callers` 与 `wrapper_value_uses`。普通的包级调用改用与汇编调用同一套记录，调用点带守卫、实参、续写与互补分支。[repo_callers.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/repo_callers.go) 把导出的薄包装映射到转发的入口，跨包调用带 `via`。[brief.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/brief.py) 用薄包装调用方的调用点代替薄包装自己对入口的调用，没有调用方时保留；薄包装被当作函数值使用（含包级变量初值）时记为未知调用，前提不完整。只跨一跳。
3. 多模块仓：`repo_callers.go` 读根 `go.mod`、`go.work` 的 `use` 目录与嵌套的 `go.mod`，导入路径取包含该包的最深模块；嵌套模块与根目录之外的工作区模块都扫描；不在任何模块里的包算不出导入路径，按没有跨包调用方处理。边界：`go.mod` 的 `replace` 指向的本地目录仍按所在模块推导入路径。
4. 实测（语料里最大的项目，130 个函数，阶段四提交与本次对比）：检出 1 个薄包装（29 个调用方），对应入口的调用方清单换成这些调用点；带保证守卫的入口数不变，守卫文本归一为唯一写法。

### 步骤 5.2（已完成）：大型函数 L2/L3 查询预算
先量语料：1471 个已分析函数没有一个耗尽 250000 步预算，最大的 `decryptSm4Xts`（21888 条操作、6 个自然循环）用掉 162010 步。按循环硬分配额会让占大头的循环被卡在份额上，预算没耗尽也丢事实。所以 [plan9_patterns.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_patterns.py) 保留全局预算，只在主预算耗尽后启用尾段：耗尽点所在的分组被排除（自然循环各一组，循环外的块合为一组），预留主预算四分之一的配额，其余分组各占一份，从耗尽处的下一个候选继续跑当前规则与后面的规则，用完配额的分组按规则记缺口。预算够用时事实与开销统计逐条不变；不足两个自然循环、或耗尽发生在规则之前时，与整体停机相同。新增缺口沿用 `budget-exhausted`，带 `group`、`phase` 与 `skipped`。

### 步骤 5.3（已完成，按实证不扩容）
1. 只读表：1471 个已分析函数里 20 个读了未解码的静态表，全部是通道 C 入口。这些符号在所在汇编文件里没有 `DATA` 定义，是 Go 侧声明的只读全局量，扩展 [readonly.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/readonly.go) 的汇编表解码覆盖不到。占比低，覆盖范围不变。
2. EVEX：真实项目代码里出现的写掩码与清零后缀形态，在已分析项目的输出里逐条核对，都记录了掩码语义（Go 汇编把掩码写在目的操作数之前，清零是助记符后缀 `.Z`）；内嵌广播 `{1toN}` 出现 0 次，解析不了时如实报 `unresolved-operand`。按真实项目频次，[amd64.json](../../../../migration/source-migration/go-kunpeng-migration/assets/plan9-analysis/instructions/amd64.json) 不增补规则，新增自测把这批形态钉住。

### 步骤 5.4（已完成）：主 Skill 文档同步与全量回归
1. 主 [SKILL.md](../../../../migration/source-migration/go-kunpeng-migration/SKILL.md)：原则 3 写明唯一的纯 Go 例外是三把锁的 `perf-justified-pure-go`；原则 5 协调差分预言机的 3 次尝试与 `--retune-of` 重测；原则 6 与阶段 4 步骤区分直出层与 `References` 参考层；差分先用 `go_oracle.py verify`，矩阵生成不了才手写驱动；登记命令带 `--oracle-receipt`；阶段 5 写明退化披露的出口；加载表补三通道、标量验证、字节计数填充与浮点重放。同步修订[扫描子 Skill](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/SKILL.md)（剪枝措辞、参考层）、[操作说明](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-operator-workflow.md)（差分顺序）、[异常处理](../../../../migration/source-migration/go-kunpeng-migration/references/exception-handling.md)（退化出口）、[交付报告子 Skill](../../../../migration/source-migration/go-kunpeng-migration/migration-summary/SKILL.md)（披露段、三把锁核对项）与[环境子 Skill](../../../../migration/source-migration/go-kunpeng-migration/environment-prepare/SKILL.md)（`qemu-x86_64` 探测）。
2. 孤儿排查：65 份文档里两份没有任何入口指向（`plan9-byte-count-fill.md`、`plan9-fp-replay.md`），内容仍有效，接入主 `SKILL.md` 加载表；`plan9_target_graph.py` 是维护资产的命令行入口，补到[资产分层](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-asset-tiers.md)。没有删除文件。
3. 全量回归（两套外置自测的全部用例）：分析器自测全过，其中本阶段新增 5 个文件 57 条；迁移自测的失败项与阶段三记录的既有失败逐条一致，阶段四漏改的 1 条反例已修。明细见[五阶段交付](zcode/演进优化五阶段交付-20261223.md)。
4. 遗留：主 `SKILL.md` 超过 5000 token 的约定。收口修补 WP4 已把阶段 1 至 3 的命令块下沉到子 Skill，主文件降到 5000 token 以内，见第 8 节。
- 未验证范围：`replace` 指向本地目录的多模块仓；语料没有出现的带掩码形态与内嵌广播 `{1toN}`；预算尾段只在合成函数上验证，语料里没有耗尽预算的函数。鲲鹏实机上的端到端核验见第 8 节。

## 7. 实施排期与验收总表

| 阶段 | 优先级 | 核心产出与改动位置 | 依赖前置 | 关键验收标准 |
| :--- | :--- | :--- | :--- | :--- |
| 阶段一 | P0（已完成） | `416ef91f`：`plan9_loop_opt.py` 修复、静态 `<=64B` `DATA` 解码（`readonly.go`/`brief.py`/`lift.py`/`plan9_regions.py`）、`plan9_routes.py` `refine_strategy` | 无 | `go vet` 零告警；`audit graph` 零错误；`test_loop_opt_leaq_cfg_indexed.py`、`test_data_tables_view.py` 与 `test_plan9_optimization_brief.py` 通过 |
| 阶段 2.0 | P0（已完成，非阻断） | `report_channel_baseline.py` 复用 `c_seed_route` 主口径，按参考构成与 `scope_reason` 二次拆桶，输出[三通道基线度量报告](../reports/Go源码迁移Skill三通道基线度量报告.md) | 阶段一 | 1111 个可实施目标：A 10.1%、B 26.2%、C 63.7%（含收口修补 WP3 接入的跨构建孪生）；用于校准阶段四分层与阶段五表扩容需求 |
| 阶段二 | P0（已完成） | `oracle_consistency` 准入与 `go-family-reference`、`plan9_context.py` 上下文包、`scalar_oracle` 记录与 `signoff` 命令、`gate` 阻断、受控降级、QEMU 探测 | 阶段一 | 同入口与同族 Go 准确分级；`state_manager.py gate` 拦截未签收；`test_stage2_channels.py`、`test_analysis_export.py`、`test_plan9_for_plan.py`、`test_plan9_optimization_brief.py` 与 `test_state_manager_gate.py` 通过 |
| 阶段三 | P1（已完成） | `go_diff_matrix.py` 差分矩阵、`go_oracle.py` 三档预言机与最小反例、`quick-verify` 长度画像与 `cutoff`、`state_manager.py` 退化披露与三锁 `perf-justified-pure-go` | 阶段二 | `failure_class` 分流与 3 轮拦截正常；`SIGILL` 降级正常；三锁与 `output.sha256` 校验在 `test_stage3_oracle.py`、`test_opt_verify.py` 及 `test_state_manager_gate.py` 通过 |
| 阶段四 | P1（已完成） | `tier_role` 分层与参考层召回、原语三种角色与绑定冻结、`validate --strict` 治理规则、收割工具入库判定与晋升报告 | 阶段 2.0、阶段二 | `asset_registry.py validate --strict`、`plan9_target_graph.py` 与 `test_analysis_acceptance.py` 通过，`test_stage4_libraries.py` 覆盖分层与治理 |
| 阶段五 | P2（已完成） | `repo_callers.go` 多模块与薄包装、`plan9_loop_opt.py` 守卫归一化、`plan9_patterns.py` 预算尾段、只读表与 EVEX 按实测不扩容、主 Skill 文档同步 | 阶段二至四 | 全量 `plan9-analyzer-selftest` 3089 条全过；迁移自测 4597 通过、77 条既有失败；`SKILL.md` 原则 3、5、6 与子 Skill 无规则冲突 |
| 收口修补 | P0 至 P2（已完成） | WP1 差分驱动 7 处缺陷（`22002f4c`），WP2 通道 C 记录强制（`6fbcbdff`），WP3 跨构建孪生、上游 C 归零定位与语料审计（`a8427d43`），实机发现的 2 处缺陷（`177a5a72`、`5124fb26`），WP4 文档、主 `SKILL.md` 与实机核验 | 阶段一至五 | 见第 8 节 |

## 8. 收口修补（WP1 至 WP4，已完成）

针对[五阶段交付](zcode/演进优化五阶段交付-20261223.md)源码复核发现的问题，按[收口修补执行方案](zcode/演进优化五阶段收口修补执行方案-20261223.md)逐包落地，每个工作包先写失败用例再改实现，各自独立提交。结果与未验证范围见[收口修补交付](zcode/演进优化五阶段收口修补交付-20261223.md)。

| 工作包 | 提交 | 结果 |
| :--- | :--- | :--- |
| WP1（P0） | `22002f4c` | 差分驱动的 7 处缺陷：回放只恢复首个参数、往返比对退化成逐字节、`--asm-file` 按包目录层级拼路径、包单测掩盖不变量失败、参考的导入未注入、有符号计数取到负数、未导出入口的测试函数名被 `go vet` 判畸形 |
| WP2（P0） | `6fbcbdff` | 通道 C 入口登记为完成必须带标量验证记录：物化记录固定通道清单，`entry` 缺记录即拒绝，`gate` 核对所有交付了汇编的通道 C 入口 |
| WP3（P1） | `a8427d43` | 其他构建下的同名实现经准入进入通道 B，语料上通道 B 从 6.9% 升到 26.2%；上游 C 为 0 查明是冻结语料快照不含 `.c`，检测链路没有缺陷；语料审计按范围类别对齐索引分节 |
| WP4（P1/P2） | 见交付文档 | 设计文档、两份三通道报告与本文同步口径；主 `SKILL.md` 的命令块下沉到子 Skill，降到 5000 token 以内；鲲鹏实机跑通单个包从阶段 1 到门禁的全链路，顺带修掉 `plan9_match.py` 在 Python 3.11 上导入崩溃与门禁 ABBA 消息不显示候选比值两处缺陷；既有失败逐条归因 |

未验证范围：`qemu-golden` 档的真实模拟（本机与鲲鹏机都没有 `qemu-x86_64`）；实机核验只覆盖一个包，项目级门禁因其余目标未迁与入口等待人工签收而不放行，这是预期结论。
