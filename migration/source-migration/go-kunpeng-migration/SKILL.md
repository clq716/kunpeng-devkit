---
name: go-kunpeng-migration
description: 当用户需要把 Go 项目从 x86 迁到鲲鹏或其他 Linux ARM64、修复 aarch64 编译与构建标签问题、或为 x86 汇编和 CGO 补齐并优化 ARM64 实现时使用本 Skill（只说迁到 ARM 或提升 ARM64 性能也触发）。不适用于纯 C/C++、Java、SQL、Docker 镜像迁移与非 Linux/arm64 平台。
license: MulanPSL-2.0
compatibility: 需要 Linux/arm64（鲲鹏）目标环境（或具备 Go 交叉编译能力）、Go、标准 Clang + objdump（供 `c2plan9.py` 编译转化 Plan 9 汇编）、Python 3.9+ 与 git；涉及 CGO 需 GCC 与 AI Migration Tool（`ai-migration`）；仅当项目使用 Sonic Native 专有链时才需定制 LLVM19 与 `asm2arm_tool`。
metadata:
  author: Kunpeng DevKit
---

# Go 项目鲲鹏（ARM64）迁移与优化 Skill

## 基本原则

1. 双架构兼容与补丁隔离：用 `//go:build` + `// +build`（兼容 Go 1.16+）或构建配置隔离修改，不破坏 `amd64`；严禁混入无关 Go 语法糖重构（如 `min()`/`for range N`）。
2. 原始源码只读，补丁交付：全程不得修改 `SOURCE_ROOT`，只在 `WORK_DIR/source/<源码目录名>` 工作副本内修改验证，收尾导出 `$WORK_DIR/reports/migration.patch`（见 [migration-workspace.md](references/migration-workspace.md)）。
3. 强制 ARM64 汇编改造，禁止 Go 源码回退：除 `hw-probe` 外，存在可迁移 `amd64` `.s` 必须产出并验证 `*_arm64.s`，严禁降级为 `lightweight` 或把可迁移 `.s` 标为 `pure-go-fallback`、`pure-go-verified`、`na`。唯一例外是按性能理由交付纯 Go：`perf-first` 交付策略、全区间退化的 ABBA 回执、人工签收三把锁缺一不可，经 `state_manager.py entry --route perf-justified-pure-go` 登记。Sonic Native 作用域文件不在此列，其 arm64 产物由 `asm2arm_tool` 从 C 源码生成（见 [native-loader-migration.md](source-migration-scan/references/native-loader-migration.md)）。
4. 阶段 1 自动补齐工具、阶段 2 只读：阶段 1 由 `tool_installer.py` 自动安装并登记到机器级登记表；阶段 2 只做静态分析，严禁试编译、运行探针、下载依赖或改动工作副本；需用户决策的项汇总到阶段 3 一次问清，确认后再切换依赖。
5. 单层快速验证：阶段 4 每包只运行 1 次 `pkg --stage quick`；差分预言机对同一入口默认最多 3 次失败尝试，候选文件变了才计一次，用完返回退出码 3 并停机转人工；阶段 5 只运行 1 次全仓 `repo` 与 1 次 `quick-verify` ABBA，退化时调优后带 `--retune-of` 重测 1 次。严禁对负向标签叠加 `-race`。
6. 三库与受控生成：阶段 4 由 `scripts/plan9-analysis/plan9_analyzer.py` 提取源端证据，`scripts/plan9_match.py` 调用 `scripts/asset_registry.py` 匹配 `assets/plan9-arm64/` 三库。名称、ISA 与指令特征只用于召回；只有适用性为 `full` 的直出层内核，以及经 `scripts/plan9_adopt.py` 在目标机对拍认定的内核可直接编译，`partial` 只绑定有证据的区域，`insufficient` 必须补证，`incompatible` 不得使用，`References` 行的参考层未经认定只供改写 C，不得当整核直接编译；其余入口由标准 Clang 配合 `scripts/c2plan9.py` 把经 `scripts/plan9_plan.py materialize` 校验的 C 编译为 Go 1.16+ Plan 9 `WORD $0x...`。严禁手改机器码或栈元数据，严禁跳过计划校验另写未登记的整核。
7. 按包串行与交付检查：阶段 4 由单 Agent 在 `$PROJECT_ROOT` 内按包串行推进（`next-batch --max-parallel 1`），严禁派发子 Agent 并行修改；严禁生成 `CONTINUATION_NOTES.md` 或使用 `--allow-partial`（仅 `KUNPENG_MIGRATION_ALLOW_PARTIAL=1` 时生效，用过之后阶段 6 闭合会被拒绝）。
8. 按需加载、保持通用、不在 Skill 内嵌自测：参考文档按触发条件读取，禁止启动时批量预读。

## 工作目录约定

```bash
SKILL_DIR=<本 Skill 根目录绝对路径>
SOURCE_ROOT=<原始项目绝对路径>
TASKS_ROOT=/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks
TASK_ID="$(basename $SOURCE_ROOT)-$(date +%Y%m%d-%H%M%S)"   # 同名目录已存在时追加 -2、-3
WORK_DIR="$TASKS_ROOT/$TASK_ID"
PROJECT_ROOT="$WORK_DIR/source/$(basename "$SOURCE_ROOT")"   # 副本保留源码目录名，即真实项目名
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" init --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/state_manager.py" init --work-dir "$WORK_DIR" --source-root "$SOURCE_ROOT" --task-id "$TASK_ID"
mkdir -p "$WORK_DIR"/{downloads,build,logs,scan}   # init 只建 reports，其余目录需手工创建
```

全程只在任务目录内修改（原则 2）；缺少写权限时按 [exception-handling.md](references/exception-handling.md) 反问确认可写目录。**任务复用**：执行 `init` 前先扫描 `$TASKS_ROOT/*/reports/migration_state.json`，存在 `source_root` 相同且阶段 1–6 未结束（无 `end`）的任务时，先询问用户继续原 `taskId`（`taskId` 写在状态文件里，中断恢复以它定位 `WORK_DIR`）还是新建。`init` 遇到已存在的工作副本会拒绝并提示 Resume，严禁删除或重建旧工作副本。

## 整体流程（6 阶段 + 三条路径）

每个阶段开始与结束各登记一次 `state_manager.py phase --phase <n> --event start|end`；重复登记不改动已生效的起止时间，返工耗时计入当时所在阶段。命令在子 Skill 里，这里只列入口、产物与硬约束。

### 阶段 1：环境检测与准备（[environment-prepare/SKILL.md](environment-prepare/SKILL.md)）

探测（含 Go 模块代理原始值与 3 秒只读探针，离线可加 `--no-network-probe`）→ `tool_installer.py` 自动安装并初始化共享 `gomodcache` → 复检后按项目实际的 Go 版本与 CGO 重扫，取预检选出的 `host.tools.project_go` 作为 `PROJECT_GO`，后续 `--go` 一律用它。本阶段严禁试编译、运行项目探针或改动工作副本；返回 `no_go_sources` 时按 [exception-handling.md](references/exception-handling.md) 中止确认。

### 阶段 2：依赖分析与静态兼容性评估（[dependency-analysis/SKILL.md](dependency-analysis/SKILL.md)）

`--from-json` 复用阶段 1 结果，不重复扫描。命中 `kunpeng_confirmed.md` 的依赖只进待切换清单，缺该文件先从[模板](dependency-analysis/assets/kunpeng_confirmed_template.md)复制。

### 阶段 3：汇总待确认项与条件确认

1. 先运行 `go_verify_gate.py baseline --phase early`，在切换依赖之前编译一次原项目；没有待迁移的 Plan 9 汇编时自动跳过。它必须在提问和切换依赖之前结束，随后把 `--phase prewarm` 放到后台，不等它。用法与结果处理见 [early-build.md](references/early-build.md)。阶段 3 只记录 ARM64 编译错误，严禁在此修源码。
2. 合并各阶段的 `*_pending_items.md`（提前构建失败时有阶段 3 的一份），逐条读取 `- id:`、`question`、`options`，用 `state_manager.py decision` 逐项登记。只要存在待确认项或 `project.routing.confirmation_blockers` 非空，就用阻塞提问工具一次问清（单次最多 4 个 question，超出分批），严禁提供纯 Go 回退选项；`confirmation_blockers` 每一项都必须有决策。
3. 补齐阶段 1 装不上的工具并刷新预检：路线变了先重跑 `tool_installer.py` 再重跑预检，仍装不上的按加载表手动安装；更换版本或构建条件后必须重新确认并重新提取。严禁用 `--stage-reports all`：它会覆盖阶段 2 的 `stage_2_switch_list.md`、`dependency_analysis_<项目名>.md` 与模型追加的待确认项。
4. 依赖切换（`stage_2_switch_list.md` 有命中项时）先读 [kunpeng-confirmed-write.md](dependency-analysis/references/kunpeng-confirmed-write.md)，按 `plan`（先备份）、`record`、`verify` 逐项执行，失败写 `reports/switch_failures.txt` 并可 `rollback`。未取得用户逐项确认不得执行任何切换命令。
5. `state_manager.py confirm --preflight "$WORK_DIR/reports/preflight.json" [--decision generator_route=...]` 锁定路径；必需工具未就绪且未登记显式跳过时返回退出码 2，先补装登记并重跑预检。经用户确认的路线优先于目标仓库 `AGENTS.md` 的默认约定，阶段 4 及后续阶段严禁未经确认私自切换路径。

- `perf-kernel`（含手写 `.s`，或选 `generator_route=skill-builtin`）：阶段 4 按包经三库 + `c2plan9.py` 直出单档位 `*_arm64.s`，严禁改跑 `avo`。
- `generator`（含 `avo` / Sonic Native 且选 `avo|sonic-native`）：阶段 4 生成器产物按原路线生成，其余手写 `.s` 仍走三库 + `c2plan9.py`。
- `lightweight`（纯 Go 或仅含 `hw-probe`）：阶段 4 只修构建标签并完成基线构建。三者都接阶段 5、6。

### 阶段 4：源码适配与按包优化（[source-migration-scan/SKILL.md](source-migration-scan/SKILL.md)）

按 4.0 → 4.1 → 4.2 → 4.3a / 4.3b 推进。Plan 9（`required_targets` + `entry`）、Sonic Native（`sonic_native_targets` + `sonic-entry`）与 C++ 委托（`delegations` + `delegation`）各记独立台账，阶段 5 `gate` 按工作流分片校验（公共项、Plan 9、Sonic Native、C++ 委托），任一工作流不合格整仓不放行，互不替代。

#### 4.0 入口摸底（probe）

阶段 3 依赖切换后先运行 `go_verify_gate.py baseline --phase probe`，确认 amd64 默认构建不退化；源码、依赖和 Go 版本自提前构建后没有变化时直接沿用。失败时按回执的 `failure_origin` 处理：`dependency-switch` 核查或回滚依赖切换，`project` 是原项目自身的问题，不回滚。`network_timeout`/`dependency_auth` 退出码 2 先按环境故障处理；`arm64` 主机 CGO 项目缺交叉编译器时 amd64 步骤记 `skipped_cgo_cross`，不阻断。

#### 4.1 扫描、独立 C++ 委托与 CGO/标签适配

预检 `routing.ai_migration_required` 为 true 时必须执行 AI Migration Tool 扫描，阶段 3 已记录 `env_ai_migration=skip_ai_migration` 时按子 Skill 手工核查；独立 C/C++ 与需适配的 native C 委托 `cpp-kunpeng-migration`，合入后用 `state_manager.py delegation --purpose standalone_cpp|sonic_native_c_adapt --applied-file <相对路径> --status applied` 登记；修复 CGO、构建配置、`missing_arm64_accel_files` 与负向标签互斥。

#### 4.2 适配后基线（ready）

运行 `go_verify_gate.py baseline --phase ready`；无纯 Go 回退的已登记 `amd64-only` 目标包仅报 `missing function body`/`build constraints exclude all Go files` 时按包记 `expected_missing_asm` 放行，Sonic Native 目标包另放行未混入 `syntax error`、`cannot find package`、`redeclared` 与 `cgo:` 的 `undefined:`（回执 `expected_missing_asm_details` 的 `reason` 为 `expected_missing_native_codegen`），并验证排除目标包后的非目标包真实编译通过；其他非缺失汇编错误或非目标包报错即阻断。`lightweight` 路径在此闭合阶段 4。

#### 4.3a 生成器路线：Sonic Native（C++ 委托 → 生成）与 avo

按阶段 3 锁定路线先处理生成器产物：Sonic Native 先登记 `delegation` 再用 `asm2arm_tool` 从 C 源码生成，产物用 `state_manager.py sonic-entry --mode SL|JIT ...` 登记，其 C 源码严禁参考 amd64 汇编；`avo` 重新生成 `*_arm64.s`。
Sonic Native 的产物模式（JIT 或 SL）取阶段 3 确认的 `dep_sonic_native_mode`，不得先用另一种模式试跑。

#### 4.3b Plan 9 逐包迁移

`perf-kernel` 路径先运行一次 `state_manager.py prioritize --work-dir "$WORK_DIR"`，再循环下面这一条命令，直到 `status` 为 `idle`：

```bash
python3 -B "$SKILL_DIR/scripts/plan9_deliver.py" run --work-dir "$WORK_DIR"
```

它先核对 4.0 与 4.2 两份构建回执，缺失、未通过或依赖已变时返回 `run-baseline`，再对一个包依次完成语义提取、库内核试跑、计划草稿、Go 侧接线、受控生成、三种构建、正式差分、单包门禁、检查点提交和按源符号登记。用法与各动作的要求见 [plan9-deliver.md](source-migration-scan/references/plan9/plan9-deliver.md)。

1. 退出码 2 时一次做完 `next` 的所有项再重跑同一命令。`next` 已给出文件、字段、调用位置和要读的文档，不要预先通读其他参考文档或脚本源码。
2. 写 C 以摘要、上下文包和其中的 Go 参考为准，禁止直接照 amd64 汇编逐条翻译；通道 C 先还原并验证标量 C。反汇编参考仅用于非 Sonic Native 文件。
3. 调用方证据、常数与极值结论必须来自实际核对的文件和行号，禁止编造、代签或删字段消除待办。计划被拒时修正计划或 C 源，禁止沿用旧清单、绕过校验或手改生成物。
4. 差分同一入口最多失败 3 次，退出码 3 时停下交用户决定，禁止跳过用例或删除失败用例。矩阵生成不了的签名改用 `render-diff`/`render-float-diff` 手写驱动，量化结果须精确比较；压缩率等质量指标用 `go_dual_build_diff.py`，见 [plan9-operator-workflow.md](source-migration-scan/references/plan9/plan9-operator-workflow.md) 第 3 节。
5. 整文件空探测和混合文件按 [plan9-source-disposition.md](source-migration-scan/references/plan9/plan9-source-disposition.md) 分开核对：证据不足不得豁免，计算入口必须实际交付，禁止改写 AMD64 源码来绕过核验。

### 产物落点

1. `reports/repo_gate_receipt.json` 与 `reports/migration_state.json` 必须存在，前者的 `passed` 与后者的 `gate.passed` 为 true；ABBA 实测汇总到 `build/verify/abba/final/results.json`。
2. 与官方 arm64 的对比写入 `reports/eval_report.json`：official 数字必须来自实测，取不到就不写该文件并在交付回复说明，严禁编造（字段要求见阶段 5 子 Skill）。

### 阶段 5：全仓回归、轻量 ABBA 与验收（[sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md)）

1. 删除残留临时诊断测试（`*_probe_test.go`、`*_debug_*_test.go`、`*_tier_bench_test.go`），运行 1 次 `go_verify_gate.py repo`。
2. 对已改造核心入口运行 1 次 `plan9_verify_entries.py quick-verify`；退化时的重测、披露与三把锁见 [plan9-diff-oracle.md](source-migration-scan/references/plan9/plan9-diff-oracle.md)。
3. `state_manager.py gate` 放行，校验范围见子 Skill；其中按源符号登记的入口须有与当前 `*_arm64.s` 和 C 源一致的生成记录，混合文件的真实交付与已重验查询必须互斥且覆盖全部源符号。放行后复评必须显式传 `--rerun`，`gate` 不生成交付报告。

### 阶段 6：报告、补丁与交付（[migration-summary/SKILL.md](migration-summary/SKILL.md)）

1. `state_manager.py render` 生成交付报告并必须在闭合前执行，`migration_workspace.py patch` 导出补丁，`state_manager.py phase --phase 6 --event end` 闭合（缺报告或补丁时报错）；闭合后补渲染须显式传 `--allow-late-render` 并记入 `delivery.late_render`。最后按子 Skill 的固定结构向用户输出交付回复。

## 按需参考加载表

环境与依赖文档在 `environment-prepare/references/`（另注明者除外）：

| 触发场景 | 文档 |
| :--- | :--- |
| 缺源码路径、非鲲鹏主机、脚本报错或返回空结果（先反问或降级，禁止盲目猜测） | [exception-handling.md](references/exception-handling.md) |
| 阶段 3 提前构建、入口摸底失败的归因、交付命令返回 `run-baseline` | [early-build.md](references/early-build.md) |
| 判断 CGO/依赖/工具链兼容，修改 `kunpeng_confirmed.md` | [environment-prepare/SKILL.md](environment-prepare/SKILL.md)、[dependency-analysis/SKILL.md](dependency-analysis/SKILL.md) |
| 阶段 3 依赖切换、免检清单、版本升级或回滚 | `dependency-analysis/references/` 下的 `kunpeng-confirmed-write.md` |
| 弱网或离线准备工具链、模块缓存、AI Migration Tool | `offline-dependencies.md`、`build-tools-reference.md` |
| 自动安装失败、确认安装位置、手动补装或增改下载源 | `tool-registry.md`、`ai-migration-download.md`、`download-verification.md`、`environment-prepare/assets/tool-sources.json` |
| 项目含独立 `.c`/`.cpp` 源码需委托适配 | `source-migration-scan/references/` 下的 `cpp-delegation.md` |
| `generators.avo` 非空、`sonic_native == true` 或路径为 `generator` | 同目录的 `avo-generation.md`、`native-loader-migration.md` |
| 编译、链接、`-race` 或 Go 1.16 `asm` 报错 | `sourcecode-build-verify/references/` 下的 `build-error-quickfix.md` |
| 速查表未命中的编译、链接或运行报错 | `sourcecode-build-verify/references/migration-cases/` 下的 `generic-kunpeng-migration-index.md`、`version-compatibility-index.md`、`project-specific-index.md` |
| 认领算子缺口 | [BACKLOG.md](assets/plan9-arm64/optimizations/BACKLOG.md) |

Plan 9 专题参考在 `source-migration-scan/references/plan9/`：

| 触发场景 | 文件 |
| :--- | :--- |
| 运行单包交付命令、处理它给出的 `next` | `plan9-deliver.md` |
| 骨架提供唯一 `entry_point`，要验证整个入口并生成适配 C | `plan9-direct-entry.md` |
| 摘要有 `Trial run` 行，要试跑库内核、读回执或处理重叠与极值差异 | `plan9-adopt.md` |
| 三库资产结构、候选适用性与适用条件字段 | `operator-libraries.md` |
| 参考层能否直接用、原语该受控注入还是直接 `#include`、资产维护与晋升 | `plan9-asset-tiers.md` |
| 通道 A/B/C 归属、同族或跨构建 Go 参考能否当预言机、通道 C 标量对拍与签收 | `plan9-channels.md`、`plan9-scalar.md` |
| 字节计数、字节相等、重复填充的整核匹配 | `plan9-byte-count-fill.md` |
| 逐位浮点出现 NaN 位差，要在源端重放运算次序 | `plan9-fp-replay.md` |
| 浮点双输入顺序、标量加乘的站点与广播约束、跨步边界 | `plan9-fp-pair.md`、`plan9-fp-map.md`、`plan9-float-stride.md` |
| 跨函数直接跳转，或结果返回符号地址 | `plan9-external-jumps.md`、`plan9-symbol-address.md` |
| 写 `plan.json`、归并多个源符号、读生成记录、按源符号登记 | `plan9-plan-records.md` |
| 计划校验、受控生成、差分清单报错，确认入口是否仍需迁移 | `plan9-failure-handling.md` |
| 差分失败归因、调优后重测，按性能理由交付纯 Go | `plan9-diff-oracle.md` |
| 短输入比 Go 慢，或入口只处理整块数据 | `plan9-short-input.md` |
| 压缩一类入口的输出允许与原实现不同 | `plan9-round-trip.md` |
| CPU 探测函数是否需要迁移 | `plan9-unused-probe.md`、`plan9-source-disposition.md` |
| 多档位 `.s` 归组、HWCAP 探测、ARM64 阶梯、ABI0 写宽与布局（窄整数或双返回看第 7 节） | `isa-tier-dispatch.md`、`go-runtime-abi.md` |
| 汇编含 `SYSCALL`/`SVC` 或 Linux 系统调用封装 | `linux-syscall-abi.md` |
| 复杂状态机、向量化诊断、栈深、SVE 内核 | `arm64-performance-patterns.md`、`sve-idioms.md`、`assets/plan9-arm64/optimizations/playbooks/*.md` |
| Go 1.16+ Plan 9 `WORD` 编码与 `c2plan9.py` 细节 | `go116-word-encoding.md` |
| 查 amd64→arm64 指令等价写法 | 直接运行 `scripts/isa_lookup.py` 查询 `atoms/isa-mapping.csv`（禁止手翻大表） |

> 跨助手提问约定：交互式提问落到对应助手阻塞工具（如 `AskUserQuestion` / `question` / `ask_question`），不得用纯文本替代交互确认。
