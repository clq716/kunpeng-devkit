---
name: source-migration-scan
description: 当需要改造 Go 项目源码以兼容 Linux ARM64（修复构建配置、build tags 互斥、CGO 架构宏或接入 ARM64 汇编与向量优化）时使用本 Skill（即使只说解决 ARM64 编译报错或补齐汇编也应触发）。不适用于首次环境预检或最终补丁导出。
license: MulanPSL-2.0
compatibility: 需要 Go、标准 Clang + objdump（供 `c2plan9.py` 编译转码 Plan 9 汇编）、Python 3.9+ 与 git；CGO 扫描需 Kunpeng AI Migration Tool（`ai-migration`）；Sonic Native 专用链另见对应参考。
metadata:
  author: Kunpeng DevKit
---

# 阶段 4：源码适配与按包优化

所有修改均在工作副本 `PROJECT_ROOT="$WORK_DIR/source/<源码目录名>"` 中执行，`SOURCE_ROOT` 全程只读，且必须保持 `amd64` / `arm64` 双架构兼容。

## 1. 入口摸底构建

阶段 3 完成依赖切换后，先运行一次 `go_verify_gate.py baseline --phase probe`（`--project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" --go "$PROJECT_GO"`）：amd64 默认构建必须通过；阶段 3 的提前构建仍然有效时直接沿用，不重复构建。失败时按 `failure_origin` 决定回滚依赖切换还是补齐原项目的构建条件（见 [early-build.md](../references/early-build.md)），`network_timeout`/`dependency_auth` 退出码 2 先按环境故障处理（用 `go_verify_gate.py go-env` 核对代理与缓存）。`arm64` 主机 CGO 项目缺 `x86_64-linux-gnu-gcc` 时 amd64 步骤记 `skipped_cgo_cross`，没有 CGO 文件的项目照常构建，无法判定时记 `amd64_inconclusive`，两者都不阻断；`arm64_error_packages` 只作诊断。

## 2. AI Migration 扫描与 C / 构建配置适配

### 2.1 条件执行 AI Migration Tool 扫描（含 CGO / C / C++ 与 Sonic Native 生成链 C 源）

* 读取 `$WORK_DIR/reports/preflight.json` 的 `project.routing.ai_migration_required`：
  - `false`（纯 Go + Plan 9 汇编）：直接跳过扫描（扫描器对 Plan 9 汇编零覆盖），由 Go 工具链、`scripts/plan9-analysis/plan9_analyzer.py` 和 `plan9_match.py` 接管。
  - 若阶段 3 已明确选择 `env_ai_migration=skip_ai_migration`，按确认范围手工核对构建输入及架构相关代码，在交付中记录未运行扫描及其影响。不能把缺少工具视为已确认跳过。
  - 其余 `true`（含 CGO / `.S` / 独立 C/C++ / Sonic Native 生成链 C 源）：按本节定位工具、扫描、读摘要，再按报告的 Rule 项逐条适配 CGO intrinsics（`neon` / `ksl` / `disable`）与内联汇编。生成链 C 源的 Rule 项作为委托 `cpp-kunpeng-migration` 适配与 `asm2arm` 输入准备的规则级证据，扫描范围覆盖 `native/`、`loader/` 等目录。
    - 具体报错可查 [generic-kunpeng-migration-index.md](../sourcecode-build-verify/references/migration-cases/generic-kunpeng-migration-index.md)。
    - 阶段 1 的 `tool_installer.py` 已按 `ai_migration_required` 自动安装；仍缺失时看 `reports/tool_install_report.json` 的失败原因，手动补装参见 [ai-migration-download.md](../environment-prepare/references/ai-migration-download.md)。

### 2.1.1 取工具路径并校验

工具由阶段 1 的 `tool_installer.py` 下载安装并登记，本阶段不下载、不定位：

```bash
AI_MIGRATION_BIN="$(python3 -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["host"]["tools"]["ai_migration"] or "")' "$WORK_DIR/reports/preflight.json")"
[ -n "$AI_MIGRATION_BIN" ] || python3 -B "$SKILL_DIR/scripts/tool_registry.py" list --json   # 查登记表 ai_migration
"$AI_MIGRATION_BIN" porting src-mig --help >"$WORK_DIR/logs/ai-migration-help.log" 2>&1
export AI_MIGRATION_BIN
```

`porting src-mig --help` 通过才算可用。

取不到路径或校验失败时，先看 `reports/tool_install_report.json` 的失败原因，按 [ai-migration-download.md](../environment-prepare/references/ai-migration-download.md) 手动补装并 `tool_registry.py register --key ai_migration --path <ai-migration>`，再重跑预检。

仍不可用则向用户提问（提供已安装路径 / 手动下载 / 中止），门户链接用可点击 Markdown：[DevKit 下载门户](https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew)。

### 2.1.2 扫描与报告汇总

```bash
SCAN_REPORT_DIR="$WORK_DIR/reports/ai-migration-$(date +%Y%m%d-%H%M%S)"
"${AI_MIGRATION_BIN}" porting src-mig \
  -i "$PROJECT_ROOT" -s go,c,c++,asm -b <按阶段 1 主构建系统取值，go mod 传 other> -r all -o "$SCAN_REPORT_DIR"
"${AI_MIGRATION_BIN}" source-migration scan "$SCAN_REPORT_DIR" --work-dir "$WORK_DIR"
"${AI_MIGRATION_BIN}" source-migration read-summary <field> --work-dir "$WORK_DIR"
```

| 参数 | 说明 | Go 项目取值 |
| :--- | :--- | :--- |
| `-i` | 待扫描源码路径 | `$PROJECT_ROOT` |
| `-s` | 源码类型，多值逗号分隔（默认 `c, c++, asm`） | `go,c,c++,asm`；含 Fortran 源文件时显式加 `fortran` |
| `-f` | Fortran 编译器 | 默认 `flang2.5.0.1` |
| `-b` | 构建命令 | 按阶段 1 主构建系统取值 |
| `-r` | 扫描规则 | `all` |
| `-o` | 报告输出路径 | `$SCAN_REPORT_DIR` |

扫描范围：Go 侧只按报告适配**内嵌 CGO 与 GNU `.S`** 的 Rule 项；独立 C/C++ 的扫描与适配委托 `cpp-kunpeng-migration`，按 [cpp-delegation.md](references/cpp-delegation.md) 执行，报告里与独立 C/C++ 相关的条目不在 Go 侧改动。

委托产物合入 `PROJECT_ROOT` 后登记交接记录，`applied` 与 `verified` 至少给 1 个 `--applied-file`：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" delegation \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --purpose standalone_cpp|sonic_native_c_adapt \
  --task-dir "$WORK_DIR/cpp-tasks/<task_id>" --status applied \
  --applied-file <相对 PROJECT_ROOT 的落盘文件> --note "<补丁来源>"
```

该记录按 `(purpose, task_dir)` 幂等更新，同时是阶段 5 工作区洁净检查的 `.c` 白名单与 `gate` 的回流依据：阶段 3 选 `dep_standalone_cpp=delegate` 或 `dep_native_c_delegation=delegate` 时，缺记录或文件未落盘即拦截。

`source-migration scan` 产出 `$SCAN_REPORT_DIR/summary.txt` 与 `$WORK_DIR/reports/devkit_summary.json`；`read-summary` 支持 `rule_categories`、`categories`、`rule_detail_sample`、`all`、`has_rule`、`has <CATEGORY>`。后续步骤统一用 `read-summary` 读摘要，**不得**直接 `cat` 报告 CSV 或内联 `jq`/`awk`。

退出码：`scan` 为 `0` 成功、`1` 环境校验、`2` 无 CSV 或仅有 HTML、`3` 表头不兼容、`4` JSON 输出失败；`read-summary` 为 `0` 条件满足、`1` 参数或文件错误、`2` 字段无效、`11` 无 Rule、`12` 未找到类别、`13` 降级解析格式错误。

硬约束：

- 不得绕过 `ai-migration` 去定位工具包内部脚本，也不得用 `python3` 调用其内部实现。
- `porting src-mig` 起不来（命令找不到、二进制报错、段错误、缺动态库、不支持该子命令）时，回到 2.1.1 重新校验工具架构与 `--help`，**不要**另找扫描可执行文件；仍失败再向用户提问。
- Automake 项目在扫描前必须先跑 `./configure` 生成 `Makefile`，否则扫描不全，此时 `-b` 传 `make`。

### 2.2 构建配置与 Build Tags 互斥修复（使基线构建通过）

1. 构建配置：按需补齐 `Makefile` / `.bazelrc`（`--platforms=@io_bazel_rules_go//go/toolchain:linux_arm64`）或 Blade（确保支持 arm64，建议 `>= 3.0`）。
2. 复核纯 Go 加速标签候选（`missing_arm64_accel_files`，人工复核）：核对 `preflight.json` 两端 `amd64_active`/`arm64_active`（null=待复核）；共享纯 Go 实现补齐 `arm64` 并实测正反构建后 `state_manager.py accel-tag --path <文件> --status done`；同包已有另一份 arm64 声明（如 `386 || amd64` 配同名 `arm64` 文件）则保留原标签，`--status skipped --note <活动文件、另一实现、验证命令、依据>`，计算入口验收独立执行。
   - 重扫后重新确认。确认的构建条件相同时保留历史项并按当前源码重验，条件改变时全部重新登记。重复路径、未判明的活动性和已修改的跳过项均不得通过。
   - 正例（Good）：`386 || amd64` 已有 `arm64` 同名声明 → `skipped` 留痕、范围不变；反例（Bad）：补 `|| arm64` 致两端符号重复、arm64 构建失败；未登记路径严禁创建项。
   - 严禁改写无关纯 Go 文件（如引入 `min()` / `for range N`）。
3. 负向标签互斥（强制）：
   - 按 `preflight.json` 的 `build_tags` 逐包核对。沿用确认的构建环境与基础标签，对默认及每个相关负向标签分别运行 `"$PROJECT_GO" list -json <包>`，比较 `GoFiles`、`SFiles` 和声明。一个包用 `noasm`，另一个可能只响应 `purego`。
   - 按实际选择给静态分析指定 `--baseline-tag`。不得据此改写已确认的构建上下文、查询资格或交付验证标签。选中同一实现时不能声称已有独立基线。
   - 新增 `*_arm64.go` / `*_arm64.s` 必须写等价的双兼容头，保留包内原有回退条件并支持 `noasmtest`。仅有这一项时使用 `//go:build arm64 && !noasmtest` 与 `// +build arm64,!noasmtest`。回退条件须排除所有仍选用原实现的构建。无体声明与对应汇编必须同时生效或同时排除。
   - 含括号或逻辑或的标签由生成器调用 PATH 中 Go 1.17+ 的 `gofmt` 转换。保留全部旧式约束行，用 `go vet` 核对。缺工具或无法等价转换时停止生成，不得直接替换运算符。例如 `a && (b || c)` 对应两行 `// +build a` 和 `// +build b c`，不能写成 `// +build a,(b c)`。
   - 若还支持 `noasm`，实现条件应再加 `&& !noasm`，旧式行同步加 `,!noasm`，回退也要保留 `noasm` 分支。不得误排除同文件内其他入口。
   - 若项目曾用 `!arm64` 整体禁用 arm64，逐文件剥离纯 Go 文件中的 `!arm64`，保留范围外 OS 约束（如 `darwin/arm64`）。
4. 快速互斥核查由第 3 节 `go_verify_gate.py baseline --phase ready` 统一按包验证默认与负向标签构建，不要另写裸 `go build` 命令；确认每个入口恰有一个实现。
   - 正例。AMD64 始终选用原实现，ARM64 只在未设 `noasmtest` 时启用，则原 `!amd64` 回退改为 `!amd64 && (!arm64 || noasmtest)`。仅在这两端都受 `!noasmtest` 控制时使用 `(!amd64 && !arm64) || noasmtest`。
   - 反例。AMD64 不受标签控制时使用后一条件，加标签会重复定义。只写单行 `//go:build arm64` 会被 Go 1.16 忽略，且与 `noasmtest` 冲突。不得顺手把无关 Go 循环改写为 `for range N`。

## 3. 适配后基线构建

第 2 节适配完成后运行 `go_verify_gate.py baseline --phase ready`（`--project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" --go "$PROJECT_GO"`，按需 `--neg-tag`）。

- 无纯 Go 回退的已登记 `amd64-only` 目标包（手写 `.s`、`avo` 或 `sonic-native` 作用域 `.s`，无同臂实现、非 `hw-probe` 且无纯 Go 回退）在 arm64 构建仅报 `missing function body` 或 `build constraints exclude all Go files` 时按包记 `expected_missing_asm` 放行；排除目标包后的其余业务包须真实编译通过。
- Sonic Native 目标包（`project.generators.sonic_native` 为真，`project.file_ownership.sonic_native_asm` 所在目录与 `/native/`、`/loader/` 作用域下无纯 Go arm64 回退的包）另放行缺生成符号的 `undefined:` 诊断，前提是未混入 `syntax error`、`cannot find package`、`redeclared` 或 `cgo:`；其余诊断规则不变。
- 回执 `expected_missing_asm_details` 逐包给出 `reason`：`expected_missing_native_codegen`（Sonic Native 目标包缺生成产物）或 `expected_missing_asm`（Plan 9 目标包缺汇编实现）；`expected_missing_asm_packages` 仍只是包名列表。
- 正例：目标包仅缺汇编实现或生成产物且非目标包全部通过，回执 `ready_for_asm=true`、退出码 0。
- 反例：非 Sonic Native 目标包混入 `undefined:`、类型/语法错，或非目标包报错；整包记入 `unexpected_error_packages`，退出码 1，严禁放行。
- `network_timeout`/`dependency_auth` 退出码 2，先用 `go_verify_gate.py go-env` 核对代理与缓存。`lightweight` 路径在此闭合阶段 4 并进入阶段 5。

## 4. 生成器与 Plan 9 逐包迁移

### 4.1 按阶段 3 锁定的路径处理生成器

按阶段 3 写入 `migration_state.json` 的 `track` 和 `decisions.generator_route` 执行（该选择优先于目标仓库 `AGENTS.md` 的默认约定，严禁未经确认擅自切换路径）：
* `generator_route == sonic-native`：按 [native-loader-migration.md](references/native-loader-migration.md)（入口与强制约束；阶段 1–3 与工具链准备见 [native-loader-prepare.md](references/native-loader-prepare.md)，编译调用与验证交付见 [native-loader-build.md](references/native-loader-build.md)）处理 Sonic Native 专有配置。Sonic Native 作用域内的 amd64 `.s` 与机器码不进 4.2 节，产物一律由 C 源码经 `asm2arm_tool` 生成；仅与 Sonic Native 无关的手写 `.s` 走 4.2 节三库算子与 `c2plan9.py`。JIT 与 SL 的选择以阶段 3 确认的 `decisions.dep_sonic_native_mode` 为准，判别标准与例外流程见 [native-loader-prepare.md](references/native-loader-prepare.md) 第 1.1 节，不得先用另一种模式试跑。顺序固定：先按 `dep_native_c_delegation` 完成 C++ 委托并用 `state_manager.py delegation --purpose sonic_native_c_adapt --status applied` 登记，再生成，产物用 `state_manager.py sonic-entry --pkg <包> --symbol <符号> --mode SL|JIT --status done --output-file <相对路径>` 登记进独立台账 `sonic_native_targets`；缺委托记录时 `sonic-entry` 直接拒绝，`gate` 按该台账独立校验。
* `generator_route == avo`（且 `track == generator`）：按 [avo-generation.md](references/avo-generation.md) 对 `generated_by == avo` 目标重新生成 `*_arm64.s`；同仓非 `avo` 手写 `.s` 仍进 4.2 节三库算子与 `c2plan9.py` 流程。
* `generator_route == skill-builtin`（或无生成器、`track == perf-kernel`）：所有可迁移 `.s` 直接走 4.2 节三库匹配与 `c2plan9.py` 流程，保持原 `*_amd64.s` 不动，新增独立的 `*_arm64.s`，严禁擅自运行 `avo`。

### 4.2 Plan 9 汇编迁移与优化（按热度顺序推进）

第 3 节 baseline ready 通过后（`lightweight` 路径已在第 3 节闭合阶段 4）：
- `perf-kernel` 路径：
  - 执行 `state_manager.py prioritize --work-dir "$WORK_DIR"` 完成静态优先级排序（必要时再按需采 `profile` 排序，严禁为省事剪枝目标回退纯 Go；按性能理由交付纯 Go 只走主 Skill 原则 3 的三把锁）。
  - 由单 Agent 在工作副本内按包串行循环[单包交付命令](references/plan9/plan9-deliver.md)，直到 `status` 为 `idle`：

    ```bash
    python3 -B "$SKILL_DIR/scripts/plan9_deliver.py" run --work-dir "$WORK_DIR"
    ```

    退出码 2 时做完 `next` 的全部项再重跑。它沿用 `plan9_plan.py materialize`、`c2plan9.py`、`go_oracle.py verify`、`go_verify_gate.py pkg --stage quick` 与 `state_manager.py entry` 的全部校验，不放宽任何判据；全仓 `repo` 与轻量 `quick-verify` ABBA 仍在阶段 5 统一运行，参数取自最后一次结果的 `quick-verify` 项。
  - 写 C 时只有适用性为 `full` 的直出层内核可直接编译，名称与指令特征只用于召回，`References` 行的参考层只作阅读材料（[分层](references/plan9/plan9-asset-tiers.md)）。浮点逐元素候选先区分[双输入](references/plan9/plan9-fp-pair.md)和[标量广播](references/plan9/plan9-fp-map.md)。
  - 定宽读写或掩码须按[调用方与数据布局](references/plan9/plan9-fixed-width-calls.md)补上层对照。窄整数或双返回核对 [ABI0 写宽和布局](references/plan9/go-runtime-abi.md)第 7 节。
  - 按[查询函数登记条件](references/plan9/plan9-source-disposition.md)复核 CPU 探测。计算与查询共用一个文件时逐个核实查询符号，严禁整文件跳过计算入口。
  - 需要手工执行单个步骤、诊断失败或跨包筛查源端缺口时，按[算子工作流](references/plan9/plan9-operator-workflow.md)。

## 5. 残留检查（阶段 5 由 `state_manager.py gate` 自动校验）

涉及 CGO 时确认无未用 `#if defined(__x86_64__)` 隔离的 `_mm*`/`__m128`/`__m256`/`__m512` 与 `__asm__` 残留；
所有非 CGO Go 包目录下不得遗留 `.c` 源码文件（C 源码统一存放于 `$WORK_DIR/build/csrc/`）。两项均已由 `state_manager.py gate` 自动拦截。
