# `go-kunpeng-migration` 设计文档

`go-kunpeng-migration` 用于把 Go 项目从 x86（`amd64`）迁到鲲鹏或其他 Linux ARM64 平台，覆盖构建标签、依赖评估、CGO 适配及 Plan 9 汇编的 ARM64 实现与调优。纯 C/C++、Java、SQL、Docker 镜像及非 Linux/arm64 不在范围内；独立 C/C++ 源码委托给同级 `cpp-kunpeng-migration`。

本文以 `go-mig-v8` 分支的提交 `4eb5489` 为基线（同 `go-mig-v7` 交付基线）。脚本与资产路径均相对 Skill 根目录 `migration/source-migration/go-kunpeng-migration/`，静态分析器位于 `scripts/plan9-analysis/`，静态分析规则位于 `assets/plan9-analysis/`。

## 1. 设计原则

- 源码只读与补丁交付：原始目录 `SOURCE_ROOT` 全程只读，所有修改、编译和测试都在工作副本 `$WORK_DIR/source/<源码目录名>` 内完成，交付时校验原码基线并导出干净的 `migration.patch`。
- 双架构共存：所有改动通过 `//go:build` 与 `// +build`（兼容 Go 1.16+）或构建配置隔离，不破坏 `amd64` 编译，不顺带改写无关 Go 语法。
- 汇编不降级：除经语义核实的整文件空探测 `hw-probe` 外，存在可迁移 `amd64` `.s` 文件时必须产出并验证 `*_arm64.s`，严禁回退到纯 Go 或降级为轻量路径。
- 确定性逻辑下沉脚本：环境探测、状态流转、静态分析、资产匹配、计划校验、编译转码、回归与发布校验全部由仅依赖标准库的 Python/Go 脚本完成（当前 78 个非 vendor 脚本、64,044 行：顶层 `scripts/*.py` 28 个 / 33,103 行，`scripts/plan9-analysis/*.py` 22 个 / 13,219 行，`scripts/plan9-analysis/plan9-cfg/*.go` 15 个 / 9,428 行，`scripts/plan9-analysis/plan9-cfg/*.py` 13 个 / 8,294 行），过程状态统一写入 `reports/migration_state.json`。
- 受控生成与可复现：阶段 4 静态分析与受控计划分离，每个 `c2plan9` 入口绑定计划摘要、生成记录、单包回执与归档重建核对，禁止绕过校验另写未登记整核。
- 通用抽象与单机复用：算子与分析资产按算法形态和指令特征组织，不针对具体开源项目写特例；工具统一装到 `/opt/kunpeng-migration/tools/` 并登记到 `/opt/kunpeng-migration/manifest.json`，一台机器只装一次。

## 2. 总体架构

Skill 按「主调度 + 5 个子 Skill + 按需参考文档（全 Skill 共 128 个 `.md`，含 `source-migration-scan/references/plan9/` 下 33 篇 Plan 9 专题参考）+ 确定性脚本 + 静态分析规则（`assets/plan9-analysis/`）、C 源码识别规则（`assets/c-source/`）与 ARM64 迁移资产（`assets/plan9-arm64/`）」分层组织。启动时只加载根 `SKILL.md`，子 Skill 与参考文档按阶段和触发条件读取。

| 模块层级 | 路径 | 职责 |
| :--- | :--- | :--- |
| 主调度与子 Skill | `SKILL.md` 及 5 个阶段子目录 | 定义 6 阶段流程、三条路径约束与按需加载表；子 Skill 分别负责环境准备、依赖分析、源码适配、构建验证和交付汇总 |
| 隔离与状态层 | `migration_workspace.py`、`state_manager.py`、`script_common.py` | 维护工作副本与原码基线、推进阶段状态机、记录决策与目标清单、归档并隔离重建 C 源、执行发布校验和报告渲染 |
| 工具管理层 | `tool_registry.py`、`tool_installer.py`、`host_tool_discovery.py`、`go_toolchain.py` | 探测并按路线自动安装缺失工具，读写机器级登记表 `manifest.json` |
| 静态分析层 | `preflight_scan.py`、内置分析器 `scripts/plan9-analysis/`（`plan9_analyzer.py`、`plan9_api.py`、`plan9-cfg/` Go 前端与 `prepare.py`/`run.py`/`analyze.py`/`brief.py`/`cpg.py`/`effects.py`/`avx_effects.py`/`static_ir.py`/`lift.py`/`analysis_report.py`/`asset_audit.py`/`asset_gaps.py`、`plan9_{isa,operands,flow,calls,vector,lane_graph,vnni,provenance,relations,query,patterns,regions,whole,gc_safety,feature_query,source_disposition,asset_graph}.py`）、`go_layout_probe.py`、`upstream_c_sniff.py` | 一次只读预检采集主机与项目信息；提取 Plan 9 属性图、宏来源、数据流、关系证明、函数行为视图 `lifted.txt` 与平台查询判定；探测 Go 结构体真实偏移 |
| Skill 资产层 | `assets/plan9-analysis/`（L0–L3 分析规则与整核形态）、[`assets/c-source/x86.json`](../../../migration/source-migration/go-kunpeng-migration/assets/c-source/x86.json)、`assets/plan9-arm64/` | 内置分析器加载 L0–L3 规则与整核形态；预检、上游 C 生成源识别与 CGO 交付检查共用 `upstream_c_sniff.py` 加载的 x86 头文件和标识符规则。`asset_registry.py` 与 `isa_lookup.py` 用于 ARM64 迁移资产的校验与匹配。 |
| 计划与汇编编译层 | `plan9_plan.py`（`suggest`/`validate`/`materialize`）、`clang_ast.py`、`c2plan9.py`、`asm2arm_build.py` | 起草并校验 `plan.json`、核对 Clang AST 实际引用、生成受控批次清单；主路径用标准 Clang 把 freestanding C 编译为 Go 1.16+ Plan 9 `WORD` 汇编；仅 Sonic Native 路线经 `asm2arm_build.py` 调用定制 LLVM19 与 `asm2arm_tool` |
| 验证与评测层 | `go_verify_gate.py`、`go_vet_baseline.py`、`go_dual_build_diff.py`、`plan9_verify_entries.py` | 生成并校验差分驱动与真实命中清单，执行单包快验、双构建质量差分、全仓分层回归（含 vet 基线对比）与轻量 ABBA 性能对比 |

外部资产沉淀 Skill（`tools/go-kunpeng-asset-harvester/`）与本 Skill 通过资产协议（`schema_version: 1`）解耦。新增原子原语、算子契约或独立 C 内核只需写入 `assets/plan9-arm64/` 并通过 `asset_registry.py validate --strict`，无需改动路由代码。

## 3. 六阶段流程与三条路径

迁移流程由 `state_manager.py` 维护 6 阶段状态流转。除启动时检查未完成任务复用、以及阶段 3 集中确认阻塞项外，其余阶段自动推进，不中途打断用户。

```mermaid
flowchart LR
    P1["阶段 1 环境检测与自动装工具"] --> P2["阶段 2 依赖与静态分析"]
    P2 --> P3["阶段 3 汇总确认与依赖切换"]
    P3 --> P4["阶段 4 源码适配与按包迁移"]
    P4 --> P5["阶段 5 全仓回归与 ABBA 验收"]
    P5 --> P6["阶段 6 报告渲染与补丁交付"]
```

| 阶段 | 写边界 | 核心动作 | 关键产物 |
| :--- | :--- | :--- | :--- |
| 1 环境检测与准备 | 源码只读；可写 `/opt/kunpeng-migration/` 与系统工具 | `preflight_scan.py` 探测 CPU ISA、SVE VL、工具链与构建系统；`tool_installer.py` 按涉及路线自动安装并登记；复检后读取 `PROJECT_GO` 及实际 `GOVERSION`/`CGO_ENABLED` 按 `ASM_CONTEXT` 重扫预检 | `preflight.json`、`tool_install_report.json`、`environment_check_report.md`、`stage_1_pending_items.md` |
| 2 依赖分析与静态评估 | 全程只读，不试编译、不下载 | 复用 `preflight.json` 静态盘点外部模块、CGO、vendor 二进制、Plan 9 汇编、构建标签、生成器、测试用例与 `testdata` 缺失（`dep_testdata_missing`/`dep_test_network`，支持 `--testdata-dir` 重跑）；按平台查询条件复核空探测与混合文件 | `dependency_analysis_<项目名>.md`、`stage_2_pending_items.md`、`stage_2_switch_list.md`、`stage_2_analysis.json` |
| 3 汇总确认与锁定路径 | 可改工作副本依赖配置 | 合并阶段 1/2 待确认项一次阻塞问清；决策改变路线时重跑 `tool_installer.py` 与 `--stage-reports 1` 预检；逐项确认后通过 `state_manager.py switch` 完成替换或版本升级（`--kind version`）、校验或回滚；调用 `confirm` 校验阻断项并锁定路径 | `migration_state.json`、`user_decisions.md`、`kunpeng_confirmed.md` |
| 4 源码适配与按包优化 | 只改工作副本 `$WORK_DIR/source/<源码目录名>` | 按条件运行 AI Migration Tool 扫描（显式选 `skip_ai_migration` 时改为手工核对）；修复 CGO、构建配置、`accel-tag` 与负向标签互斥使基线编译通过；随后按包串行执行 `scripts/plan9-analysis/plan9-cfg/run.py --for-plan`、`plan9_plan.py suggest/materialize`、`c2plan9.py --batch --build-record`、`render-diff`/`render-float-diff`、1 次 `pkg --stage quick` 与 `entry --source-symbol`（混合文件查询逐个 `--route na` 登记），每包提交副本内 git 检查点 | `analysis/<slug>/`、`build/csrc/<包>/plan.json`、`*_arm64.s`、`reports/plan9/<包>/*.build.json`、`dual_build_diff.json` |
| 5 全仓回归与验收 | 只改工作副本与 `$WORK_DIR/build/` | 清理临时探针，跑 1 次全仓 `go_verify_gate.py repo`（支持 `--compare-baseline-vet`、`--race-subbuilds`）与 1 次轻量 `plan9_verify_entries.py quick-verify` ABBA（支持逐入口配置与 `merge`）；调用 `state_manager.py gate` 放行 | `repo_gate_receipt.json`、`build/verify/abba/final/results.json`、`migration_state.json` |
| 6 报告、补丁与交付 | 只读源码副本，导出到 `$WORK_DIR/reports/` | `state_manager.py render` 确定性生成三份报告；`migration_workspace.py patch` 校验原码未变并导出补丁、`reports/csrc/` 与 `reports/csrc_manifest.json`；闭合阶段 6（含隔离重建核对）后用 `render --allow-late-render` 刷新最终耗时并按固定格式回复 | `migration_summary_report.md`、`plan9_operator_optimization_report.md`、`user_decisions.md`、`migration.patch`、`csrc_manifest.json`、`binary_files.txt`（按需） |

阶段 3 `confirm` 根据项目特征与用户选择锁定以下三条路径之一，后续阶段不得私自改道：

- `perf-kernel`：存在可迁移 `amd64` `.s` 文件，或含生成器但用户选 `skill-builtin`。阶段 4 先用 `prioritize` 做静态排序，再由单 Agent 按包串行（`next-batch --max-parallel 1`）匹配双资产库，经 `plan9_plan.py materialize` 与 `c2plan9.py` 直出单档位 `*_arm64.s`。
- `generator`：项目含 `avo` 或 Sonic Native 且用户选沿用原生成器。`avo` 对标有 `generated_by == avo` 的文件重新生成；Sonic Native 按 JIT/SL 核对结论用 `asm2arm_build.py` 从 C 源生成，严禁读取其 `amd64` 汇编。同仓其余手写 `.s` 仍走双资产库、`plan9_plan.py` 与 `c2plan9.py`。
- `lightweight`：仅适用于纯 Go 项目，或整文件均为无参无返回空探测且 ARM64 已有唯一同名空实现的 `hw-probe` 项目；混合文件不得整文件跳过，其中的计算入口必须实际交付。

项目含独立 `.c`/`.cpp` 源码（非 Go 内嵌 CGO）或需适配的 Sonic Native C 源时，阶段 4 将对应文件隔离复制到 `$WORK_DIR/cpp-tasks/`，委托同级 `cpp-kunpeng-migration` 产出补丁，经路径白名单校验后合入工作副本。

## 4. 核心机制

### 4.1 路线裁剪与工作空间隔离

任务目录固定在 `/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks/<源码目录名>-<时间戳>`。初始化时，Git 项目只纳管受控文件，非 Git 目录遍历复制并排除 `.git`、IDE 与 Agent 目录；工作副本保留原始目录名于 `$WORK_DIR/source/<源码目录名>`，内建独立 Git 仓库记录基线，Go 构建缓存放在 `$WORK_DIR/build/`。

工具判定与自动安装以 `environment-prepare/assets/route-tools.json` 为单一配置。阶段 1 全量探测主机环境，再按预检识别的 `involved_routes` 裁剪安装计划，只补齐基线工具和当前涉及路线所需的工具。涉及路线共六类：`plan9-asm`、`cgo-embedded`、`cpp-delegation`、`generator-avo`、`generator-sonic-native`、`lightweight-only`。其中 CGO 路线与工具计划共用 `project.cgo.files`，仅在目标构建条件下确认不生效的文件保留在 `project.cgo.build_inactive_files`，不计入路线。

阶段 1 复检后按项目实际 `GOVERSION` 与 `CGO_ENABLED` 确认 `ASM_CONTEXT`（`--go-version`、`--amd64-level`、`--cgo` 及适用时的 `--tags`）并重扫预检。自动装不上的项（Sonic Native 定制工具链、SVE VL、非 arm64 主机、同级 C/C++ Skill 缺失等）写入 `stage_1_pending_items.md`，留到阶段 3 统一确认。

### 4.2 L0–L4 Plan 9 静态分析、行为视图与双资产库

阶段 4 先用 `scripts/plan9-analysis/plan9-cfg/`（Go 1.23+ 提取器与 Python 数据流分析）按真实构建约束筛选生效 `.s`，提取 Go 声明、ABI0 帧、宏定义与调用实例（`macro_id`）。分析器将可作为差分对照的入口基线（`pure_go_fallback` 与 `fallback_status`）同续写/互补分支/调用方等阅读线索（`go_references`）分开输出，按返回值追踪 `CALL` 依赖（`return_dependencies`），核查 ABI 槽写越界与出口写全，运行 `scripts/plan9-analysis/plan9_gc_safety.py` 标记 GC 指针写，并由 `lift.py` 投影出逐函数可读的行为视图 `lifted.txt`。宿主结构体字段偏移仍由 `go_layout_probe.py` 通过 `reflect.TypeOf` 实测。

内置分析器的静态分析规则位于 `assets/plan9-analysis/`，下表路径相对该目录。详细字段、谓词语义与重放校验规则见 [AMD64静态分析工具设计.md](analyze/AMD64静态分析工具设计.md)。

| 层级 | 路径 | 当前规模与内容 | 作用 |
| :--- | :--- | :--- | :--- |
| L0 架构表 | `architecture/amd64.json` | 寄存器别名、位宽、条件码与叶调用约束 | 展开硬件单元并校验标志语义 |
| L1 指令表 | `instructions/amd64.json` | 103 种操作数形态 `forms`、320 组指令族 `families`、207 类操作、14 组原始字节编码 `raw_encodings` | 提取读写、扩展与标志副作用；公式未建模的指令标为 `formula-unknown`，仅沿其输出传播未知 |
| L2 局部行为 | `behaviors/*.json` | 67 份 JSON | 识别清零、索引读、掩码哈希、宽乘等局部行为 |
| L3 组合关系 | `patterns/*.json` | 60 份 JSON，使用 6 类有限谓词（`value_flow`、`uniform_source`、`precedes`、`guarded_by`、`memory_relation`、`memory_stable`） | 验证跨块值流、合流一致性、控制依赖、同址读后写与内存稳定性 |
| 识别与维护 | `recognition/*.json`、`maintenance/gaps.json` | `regions.json`、`signals.json`、整核形态与缺口分类表 | 划分区域、匹配整核形态、归因缺口（G1–G7） |

匹配阶段将召回与适用性分开：名称、别名与指令信号只用于召回；`recognition` 区分 `hint` 与 `matched`，`applicability` 区分 `full`、`partial`、`insufficient` 与 `incompatible`。原语的 `binding_role` 区分 `managed-region`（受管绑定并切分剩余区）与 `advisory-inline`（仅在 `advisory_sites` 提示、不占用操作）；`migration_route` 与参考来源 `c_seed_route` 独立选择。阶段 4 按包使用 `scripts/plan9-analysis/plan9-cfg/run.py --for-plan` 产出规划所需摘要与明细；跨包筛查缺口时可单独调用 `scripts/plan9-analysis/plan9-cfg/analyze.py --summary-only`。

`assets/plan9-arm64/` 三库迁移资产数量取自 `asset_registry.py catalog --json`（`validate --strict` 校验 0 错误）：

| 资产层 | 目录 / 文件 | 当前规模与内容 | 作用 |
| :--- | :--- | :--- | :--- |
| 原子库 `atoms` | `isa-mapping.csv`、`primitives/`、`abi-patterns/` | 527 条 amd64→ARM64 指令映射、9 组 freestanding C99/ACLE 原语头文件与 JSON 清单（共 219 个原语函数声明）、9 套模板（`flush-icache` 与 8 套 `structure-*`） | `isa_lookup.py` 按需查指令；`c2plan9.py` 自动 `-I` 挂载原语头；核对短叶、转发与缓存同步 |
| 算子库 `operators` | `operators/*.json` | 272 份算子契约 JSON（205 个 `kernel`、48 个 `skeleton`、19 个 `contract-only` 待办；按领域分布：数值向量 144、加解密与存储 58、编解码解析 31、压缩 25、内存原子 14） | `scripts/plan9-analysis/plan9-cfg/brief.py` 与 `asset_registry.py match` 完成召回、适用性核对与默认档位推荐 |
| 优化库 `optimizations` | `kernels/`、`skeletons/`、`playbooks/`、`BACKLOG.md` | 205 套多档位独立 C 内核、48 套参数化循环骨架、63 篇领域调优手册与 19 项纯契约待办台账 | `full` 整核直接编译；骨架按站点与参数局部复用；手册指导复杂算法重构 |
| 测试模板 `tests` | `tests/` | `cases.json` 与保护页/差分/浮点差分/微基准模板 | 供 `go_verify_gate.py render-*` 生成测试时读取 |

平台查询处置由 `plan9_source_disposition.py` 统一核对：仅当活动文件中所有 `TEXT` 都是无参无返回的空探测、且 ARM64 下每个入口都有唯一同名空函数时，才可自动记为 `hw-probe` 和 `na`；混合文件不得整文件跳过，须逐符号核实私有单特性查询或整组寄存器查询后，以 `entry --route na` 登记到 `source_dispositions`。

### 4.3 实现计划校验、受控生成与 `c2plan9.py` 编译链

阶段 4 通过 `plan9_plan.py` 管理从静态分析到编译输入的受控流程：

1. 起草建议（`suggest`）：重算候选并对照同包 ARM64 声明与汇编（`text_pairs`、`existing-declaration`、`uninspected_asm_files`），输出可确认的 `entries`、`query_sources`、`required_reviews` 及未决项 `partial`。
2. 编写计划（`build/csrc/<包>/plan.json`，schema v2）：记录每个 ARM64 入口认领的源函数、各区域来源（`kernel`/`skeleton`/`primitive`/`project-reference`/`self-written`）与指令证据。涉及动态舍入、异常状态或禁隐式融合时设置 `strict_fp: true`（持久化 `-ffp-model=strict -ffp-contract=off`）；存在待核调用条件时在 `entry_reviews` 引用源文件行与摘要；放弃已适用受管资产须填写 `override` 依据。
3. 校验与物化（`materialize`）：内部先执行与 `validate` 相同的全量校验（来源、签名、区域证据、写点归属、站点绑定、自写检查），再借 `clang_ast.py` 检查预处理 AST 中的原语真实消费与骨架调用；任一失败或存在 `pending` 项即中止，通过后才写出批次清单与 `materialize.json`。
4. 编译转码与记录（`c2plan9.py --batch --build-record`）：以标准 Clang 和 `objdump` 将 freestanding C 编译为 Go 1.16+ Plan 9 汇编，无需定制编译器。编译隔离使用 `-O3 -ffreestanding -fno-builtin -fno-stack-protector -mno-outline-atomics -fno-jump-tables` 及 `-ffixed-x28/-x18/-x30` 并自动挂载 `atoms/primitives/`；SVE 采用 `-march=armv8-a+sve` 的 VLA 写法。工具直接拒绝 `BL`/`BLR`/`SVC`/`BRK`、外部重定位及对 `x28`/`x18`/`x30` 的修改，将栈调整翻译为 Plan 9 `SUB/ADD $N, RSP`，常量池转为 `DATA`/`GLOBL RODATA`，其余指令经 `objdump -d` 转为带注释的 `WORD $0x...` 并用 `go tool asm` 校验；含括号或逻辑或的复合构建约束由 Go 1.17+ `gofmt` 转换为 Go 1.16+ 双兼容头。输出同时写入 `reports/plan9/<包>/<输出名>.build.json`。

工具使用中有两项明确边界：双返回结果须核对 C ABI 布局，禁止用两个字段代替 Go `slice`；`go_layout_probe.py` 仅接受可用 `T{}` 实例化的结构体类型，不接受命名标量类型。

所有中间 C 源码统一存放在 `$WORK_DIR/build/csrc/`，不得留在 Go 包目录下。阶段 6 `migration_workspace.py patch` 同步导出 `reports/csrc/` 与 `reports/csrc_manifest.json`（含文件哈希、批次与再生命令），`verify_archive` 支持在空目录禁用原任务与资产搜索路径执行隔离重建，逐入口核对 ABI、机器码与辅助符号。

仅当项目含 Sonic Native JIT/SL Loader 且阶段 3 选定 `sonic-native` 时，才启用 `asm2arm_build.py`。编译前先实测并确认目标机 SVE VL（字节），显式传入 `--vl=<bytes>`，且保持原入口的 JIT 或静态链接模式不静默互换。

### 4.4 分层验证、差分回执与排错收敛

验证拆成四层，并配排错收敛保护：

- 单包快验与差分清单（阶段 4）：`go_verify_gate.py render-diff` / `render-float-diff` 通过 `--entry` 生成带 `hitCount(t, hits, "<符号>")` 的独立测试驱动，运行时输出 `KP_DIFF_MANIFEST`；`check_diff_manifest_doc` 统一核对有效比较数、真实正整数命中与 `stream`/`fixed-size`/`float-ulp` 规则。每包执行 1 次 `go_verify_gate.py pkg --stage quick --build-record ... --diff-manifest ... --out ...`，校验 `arm64`/`amd64` 编译、`-short` 单测、双构建标签与 `.abi0` 符号；随即运行 `state_manager.py entry --source-symbol ... --build-record ... --gate-receipt ...` 绑定生成记录与包回执。
- 双构建差分（阶段 4）：允许输出逐字节不同的入口由 `go_dual_build_diff.py` 分别用候选标签和基线标签（默认 `noasmtest`）跑同一命令，要求退出码均为 0 且指标变化不超过 `--max-regression-pct`；仅严格等价入口加 `--require-identical`。
- 全仓回归（阶段 5）：`go_verify_gate.py repo` 只跑 1 次，按 `MemAvailable` 计算 `-p` 并发上限（全量 `GB // 6`，`-short`/`-race` 为 `GB // 3`，上限 4 且不超过核数）；对无 `--- FAIL:` 的 `signal: killed` OOM 包自动降到 `-p 1` 重试。顺序覆盖双架构 `build`/`vet`（支持 `--compare-baseline-vet` 调用 `go_vet_baseline.py` 区分原有与新增诊断）、arm64 全量单测、`-short -race`（测试构建插件时可加 `--race-subbuilds`）、负向回退标签（不叠 `-race`）与旧版 `compat_go` 兼容构建，签发 `repo_gate_receipt.json`。
- 轻量 ABBA 验收（阶段 5）：`plan9_verify_entries.py quick-verify`（默认 3 轮、50ms、预算 45s）同机交替运行基线与候选基准，支持 `--entry-tests`/`--entry-benchmarks` 按入口指定范围、`--baseline-tags` 保留双架构标签互斥及多批 `merge`（校验 `mode`/`rounds`/`benchtime` 一致）；小于 128B 的小输入退化超过 3% 时，须补长度阈值分派或登记豁免原因。
- 排错收敛保护：报错先查 `build-error-quickfix.md`，未命中再按索引分段读取案例库，并经 `state_manager.py fix` 记录摘要、根因与动作。同一错误摘要累计 3 条或总修复超过 20 条时，停止自动重试并请求人工介入。

## 5. 能力边界

### 交付校验强制保证项

以下条件由 `state_manager.py gate` 与 `migration_workspace.py patch` 自动核查，任一项不满足即阻断放行、补丁导出或阶段 6 闭合：

- 阶段 3 路径已锁定，阶段 1/2 全部待确认项已有用户决策，所有依赖切换项状态为 `verified`；存在可迁移 `.s` 时拒绝 `lightweight`。
- 全部 `required_targets`（除已核实的整文件 `hw-probe` 外）与 `accel_tag_targets` 均已完成；混合文件的真实交付与 `source_dispositions` 互斥且覆盖全部源符号。
- 每个 `c2plan9` 迁移目标具备生成器溯源、非空 `operator_id`、修复记录或 `--fix-note`、`.abi0` 验证、Go 1.16+ 双构建标签，以及与当前 `*_arm64.s`、单包回执和 C 源摘要一致的生成记录。
- 全仓 `repo_gate_receipt.json` 通过；每个交付入口存在满足容差的 ABBA 实测记录（入口绑定回执或 `build/verify/abba/final/results.json`），且胜选档位与 `selected_isa` 一致。
- 存在 `c2plan9` 入口时已生成非空 `reports/csrc_manifest.json`，并在阶段 6 闭合前完成输入、包含目录与依赖的隔离重建核对；存在人工实测的 `reports/eval_report.json` 时，其协议字段、官方对照路径与对照行口径通过校验。
- 工作副本内无未隔离的 x86 CGO intrinsics 残留、无非 CGO 目录遗留 `.c` 文件、无临时探针/调试/分档基准测试文件、无 `CONTINUATION_NOTES.md`；`--allow-partial` 仅在设置 `KUNPENG_MIGRATION_ALLOW_PARTIAL=1` 时生效，写入的 `partial_bypass` 会阻断阶段 6 闭合。
- 原始 `SOURCE_ROOT` 与起始基线逐字节一致，`migration.patch` 在基线副本上可干净应用；放行后复评须显式传 `--rerun`，阶段 6 闭合后补渲染须显式传 `--allow-late-render`。

### 当前不保证项

- x86 真机运行回归：在鲲鹏 ARM64 主机上只对 `amd64` 做交叉编译和 `go vet`，无法运行 `amd64` 单测，交付后需在 x86 机器拉取独立副本打补丁验证。
- 私有依赖与离线未核实模块：静态分析无法访问受限私有仓库，证据不足的模块标为「未知待验证」，需在阶段 3 由用户提供本地路径或确认处理策略。
- 非 ARM64 主机的实测覆盖：运行在 `x86_64` 主机上时无法执行 ARM64 真机测试、ABBA 实测与 AI Migration Tool 扫描，只能完成静态适配与交叉编译，报告会逐项列出未实测项。
- 对标官方 ARM64 实现的横向评测：Skill 只对比同仓基线与迁移候选；若需输出与官方 ARM64 实现的性能比值（`reports/eval_report.json`），须基于真实官方源码树实测填写，缺数据时不生成该文件，不做估算。
- 静态分析结果的运行等价性：静态分析无缺口或局部绑定只能证明模型与规则在可见证据下未发现冲突，不能替代目标机运行差分与性能验收。
