# `go-kunpeng-migration` 设计文档

`go-kunpeng-migration` 用于把 Go 项目从 x86（`amd64`）迁到鲲鹏或其他 Linux ARM64 平台，覆盖构建标签、依赖评估、CGO 适配及 Plan 9 汇编的 ARM64 实现与调优。纯 C/C++、Java、SQL、Docker 镜像及非 Linux/arm64 不在范围内；独立 C/C++ 源码委托给同级 `cpp-kunpeng-migration`。

以下内容对应 `go-mig-v7` 分支当前实现（目录 `migration/source-migration/go-kunpeng-migration/`）。

## 1. 设计原则

- 源码只读与补丁交付：原始目录 `SOURCE_ROOT` 全程只读，所有修改、编译和测试都在工作副本 `$WORK_DIR/source` 内完成，交付时校验原码基线并导出干净的 `migration.patch`。
- 双架构共存：所有改动通过 `//go:build` 与 `// +build`（兼容 Go 1.16+）或构建配置隔离，不破坏 `amd64` 编译，不顺带改写无关 Go 语法。
- 汇编不降级：除语义判定为硬件探测的 `hw-probe` 外，存在可迁移 `amd64` `.s` 文件时必须产出并验证 `*_arm64.s`，禁止回退到纯 Go 或降级为轻量路径。
- 确定性逻辑下沉脚本：环境探测、状态流转、资产匹配、编译转码、回归与发布校验全部由仅依赖标准库的 Python/Go 脚本完成（当前 29 个脚本、约 2.3 万行），模型专注语义理解与代码合成，过程状态统一写入 `reports/migration_state.json`。
- 通用抽象与单机复用：算子资产按算法形态与指令特征组织，不针对具体开源项目写特例；工具统一装到 `/opt/kunpeng-migration/tools/` 并登记到 `/opt/kunpeng-migration/manifest.json`，一台机器只装一次。

## 2. 总体架构

Skill 按「主调度 + 5 个子 Skill + 按需参考文档 + 确定性脚本 + 三库 Plan 9 资产」分层组织。启动时只加载根 `SKILL.md`，子 Skill 与参考文档按阶段和触发条件读取，避免无关资料挤占上下文。

| 模块层级 | 路径 | 职责 |
| :--- | :--- | :--- |
| 主调度与子 Skill | `SKILL.md` 及 5 个阶段子目录 | 定义 6 阶段流程、三条路径约束与按需加载表；子 Skill 分别负责环境准备、依赖分析、源码适配、构建验证和交付汇总 |
| 隔离与状态层 | `migration_workspace.py`、`state_manager.py` | 维护工作副本与原码基线、推进阶段状态机、记录决策与目标清单、执行发布校验和报告渲染 |
| 工具管理层 | `tool_registry.py`、`tool_installer.py`、`host_tool_discovery.py`、`go_toolchain.py` | 探测并按路线自动安装缺失工具，读写机器级登记表 `manifest.json` |
| 静态分析层 | `preflight_scan.py`、`plan9-cfg/`、`plan9_gc_safety.py`、`go_layout_probe.py`、`upstream_c_sniff.py` | 一次只读预检采集主机与项目信息；提取 Plan 9 属性图（CPG）并输出紧凑摘要；探测 Go 结构体真实偏移 |
| 三库资产层 | `asset_registry.py`、`isa_lookup.py`、`assets/plan9-arm64/` | 管理原子库、算子库与优化库，提供 schema 校验、清单统计和按特征匹配 |
| 汇编编译层 | `c2plan9.py`、`asm2arm_build.py` | 主路径用标准 Clang 把 freestanding C 编译为 Go 1.16+ Plan 9 `WORD` 汇编；仅 Sonic Native 路线经 `asm2arm_build.py` 调用定制 LLVM19 与 `asm2arm_tool` |
| 验证与评测层 | `go_verify_gate.py`、`go_dual_build_diff.py`、`plan9_verify_entries.py` | 执行单包快速校验、双构建语义质量差分、全仓分层回归与轻量 ABBA 性能对比 |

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
| 1 环境检测与准备 | 源码只读；可写 `/opt/kunpeng-migration/` 与系统工具 | `preflight_scan.py` 探测 CPU ISA、SVE VL、工具链与构建系统；`tool_installer.py` 按涉及路线自动安装并登记缺失工具，随后复检 | `preflight.json`、`tool_install_report.json`、`environment_check_report.md`、`stage_1_pending_items.md` |
| 2 依赖分析与静态评估 | 全程只读，不试编译、不下载 | 复用 `preflight.json` 静态盘点外部模块、CGO、vendor 二进制、Plan 9 汇编、构建标签、生成器与 testdata；`hw-probe` 按语义识别并记录同包 `!amd64` Go 实现证据 | `dependency_analysis_<项目名>.md`、`stage_2_pending_items.md`、`stage_2_switch_list.md`、`stage_2_analysis.json` |
| 3 汇总确认与锁定路径 | 可改工作副本依赖配置 | 合并阶段 1/2 待确认项一次阻塞问清；按需补装工具；逐项确认后通过 `state_manager.py switch` 完成依赖切换、校验或回滚；调用 `confirm` 锁定路径 | `migration_state.json`、`kunpeng_confirmed.md` |
| 4 源码适配与按包优化 | 只改工作副本 `$WORK_DIR/source` | 按条件运行 AI Migration Tool 扫描 CGO/C/C++；修复构建配置、纯 Go 加速标签（`accel-tag`）和负向标签互斥使基线编译通过；随后按包串行迁移与快速校验，每包提交副本内 git 检查点 | `*_briefs.md`、`*_arm64.s`、`*_arm64.go`、`dual_build_diff.json`、包级检查点 |
| 5 全仓回归与验收 | 只改工作副本与 `$WORK_DIR/build/` | 清理临时探针，跑 1 次全仓 `go_verify_gate.py repo` 与 1 次轻量 `quick-verify` ABBA；调用 `state_manager.py gate` 做发布校验 | `repo_gate_receipt.json`、`build/verify/abba/final/results.json`、`migration_state.json` |
| 6 报告、补丁与交付 | 只读源码副本，导出到 `$WORK_DIR/reports/` | `state_manager.py render` 确定性生成三份报告；`migration_workspace.py patch` 校验原码未变并导出补丁与 C 源清单；闭合阶段 6 后刷新耗时并按固定格式回复 | `migration_summary_report.md`、`plan9_operator_optimization_report.md`、`user_decisions.md`、`migration.patch`、`csrc_manifest.json` |

阶段 3 `confirm` 根据项目特征与用户选择锁定以下三条路径之一，后续阶段不得私自改道：

- `perf-kernel`：存在可迁移 `amd64` `.s` 文件，或含生成器但用户选 Skill 内置方案。阶段 4 先用 `prioritize` 做静态排序，再由单 Agent 按包串行（`next-batch --max-parallel 1`）匹配三库资产并通过 `c2plan9.py` 直出单档位 `*_arm64.s`。
- `generator`：项目含 `avo` 或 Sonic Native 且用户选沿用原生成器。`avo` 对标有 `generated_by == avo` 的文件重新生成；Sonic Native 按 JIT/SL 核对结论用 `asm2arm_build.py` 从 C 源生成，严禁读取其 `amd64` 汇编。同仓其余手写 `.s` 仍走三库资产与 `c2plan9.py`。
- `lightweight`：纯 Go 项目或仅含静态 `hw-probe`（无任何可迁移计算 `.s`）。阶段 4 修复构建标签并完成基线构建后直接进入阶段 5。

项目含独立 `.c`/`.cpp` 源码（非 Go 内嵌 CGO）或需适配的 Sonic Native C 源时，阶段 4 将对应文件隔离复制到 `$WORK_DIR/cpp-tasks/`，委托同级 `cpp-kunpeng-migration` 产出补丁，经路径白名单校验后合入工作副本。

## 4. 核心机制

### 4.1 路线裁剪与工作空间隔离

任务目录固定在 `/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks/<项目名>-<时间戳>`。初始化时，Git 项目只纳管受控文件，非 Git 目录遍历复制并排除 `.git`、IDE 与 Agent 目录；副本建独立 Git 仓库记录基线，Go 构建缓存放在 `$WORK_DIR/build/`。

工具判定与自动安装以 `environment-prepare/assets/route-tools.json` 为单一配置。阶段 1 全量探测主机环境，再按预检识别的 `involved_routes` 裁剪安装计划，只补齐基线工具和当前涉及路线所需的工具。例如纯 Go 或纯 Plan 9 汇编项目会自动跳过 AI Migration Tool。

涉及路线共六类：`plan9-asm`、`cgo-embedded`、`cpp-delegation`、`generator-avo`、`generator-sonic-native`、`lightweight-only`。
自动装不上的项（Sonic Native 定制工具链、SVE VL、非 arm64 主机、同级 C/C++ Skill 缺失等）写入 `stage_1_pending_items.md`，留到阶段 3 统一确认。

### 4.2 CPG 摘要与三库 Plan 9 资产

直接把数千行 `amd64` Plan 9 汇编塞进模型上下文容易漏细节。阶段 4 先用 `plan9-cfg`（独立构建的 Go 1.23+ 提取器与 Python 数据流分析）解析 `.s` 和 Go 声明，构建属性图并浓缩为 `*_briefs.md`，模型只读摘要，不整份读取大 `.s` 或 `cpg.json`。

摘要同时运行 `plan9_gc_safety.py` 检查指针写入，命中 `GC SAFETY ALERT` 时将指针写操作留在 Go 层，避免绕过写屏障。汇编需要访问 Go 宿主结构体字段时，先用 `go_layout_probe.py` 经 `reflect.TypeOf` 生成临时探针测出真实偏移与对齐，不再手工换算偏移表。

`assets/plan9-arm64/` 分三层组织，下表数量取自 `asset_registry.py catalog --json`：

| 资产层 | 目录 / 文件 | 当前规模与内容 | 作用 |
| :--- | :--- | :--- | :--- |
| 原子库 `atoms` | `isa-mapping.csv`、`primitives/`、`abi-patterns/` | 527 条 amd64→ARM64 指令映射、9 组 freestanding C99/ACLE 原语头、7 套 ABI0 与缓存同步模板 | `isa_lookup.py` 按需查指令；`c2plan9.py` 自动 `-I` 挂载原语头；短叶汇编参照 ABI0 模板编写 |
| 算子库 `operators` | `operators/*.json` | 150 份算子契约 JSON（101 个 kernel、30 个 skeleton、19 个 backlog；覆盖加解密与存储 58、数值向量 42、编解码解析 28、压缩 22） | `brief.py` 与 `asset_registry.py match` 自动完成语义匹配与默认档位推荐 |
| 优化库 `optimizations` | `kernels/`、`skeletons/`、`playbooks/`、`BACKLOG.md` | 101 套多档位独立 C 内核、30 套参数化循环骨架、56 篇领域调优手册与待补齐台账 | 命中 `standard-kernel` 直接编译；复杂状态机套用骨架与手册；未命中时结合纯 Go 回退与原语合成 C |

按匹配结论，每个函数落入四类处理之一：命中独立内核直接用 `default_tier` 编译；命中循环骨架则填充参数化模板；`<= 45` 行无循环短叶参照 `abi-patterns/` 写出紧凑 ARM64 Plan 9 `.s`；未命中时结合纯 Go 实现、CPG 和原语头写出 freestanding C 再编译。

### 4.3 基于标准 Clang 的 `c2plan9.py` 编译链

Go 1.16 到 1.26 的 `cmd/asm` 不支持 SVE 助记符，也缺少变长移位与部分常量池寻址支持。`c2plan9.py` 用系统标准 Clang 和 `objdump` 完成 C 到 Plan 9 汇编的编译，不依赖定制编译器或反编译器：

1. 编译隔离：以 `-O3 -ffreestanding -fno-builtin -fno-stack-protector -mno-outline-atomics -fno-jump-tables` 及 `-ffixed-x28/-x18/-x30` 编译 C 源，自动附带 `atoms/primitives/` 头路径。
   SVE 采用 `-march=armv8-a+sve` 的 VLA 写法，由谓词指令推进长度，不写死固定向量宽度。
2. 安全校验与栈帧翻译：直接拒绝 `BL`/`BLR`/`SVC`/`BRK`、外部重定位及对 `x28`（Go `g`）、`x18`、`x30` 的修改（`x29` 仅允许成对保存与恢复）。
   栈指针调整翻译为原生 Plan 9 `SUB/ADD $N, RSP`，维持 Go 运行时 `pcsp` 表完整（512B NOSPLIT 预算内）；常量池转为 `DATA`/`GLOBL RODATA`，分支转为原生 Plan 9 分支，多返回点统一跳向尾声。
3. 编码与校验：其余数据、NEON、SVE、CRC 和加解密指令经 `clang -c` 与 `objdump -d` 批量转为带汇编注释的 `WORD $0x...`，生成带 Go 1.16+ 双构建标签的 `*_arm64.s`，并用 `go tool asm` 校验语法。支持 `--batch` 一次编译多变体并合并输出。

使用中有两项明确的工具边界：`c2plan9.py` 包装层最多直接返回 2 个标量寄存器值（slice 等复合返回改为结构体或输出指针参数）；`go_layout_probe.py` 仅接受可用 `T{}` 实例化的结构体类型，不接受命名标量类型。

所有中间 C 源码统一存放在 `$WORK_DIR/build/csrc/`，不得留在 Go 包目录下。阶段 6 导出补丁时，`migration_workspace.py patch` 同步把这些 C 源归档到 `reports/csrc/` 并写出 `reports/csrc_manifest.json`（含文件哈希、batch 清单与再生命令），保证产物可复现。

仅当项目含 Sonic Native JIT/SL Loader 且阶段 3 选定 `sonic-native` 时，才启用 `asm2arm_build.py`。工具链由上游仓库 `scripts/build_tool.sh` 安装到统一目录，编译前先实测并确认目标机 SVE VL（字节），显式传入 `--vl=<bytes>`，且保持原入口的 JIT 或静态链接模式不静默互换。

### 4.4 分层验证、双构建差分与排错收敛

为避免阶段 4 反复跑全仓竞态测试拖慢进度，验证拆成四层，并配排错收敛保护：

- 单包快验（阶段 4）：每包改造完只跑 1 次 `go_verify_gate.py pkg --stage quick`，检查 `arm64`/`amd64` 编译、包内 `-short` 单测、双构建标签与 `.abi0` 导出符号。缺测试覆盖时可按需调用 `render-guard`（`PROT_NONE` 保护页防越界）、`render-diff`、`render-bench` 补齐。
- 双构建差分（阶段 4）：优化内核允许与纯 Go 输出逐字节不同（如压缩码流），验收口径为双侧功能正确且质量不退化。`go_dual_build_diff.py` 分别用候选标签和基线标签（默认 `noasmtest`）跑同一命令，要求退出码均为 0 且指标变化不超过 `--max-regression-pct`；仅严格等价入口加 `--require-identical`。
- 全仓回归（阶段 5）：`go_verify_gate.py repo` 只跑 1 次，按 `MemAvailable` 计算 `-p` 并发上限（全量 `GB // 6`，`-short`/`-race` 为 `GB // 3`，上限 4 且不超过核数）；对无 `--- FAIL:` 的 `signal: killed` OOM 包自动降到 `-p 1` 重试。
  顺序覆盖双架构 `build`/`vet`、arm64 全量单测、`-short -race`、负向回退标签（不叠 `-race`）与旧版 `compat_go` 兼容构建（环境存在时），签发 `repo_gate_receipt.json`。
- 轻量 ABBA 验收（阶段 5）：`plan9_verify_entries.py quick-verify`（默认 3 轮、50ms、预算 45s）同机交替运行基线与候选基准，支持 `--entry-tests`/`--entry-benchmarks` 按入口指定范围及 `--baseline-tags` 保留双架构标签互斥。
  多批合并时校验 `mode`/`rounds`/`benchtime` 一致；小于 128B 的小输入退化超过 3% 时，须补长度阈值分派（`--cutoff-applied`）或登记豁免原因。
- 排错收敛保护：报错先查速查表（`build-error-quickfix.md`），未命中再按索引分段读取案例库，并经 `state_manager.py fix` 记录摘要、根因与动作。同一错误摘要累计 3 次或总修复超过 20 条时，停止自动重试并请求人工介入。

## 5. 能力边界

### 脚本门禁强制保证项

以下条件由 `state_manager.py gate` 与 `migration_workspace.py patch` 自动核查，任一项不满足即阻断放行或补丁导出：

- 阶段 3 路径已锁定，阶段 1/2 全部待确认项已有用户决策，所有依赖切换项状态为 `verified`；存在可迁移 `.s` 时拒绝 `lightweight`。
- 全部 `required_targets`（有 `!amd64` Go 实现证据的 `hw-probe` 除外）与 `accel_tag_targets` 均已完成；每个迁移目标具备生成器溯源、非空 `operator_id`、修复记录或 `--fix-note`、`.abi0` 验证和 Go 1.16+ 双构建标签。
- 全仓 `repo_gate_receipt.json` 通过，已改造核心入口存在通过的 `build/verify/abba/final/results.json` 记录且选定档位一致。
- 存在 `c2plan9` 入口时已生成 `reports/csrc_manifest.json`；存在人工实测的 `reports/eval_report.json` 时，其协议字段、官方对照路径与对照行口径通过校验。
- 工作副本内无未隔离的 x86 CGO intrinsics 残留、无非 CGO 目录遗留 `.c` 文件、无临时探针或调试测试文件、无 `CONTINUATION_NOTES.md`；通过环境变量启用过 `--allow-partial` 时拒绝闭合阶段 6。
- 原始 `SOURCE_ROOT` 与起始基线逐字节一致，`migration.patch` 在基线副本上可干净应用；放行后复评须显式传 `--rerun`，阶段 6 闭合后补渲染须显式传 `--allow-late-render`。

### 当前不保证项

- x86 真机运行回归：在鲲鹏 ARM64 主机上只对 `amd64` 做交叉编译和 `go vet`，无法运行 `amd64` 单测，交付后需在 x86 机器拉取独立副本打补丁验证。
- 私有依赖与离线未核实模块：静态分析无法访问受限私有仓库，证据不足的模块标为「未知待验证」，需在阶段 3 由用户提供本地路径或确认处理策略。
- 非 ARM64 主机的实测覆盖：运行在 `x86_64` 主机上时无法执行 ARM64 真机测试、ABBA 实测与 AI Migration Tool 扫描，只能完成静态适配与交叉编译，报告会逐项列出未实测项。
- 对标官方 ARM64 实现的横向评测：Skill 只对比同仓基线与迁移候选；若需输出与官方 ARM64 实现的性能比值（`reports/eval_report.json`），须基于真实官方源码树实测填写，缺数据时不生成该文件，不做估算。
