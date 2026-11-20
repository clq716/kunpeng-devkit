---
name: source-migration-scan
description: Go 鲲鹏迁移的源码迁移扫描子 Skill。作为 go-kunpeng-migration 阶段 4 被调用，或用户需要对 Go 项目执行鲲鹏 DevKit 扫描、处理 Go 汇编 x86 指令、CGO 中的 x86 代码、补全 build tags 、适配 arm64 构建配置，或优化已有 arm64 热点时使用。负责先生成并分析 DevKit 扫描报告，再依据报告完成架构相关源码和构建系统改造。不负责通用环境准备、依赖兼容性分析和最终编译验证。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 阶段 4：源码迁移扫描与适配

本文档描述如何运行华为鲲鹏 DevKit 对 Go 源码进行 x86 兼容性扫描，以及如何根据扫描报告、已确认目标和阶段 5 性能证据进行架构适配与 920B 热点优化。

> **范围说明**：本文档涵盖 DevKit 工具调用（`-s go`）、Go 汇编迁移、CGO 中 x86 代码适配、build tags 补全、平台特定代码处理，以及构建系统配置的架构适配。

> **前置条件**：阶段 3 已登记自动结果，并取得其他待决事项所需的决定。扫描和改造前按 [工作目录约定](../references/migration-workspace.md) 准备并核对新版副本，`PROJECT_ROOT` 指向该副本。独立调用或远程扫描也遵循此约束，原项目只读。

**无人值守执行**：遵循 [阶段 3.5](../SKILL.md#35-无人值守执行)。遇到原本需要确认的问题，依据真实统一委托自行选择最合适的选项并执行，不因缺少逐项确认而放弃。执行前将选择、理由/证据和 `agent_auto` 来源及相应固定规则或委托依据追加到 `user_decisions.txt`，完成后补执行与验证结果；`source_changes.txt` 关联同一 `decision_id`。明确禁止、真实资源或权限缺口按统一规则处理，继续其余工作直到阶段 6；不弹窗、不等待回复、不返回阶段 3。

***

## 4.0 运行 DevKit 扫描

### 4.0.1 定位 DevKit 工具

首先确认 DevKit 是否已安装，以及可执行文件的路径：

```bash
# 尝试从系统 PATH 中查找
which devkit 2>/dev/null

# 或在常见安装路径中查找
find /opt /usr/local -name "devkit" -maxdepth 8 -type f 2>/dev/null | head -3

# 确认版本
<devkit路径> --version
```

若未找到可运行的 DevKit，按阶段 3 记录的工具准备方案处理。优先使用已提供且通过 `--version` 的路径；没有可用路径时，统一委托覆盖的工具准备可自行选择 4.0.1.1 并登记决策，无须逐工具确认。也可使用范围内已有可用访问权限的远程扫描环境。

**扫描门控**：扫描成功并取得本轮有效报告后才能进入 4.1 和 4.2。已选择停止、没有可用工具或环境、已授权的准备方案失败时，记录具体缺口、失败日志和恢复条件。跳过依赖扫描的修改，继续独立检查并交阶段 6 生成阶段性报告。

#### 4.0.1.1 自动下载安装 DevKit

确需准备工具时，依据阶段 3 直接决定或统一委托自动选择适用方案并记录，按 [DevKit 下载参考](references/devkit-download.md) 在工作目录下载、解压并验证 `--version`，将通过验证的路径赋给 `DEVKIT`。不能因无单独下载确认而跳过。实际无法取得可用工具时，按扫描门控记录未完成及失败证据。

### 4.0.2 确认扫描参数

根据阶段 1 `environment-prepare/SKILL.md` 的构建系统检测结果，确定 `-b` 参数：

| 构建系统 | `-b` 参数值 |
|----------|------------|
| Bazel | `bazel` |
| Make | `make` |
| Blade/其他 | `other` |
| go mod（Go 原生） | `other` |

> **Go 源码类型**：使用 `-s go` 指定扫描 Go 源码。若项目同时包含 CGO 的 C 代码和汇编，可使用 `-s go,c,c++,asm` 多类型扫描。

### 4.0.3 执行扫描

复用阶段 2 的[逐文件来源清单](../references/migration-workspace.md#按来源准备-devkit-扫描)，补记阶段 3 依赖切换影响的路径。将实际输入暂存于本轮候选副本，生成扫描树。下方脚本按路径生成过滤后的扫描副本，排除已识别的 Native 实现、生成物和来源未知的文件。Go 构建文件和相对依赖布局保留在副本中。仅在核对外部依赖及绝对路径后执行。

```bash
SCAN_TREE=$(git -C "${PROJECT_ROOT:?}" write-tree) || exit 1
SCAN_RUN="$WORK_DIR/reports/devkit-$(date +%Y%m%d%H%M%S)"
python3 -B "$SKILL_DIR/scripts/plan9_scan.py" --work-dir "$WORK_DIR" \
  --repo "$PROJECT_ROOT" --base-commit "$MIGRATION_BASE_REV" --tree "$SCAN_TREE" \
  --routes "$SOURCE_ROUTES" --devkit "$DEVKIT" --source-types "$DEVKIT_SOURCE_TYPES" \
  --build-system "$DEVKIT_BUILD_SYSTEM" --output "$SCAN_RUN"
```

`SOURCE_ROUTES` 是已核对的来源清单路径，`DEVKIT_SOURCE_TYPES` 按 4.0.2 选 `go` 或适用的类型组合，`DEVKIT_BUILD_SYSTEM` 为构建系统参数。默认扫描所有规则。任务计划使用返回的 `scan` 引用。输入、工具和参数与以前一致时可加 `--reuse <已有 scan.json 路径>`。

> **扫描失败时**：根据 DevKit 自身退出码、日志和本轮报告定位原因。在已有授权内修正参数、路径或准备受损工具后重试。恢复失败时按扫描门控收尾，将错误、已尝试的恢复操作和继续所需条件写入记录。

### 4.0.4 读取并汇总扫描报告

按 `scan.json` 核对实际 DevKit 退出码、输入树和选入路径，读取其中引用的 CSV/HTML 和日志。复用时报告路径指向原有扫描证据。汇总问题类型和数量，单列排除路径及范围缺口。未携带普通 Plan 9 的项目沿用相同扫描证据，继续适用的 Go、CGO 或 Native 流程。

**理解报告中的问题修改级别**：

| DevKit 问题修改级别 | 修改策略 |
|---------------------|---------|
| 规则项（Rule） | **必须**解决报告揭示的架构问题；实现还须符合项目版本、语义和性能目标，建议不能替代核验 |
| 建议项（Suggestion） | 参考 DevKit 扫描报告中的建议进行修改，酌情执行 |

**Go 项目报告中常见问题类型及对应修改级别**：

| 问题类型 | 修改级别 | 说明 |
|----------|---------|------|
| Go 汇编中使用 x86 专属指令 | **Rule（必须）** | 按实际入口比较可行的 SVE、NEON、标量及 Go 与汇编协同方案。整入口纯 Go 回退按阶段 3 决定 |
| CGO 代码中使用 x86 intrinsics（`_mm*` 等） | **Rule（必须）** | 必须用 NEON 替代或架构宏隔离 |
| CGO 代码中使用 x86 内联汇编 | **Rule（必须）** | 必须用 ARM 等价指令或 GCC 内置函数替代 |
| CGO 代码引用 x86 专属头文件 | **Rule（必须）** | 必须用架构条件编译保护 |
| build tags 缺少 arm64 分支 | Suggestion（建议） | 建议补充 `//go:build arm64` 版本文件 |
| 类型大小假设（`int`/`uintptr` 宽度） | Suggestion（建议） | 建议改用明确宽度类型 |
| 字节序假设 | Suggestion（建议） | 建议使用 `encoding/binary` 标准库 |

### 4.0.5 基线采样与归档

核验本轮成功的 `scan` 回执后，在 4.1 和 4.2 修改前核对阶段 2 登记的原版 arm64 路径和代表负载。具备可运行路径、目标机和已委托的测量条件时，在 `WORK_DIR` 内从 `BASELINE_ROOT` 派生测量副本，用锁定的项目 Go 和既有构建入口准备 ARM64 测试二进制，在目标机前台串行执行原版 benchmark。按[基线和测量规则](../references/kunpeng-920b-performance.md#目标与基线)冻结输入、入口、命令、分派和环境条件。必要时另行采集 profile，计时期间关闭诊断。已知原版不支持 ARM64 或当前无法实测时，记录具体原因和已有证据，继续可开展的适配。扫描未通过时沿用扫描门控。

原版角色 `original` 的树来自 `MIGRATION_BASE_REV`，可选 `candidate_start` 角色来自 `scan.source_tree`。阶段 3 切换依赖后两棵树可不同，各自从完整树派生测量副本。原版无法运行时，先登记 `original` 为 `unavailable` 的原因，扫描树已有 ARM64 可运行入口时可用 `candidate_start` 取证供选路。两者都无法运行时，保留缺口并继续兼容适配。若兼容改动首次使项目可运行，在独立副本扫描该兼容树，用 `candidate_start.compatibility_scan` 引用新回执及受测树，再派发性能候选。兼容扫描沿用或扩展本轮源分类；主任务扫描继续对应原迁移函数。保留原版未测结果。项目级原版比较使用 `original`。测量时保持原项目、原版快照和候选扫描树的源码不动。

已在阶段 3 冻结 `performance_scope` 的普通 Plan 9 托管任务，在建任务计划前封存基线回执。输入 `baseline-spec.json` 包含 `schema_version: 1`、`base_commit`、扫描返回的 `scan: {path, sha256}` 和 `results` 数组。工具从扫描回执填入或核对 `scanned_tree`。每种角色最多一项，至少登记原版。文件引用均为 `WORK_DIR` 相对路径和 SHA-256，证据留在候选仓库外。

| 状态 | `results` 条目 |
| --- | --- |
| `measured` | `role`、`status`、`measured_tree`，以及 `host: {system, machine, node, release}`、`go: {path, version, sha256}`、`binary` 引用、`build: {argv, log}`。每条 `workloads` 含 `id`、`entry`、完整 `benchmark` 名、`input` 引用、`argv`、`conditions` 和 `samples` 引用。工作负载沿用阶段 3 确认的入口、输入和条件，记录目标机 CPU/ISA/VL、亲和性、并发和计时区间。`go` 为实际构建二进制的工具链。适用时填 `go.version_log` 与 `workloads[].profiles` 证据引用。 |
| `unavailable` | `role`、`status`、计划受测的 `measured_tree`、具体 `reason` 及可用的 `evidence` 引用。 |

```bash
python3 -B "$SKILL_DIR/scripts/plan9_baseline.py" --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" \
  record --spec "$BASELINE_SPEC" --output "$WORK_DIR/reports/performance/baseline.json"
```

将返回的 `baseline` 引用交给[任务计划](../references/plan9-parallel-migration.md#阶段-4-的任务计划)并在 `source_changes.txt` 记录。`record` 封存已有证据，`check --receipt` 可核对归档。阶段 5 仍对正式比较的各版本按同机交错顺序采样，并对最终交付树验收。

## 4.1 SVE 向量优化

扫描完成后，按[阶段 4 任务计划](../references/plan9-parallel-migration.md#阶段-4-的任务计划)绑定本轮目标机和主会话。将阶段 2 与本轮检索发现的普通 Plan 9 向量机会交给 [SVE 子 Skill](../simd-sve-migration/SKILL.md)。局部模板命中时仍独立排程包含它的完整热循环。模板直接实例化，模型补齐未覆盖的控制流与状态提交。每项带回同一队列的生成记录或实际失败日志；4.2 复用这些产物接入公开入口，差分和向量活动通过后，按同入口性能选择交付实现。

## 4.2 源码/构建适配修改

扫描完成后，按以下门控和依赖顺序进行源码与构建配置适配，并处理阶段 2 的静态热点线索、阶段 4 基线定位和阶段 5 反馈。报告没有 x86 问题时仍可在已确认范围内优化。遇到超出阶段 3 决策范围的事项，按无人值守规则登记。所有修改须遵循**双架构兼容**原则：修改后 x86 和 kunpeng 均能正常编译，不删除任何原有的 x86 实现。

**按已登记的来源分流**。发现独立 C/C++、Sonic Loader JIT 或工具生成的静态 Native 时，读取 [Native 迁移参考](references/native-loader-migration.md) §2～§4。独立 C/C++（含 Native 生成链的非生成源码）限域委托 `cpp-kunpeng-migration`；对 Sonic Native 仅识别存在性及原 JIT/SL 模式，用于 `asm2arm_tool` 参数选择，所有阶段及委托子任务均不得分析生成的 Native 代码具体逻辑。按固定提交获取工具，所有 Native 产物仅由 `asm2arm_tool` 按原模式生成并集成。Native 以 NEON 保底；当前 CPU 支持 SVE 时，额外使用配套 SVE 输入和 `--features=+sve` 参数生成 SVE。运行时在该产物已生成且 CPU 支持全部所需特性时选择 SVE，否则选择 NEON。来源不明或必需输入、工具缺失时，将相应路线记录为未完成并继续独立工作。

**沿用源头代码风格**：本次新增或修改的包、目录、文件、方法、函数、变量和类型均沿用目标项目原有组织与命名。已有 `avx` / `avx2` / `sse` 分层时，在同层增加 `neon` 和按需 `sve`，同一入口对外接口同名；同包架构实现沿用已有内部标识方式，不为迁移强制拆包或重命名无关代码。委托输出、生成模板和集成代码都遵循这一约束。

下列既有 CGO 与手写 Plan9 方法继续用于原有范围；Native 生成链不继承其中的纯 Go 替代或 CGO `SIMD_STRATEGY=disable` 决策，不擅自互换 JIT/SL。委托范围、实际 Native 改造、生成链与模式、重新生成命令及产物、集成与分发变更和未解决项按专用参考记入现有 `fix_history.txt` / `source_changes.txt`，供阶段 5 按来源排错、阶段 6 条件汇总。

> **修改顺序**：
> 1. 存在 Go 文件内 CGO 时，先执行 4.2.0-prelude 读取阶段 3 的 SIMD/CGO 决策；没有该类代码时标记不适用，不新增 CGO 确认
> 2. 4.2.1（arm64 构建配置）— 编译前必做基础配置
> 3. 4.2.2 ~ 4.2.7 按 DevKit 扫描报告逐条处理源码问题（Rule 级别优先）

***

### 4.2.0-prelude 确定 SIMD / CGO 替代策略

> **仅存在 Go 文件内 CGO 时执行本节**；普通 Plan 9 与 Native 不因缺少 CGO 策略而阻塞。从 `$WORK_DIR/reports/user_decisions.txt` 读取用户对 CGO 中 x86 intrinsics/汇编的明确决定或统一委托。

读取并解析用户决策文件：

```bash
cat $WORK_DIR/reports/user_decisions.txt
```

按用户明确选择或委托下的自动选择确定策略变量，并记录来源：

| 决策维度 | 候选选项 | 策略变量取值 | 后续执行路径 |
|---------|---------------|------------|-----------|
| CGO intrinsics 替代 | 使用 NEON 替代 | `SIMD_STRATEGY=neon` | 4.2.3 鲲鹏侧引入 `<arm_neon.h>` 并手写 NEON 实现 |
| CGO intrinsics 替代 | 使用鲲鹏加速库 KSL | `SIMD_STRATEGY=ksl` | 4.2.3 鲲鹏侧引入 `<avx2ki.h>` 兼容层 |
| CGO intrinsics 替代 | 禁用 | `SIMD_STRATEGY=disable` | 4.2.3 策略 C（整体禁用该功能） |

> **没有逐项策略时**：依统一委托比较适用的 NEON、KSL 等保语义方案，自动选择、记录并验证，不停下来补问。禁止以禁用功能代替保语义迁移；只有既有明确决定允许改变功能时才能选择对应禁用项。实际无可行方案时记录证据及未完成范围。

***

### 4.2.1 添加 arm64 构建配置

**按构建系统添加 arm64 编译支持：**

以下构建命令用于确定或配置阶段 5 的调用方式；构建配置在此登记。并行子任务只提交源码和配置，由主编排在阶段 4 对首个已接入的普通 Plan 9 候选执行小测，阶段 5 对选定组合执行完整构建验证。

#### go mod（Go 原生）

Go 原生支持 arm64 编译，通常无需修改 go.mod。`PROJECT_GO` 是阶段 1 锁定的项目工具链绝对路径，构建系统也传入同一路径或等价的锁定 SDK；适用时设 `GOTOOLCHAIN=local`，不调用环境里另一个 Go。设置正确的环境变量：

```bash
# ARM 原生编译（在鲲鹏服务器上）
CGO_ENABLED=1 "$PROJECT_GO" build -o <output> ./...

# 交叉编译（在 x86 上编译 arm64）
CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc "$PROJECT_GO" build -o <output> ./...

# 纯 Go 交叉编译（无 CGO）
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 "$PROJECT_GO" build -o <output> ./...
```

> **makefile 中的编译命令**：如果项目使用 Makefile 封装 go build，需确保 Makefile 中的编译命令支持 arm64 目标：
> ```makefile
> # Makefile 示例
> build-arm64:
>     CGO_ENABLED=1 GOOS=linux GOARCH=arm64 "$(PROJECT_GO)" build -o bin/app-arm64 ./cmd/app
> ```

#### Bazel（rules_go）

在 `.bazelrc` 中添加 arm64 配置段：

```bash
# .bazelrc
build:linux_arm64 --platforms=@io_bazel_rules_go//go/toolchain:linux_arm64
build:linux_arm64 --config=linux_arm64_cgo
build:linux_arm64_cgo --define=GOOS=linux
build:linux_arm64_cgo --define=GOARCH=arm64
build:linux_arm64_cgo --define=CGO_ENABLED=1
```

#### Blade

根据阶段 1 实际兼容结论选择 Blade，不因本例升级项目工具链。在 BUILD 文件中：

```python
go_binary(
    name = 'app',
    srcs = ['main.go'],
    deps = [
        '//pkg:lib',
    ],
    # Blade 3.0+ 自动支持 arm64
)
```

***

### 4.2.2 普通 Plan 9 迁移与已有 arm64 热点优化

**来源先行**：根据生成配置和绑定记录区分普通 Plan 9 与 Native；Native 的静态 `.s` 仍只走 [Native 参考](references/native-loader-migration.md) 的 `asm2arm_tool`，不能送入下述模板、编码或人工改写流程。

函数较多或预计转换耗时较长时，先读取[批量并行转换](../references/plan9-parallel-migration.md)。扫描完成后核对函数调用、共享合同及写入范围，划分独立组和前置依赖；生成前登记后才派发隔离转换任务。主编排串行调用含探针的生成入口、处理公共改动与集成，阶段 5 仍前台串行验证。以下逐函数要求同时适用于每个子任务。按[任务计划](../references/plan9-parallel-migration.md#阶段-4-的任务计划)封存普通 Plan 9 的当前任务版本，按[资源检索和生成检查](../references/plan9-replay-and-delivery.md#阶段-4-的检索与生成检查)执行 `inspect` 和 `plan`。生成命令传入 `--resource-plan`。手写任务先通过同一计划检查，后续归档与发布核对该计划。

在任务计划中先固定每个业务入口的生产文件、符号与源函数，再拆分可独立生成的区域。按任务记录检索、生成、等待、首次构建和返工起止。在 `source_changes.txt` 关联检索、模板生成清单、模型补写请求和仅供参考的写法，在 `fix_history.txt` 关联修复和实测。专项委托只负责指定区域，实际接入、首例差分与交接由主控负责。

**发现 SVE 路径后的生成要求。** 从[活动任务计划](../references/plan9-parallel-migration.md#阶段-4-的任务计划)领取已检索的区域，封存本代资源计划后执行生成。主控将每个成功产物接入宿主并归档，逐个处理工具返回的失败和生成缺口。活动计划的 `check` 驱动未完成工作。全部就绪后按[运行上下文和阶段签收](../references/plan9-parallel-migration.md#运行上下文和阶段签收)取得阶段 4 完成凭证。合并阶段 2 的已定位路径、本轮 `regions` 结果、`automatic_regions` 的待复核线索和语义记录中的人工路径，逐项落实到[向量候选对账](../references/plan9-replay-and-delivery.md#向量候选对账)。已确认的整函数 SVE 模板按交接的标识实例化并绑定实际业务入口；同入口对照需要该实现实际处理数据的证据。先执行有界且可独立验证的候选，按[执行要求](../references/kunpeng-920b-performance.md#发现-sve-路径后的执行要求)推进剩余路径。完整标量候选、覆盖、分布采样和收益预估用于排程和选型。只记录分析时该项仍待生成，回到本节执行。实际尝试后仍被客观条件阻断时附证据和恢复条件，继续可独立完成的候选。

#### 4.2.2.1 选择与实施

1. **对全部可达源函数排程。** 扫描后复核阶段 2 的入口、分派、构建条件与依赖。将所有可达或可达性未定的源 `TEXT` 纳入任务，保留已登记的 SVE 路径。DevKit 报告和模板检索用于指导适配。任务写入范围可包含需要协同调整的 Go 文件、调用点和构建约束。子任务可共用实现，各入口分别核对契约。没有逐项决定时按无人值守规则在既有委托范围内选择并登记。普通 Plan 9 按自身的迁移约束执行。
2. **用源 CFG 自底向上分析。** 首次 `inspect` 一次提取可达范围、基本块事实和区域线索，并预取三类资源。按指令与块事实归纳区域行为，从内向外分析循环，再结合 Go 声明和调用点复核整函数。逐一核对回边、循环携带状态、活跃值、访存、别名、数值顺序、调用、尾部和所有出口，落盘到 `$WORK_DIR/asm_graph/semantics/`。按任务合同核对跨函数递归。用 `automatic_regions` 或本轮 `analyze` 的[候选交接](../references/plan9-semantics.md#从本轮-cfg-批量交接-sve-候选)辅助预筛局部内核，继续为全部任务补齐语义。以 `reuse` 在相同上下文复用上一份检索。CFG 缺失时按实际源码和调用点补证并登记缺口。对涉及频繁调用、共享状态或 Go 续跑的热路径，按[入口与融合范围](../references/plan9-semantics.md#核对-go-入口与融合范围)核对实际分派、相关 Go 助手和副作用，将已核对的位置和仍待证明的条件写入现有语义记录。按需查阅[语义检索](../references/plan9-semantics.md)、[ABI](references/go-plan9-asm-amd64-to-arm64-reference.md)、[版本能力](../references/go-version-capabilities.md)及[跨项目语料扫描](../references/plan9-semantics.md#批量复跑本地语料)。
3. **按整函数、代码块、指令映射自顶向下匹配。** 每个源 `TEXT` 先按 Go 声明的签名和已知操作语义检索整函数模板，用源符号定位声明与调用方，再核对命中项的边界、副作用和返回契约，再为未覆盖区域检索代码块，最后用语料核对剩余指令的操作数、前提和可执行规则。按[资源术语](references/plan9-corpus-integration.md#资源术语)登记命中与实际覆盖。受回环影响的块先核对边界和状态交接。按[候选判定表](../references/kunpeng-920b-performance.md#阶段-4逐函数建立候选)结合语义、ISA 和工具链确定可行版本。涉及状态机、异常路径、可恢复边界或堆引用更新时，在定方案前读取[有界快路径与 Go 状态机](../references/plan9-optimization-review.md#有界快路径与-go-状态机)，按实际入口评估职责划分。
4. **生成前逐函数落盘并固定最小差分用例**。按候选 ID 和代次封存对应区域的三类资源处置、专项补写范围和真实入口差分用例。按[候选记录要求](references/plan9-corpus-integration.md#阶段-4--5--6-的记录)，在 `$WORK_DIR/reports/source_changes.txt` 写入语义记录路径、源文件、函数、`candidate_id` 与 `revision`，登记三类资源的拟用、未命中或不适用及依据。为同一函数的可比候选固定共同的正确性对照、具名差分用例、输入或种子及预期断言。有写副作用时，分别准备参考和候选的可写切片、map 或指针状态，验证两侧存储独立，并比较调用后的可见状态。按[语义测试模板](../references/plan9-test-templates.md)核对已有测试，选择用例并在 `WORK_DIR` 生成缺失的测试。适用范围外的用例和专项驱动按[最小差分与覆盖计划](../references/plan9-coverage.md#清单与缺失用例)准备。登记完成后再生成。零命中、临时试生成和最终不接入的候选同样执行。未生成的函数仍记录资源核对及原因。
5. **生成并接入完整的候选路径。** 命中部分用既有生成入口实例化、组合或应用指令规则。模型按候选分工补齐 Go 或 arm64 汇编。可在同代改写 Go 包装、私有调用接口、数据布局或分派，将有界热点交给汇编，由 Go 完成适用的尾部、状态推进和错误语义。记录继续条件、进度、状态写回及接手位置。对可融合路径按[有界融合设计](../references/plan9-optimization-review.md#设计有界融合候选)确定一次私有 ABI 调用内的工作及提交顺序，把入口、内核、Go 续跑和可比对照连同固定差分用例纳入同一代记录。全函数零命中时同样实现可行候选。对交接的完整循环单独生成一代实现，保留局部候选作为同入口对照。局部命中只覆盖相应子范围。外层无完整模板时，按父区域的全部块、相关 Go 调用、状态与退出契约派发模型生成；局部失败的区域仍随父任务交给模型。首差或查表等精确命中可用 [candidate](../references/plan9-semantics.md#检索与生成前交接) 试生成局部助手，接入前核对 `host_blockers`。以候选代次核对计划、生成清单和实际源码，记录复用、模型补写及失败证据交阶段 5。
6. **探测实际编码路线。** 用 `--encoding auto` 和本项目锁定的 Go 及实际汇编参数探测已发现 SVE 路径的所需指令和操作数。独立 `probe` 的原始输出也可作为已执行证据。原生探测通过则生成 Plan 9 助记符。目标具备所需 SVE、探针确认缺少助记符时，按[SVE 编码选择](../references/plan9-template-library.md#sve-编码选择)固定生成 WORD，继续接入同一 SVE 候选，保留可读指令和编码器信息并核对链接后机器码。诊断方言、探针或参数错误，核对实际目标 ISA、HWCAP、VL 和回退。条件仍阻断时记录具体尝试和复验条件，继续可执行路径。保持调用、符号引用和栈变化对 Go 工具链可见。
7. 保留 amd64 接口和实现，在候选副本准备 arm64 CPU 特性分派。SVE 未选中时初始化不得提前执行专属指令。默认复用已有 CPU 检测，新增依赖必须兼容原 Go 版本。候选及分派待阶段 5 比较、选定并验收，按[性能选型规则](../references/kunpeng-920b-performance.md#阶段-5按真实入口实测择优)复验包含分派开销的实际入口。
8. 纯 Go 可作正确性对照。经验证的适用汇编路线仍无法满足要求时，按阶段 3 的授权条件登记纯 Go 回退及失败证据。对协同方案，按实际入口验证 Go 与汇编合起来覆盖源函数契约，包括快路径实际执行和 Go 接手。以交付源码树在目标 ARM64 构建配置中实际选中的汇编文件及符号核对实现覆盖。显式全汇编任务按 `full_assembly` 核对。应验收的整入口兼容回退单列。按既有授权核对浮点归约顺序及 FMA，语义变更超出授权时继续评估保语义候选。

对主项目的普通 Plan 9 候选执行[配方归档](../references/plan9-replay-and-delivery.md#阶段-4-与-5-的候选归档)。生成并在隔离副本接入后，使用固定的 `differential_tests` 和实际 `inputs` 运行 `plan9_replay.py record`，在 `source_changes.txt` 写入归档路径及摘要。归档输入须关联同代 `resource_plan` 和实际结果树的 `resource_use`。失败的生成同样归档实际参数、可取得的产物及日志。交给阶段 5 的材料包括区域发现与核对结果、锁定的 Go 工具链、最小差分用例和该代可复现的完整接入改动。按上述自动排程的源 `TEXT` 对账目标 Go 和汇编实现、实际调用或定向验证证据，以及获准回退或未完成原因。增量复用依据上一轮的实际产物和验收证据，原有缺口继续进入本轮任务。

**首版候选在阶段 4 做小测。** 写候选前按[首版生成规则](../references/plan9-optimization-review.md#首版候选的生成与小测)从实际调用者定出参数、整数和提交边界，针对具名用例先跑参考。生成后以锁定 Go 的 asmdecl、链接后代码和真实入口的最小差分验证这一实现，再复制到同类入口。多个候选合并时按[组合链接与实际分派](../references/kunpeng-920b-performance.md#组合链接与实际分派)短测受影响的关键负载，保留同代可复用证据。

移交阶段 5 前，按[通用优化参考](../references/plan9-optimization-review.md)审阅每个已接入的普通 Plan 9 候选。对已生成的完整循环，在阶段 4 使用[三种实现的同入口短测](../references/plan9-optimization-review.md#完整循环的入口对照)归档局部与外层实测。对照实际 Go 与汇编源码、入口与语义契约定位有依据的改进，使用可用的反汇编或已取得的实测辅助判断。审阅结论及实际写入候选的优化记录到 `source_changes.txt`，关联候选代次。若改写实现，保留原代，按既有生成前检查登记新代后再修改、核对资源用法和归档。

复杂函数可评估整函数汇编和按职责划分的 Go 与汇编组合。按实际接口核对边界条件、错误行为、状态变化和副作用，再实现并验证可行候选。预估收益有限或状态依赖复杂时，仍按既有流程完成可行候选的边界验证和性能比较。不能证明等价或尚未验证的路径保持未接入。即使最终仅保留原实现，也按候选 ID 与版本保留完整和分段路线的实际资源用法、生成、修复、差分失败或未执行及退出原因，供报告第八节查询。涉及实现分工的实质取舍时，把原问题、各候选和实际选择写入 `user_decisions.txt`，验证证据与函数改动通过 `decision_id` 关联。

使用 4.0.5 已取得的查询线索和实测依据选择候选。缺少阶段 4 基线时附具体原因，同时建立当前可判断适用的候选。阶段 5 发现需要新增或改写的实现时返回本节，按受影响范围更新候选。每函数的评估、候选状态、适用条件和验证计划写入现有 `source_changes.txt`，分别记录具体不适用依据与实现或验证缺口。

生成前的记录保留原样；每次尝试、改动、模型补写或撤回都追加记录，关联原规则或模板、具体改动、适用条件和验证计划。文件级变更按位置记录，影响函数时关联其候选。阶段 4 向 `source_changes.txt` 追加，阶段 5 按同一候选与版本续写 `fix_history.txt`。旧候选快照或复现补丁、验证文件和日志均保存在项目外工作目录。

#### 4.2.2.2 版本、构建约束与验证交接

- 保持项目 Go 版本和发行方；对 Go 1.16 等旧版，保留有效的 `// +build`，需要双版本兼容时与 `//go:build` 表达同一约束。新增架构专用文件可用 `_arm64.s` / `_amd64.s` 等约定命名。对已有文件按锁定工具链与实际目标、构建标签和标志取得入选的 Go 源文件与 `.SFiles`，再核对目标符号和链接、运行结果。通用命名的合规文件也可入选，带架构后缀但被其他构建条件排除的文件不可作为证据；复核原 amd64 构建。
- ABI0 参数/返回区、专用寄存器、栈增长、GC 指针信息及外部调用按项目工具链验证。不能复制编译器 `<ABIInternal>` 输出充当普通包汇编。
- 普通模板或编码工具无法处理某一形式时，由模型生成适当的 Plan 9 结构、包装或重定位；不可用数值 WORD 隐藏未解决的栈/调用元数据，也不因复杂度停止分析。
- 原子汇编沿用原有重试和退出契约。覆盖计划仅登记待迁移函数已有的耗尽出口，禁止为测试覆盖率新增或调整业务汇编的重试上限及退出逻辑。
- 阶段 4 固定比较用的最小差分输入和断言，执行适用的首版小测，记录待补的覆盖与专项验证。阶段 5 执行候选比较，再按[覆盖规则](../references/plan9-coverage.md)针对最终实现补齐用例、取证及验收。未执行或未覆盖的项目标明缺口，amd64 保留兼容构建核验。

***

### 4.2.3 处理 CGO 中的 x86 intrinsics（Rule 级别）

> **Rule（必须）**：CGO 代码中使用 x86 AVX/SSE intrinsics（`_mm*` 函数）的部分，必须为 arm64 提供等价实现。

**问题定位**：报告给出 CGO 代码中使用了 `_mm256_*`、`_mm_*`、`__m128`、`__m256` 等 x86 专属 API 的具体位置。

#### 4.2.3.1 按 SIMD_STRATEGY 选择替代策略

| `SIMD_STRATEGY` | 修改方法 | 改造量 |
|----------------|---------|--------|
| `neon` | 用 `#if defined(__aarch64__)` 隔离，arm64 侧引入 `<arm_neon.h>` 并手写 NEON 实现 | 中，需逐个改写 `_mm*` |
| `ksl` | 用 `#if defined(__aarch64__)` 隔离，arm64 侧引入 `<avx2ki.h>` 兼容层 | 小，仅切换头文件 |
| `disable` | 整体禁用该 SIMD 优化路径 | 最小，仅保留标量路径 |

**CGO 代码中的架构隔离示例**：

```go
// src/cgo/simd.go
package cgo

/*
#cgo CFLAGS: -O3
#include <stdint.h>

#if defined(__x86_64__)
#include <immintrin.h>
void simd_add(float* a, float* b, float* c, int n) {
    // x86 AVX 实现
    __m256 va, vb, vc;
    int i = 0;
    for (; i + 8 <= n; i += 8) {
        va = _mm256_loadu_ps(a + i);
        vb = _mm256_loadu_ps(b + i);
        vc = _mm256_add_ps(va, vb);
        _mm256_storeu_ps(c + i, vc);
    }
    for (; i < n; i++) c[i] = a[i] + b[i];
}
#elif defined(__aarch64__)
#include <arm_neon.h>
void simd_add(float* a, float* b, float* c, int n) {
    // ARM NEON 实现
    float32x4_t va, vb, vc;
    int i = 0;
    for (; i + 4 <= n; i += 4) {
        va = vld1q_f32(a + i);
        vb = vld1q_f32(b + i);
        vc = vaddq_f32(va, vb);
        vst1q_f32(c + i, vc);
    }
    for (; i < n; i++) c[i] = a[i] + b[i];
}
#else
// 标量退化实现
void simd_add(float* a, float* b, float* c, int n) {
    for (int i = 0; i < n; i++) {
        c[i] = a[i] + b[i];
    }
}
#endif
*/
import "C"
```

> **NEON 方案注意**：AVX 寄存器宽 256 位，NEON 寄存器宽 128 位，一条 AVX 指令通常需拆成两条 NEON 指令。

***

### 4.2.4 处理 CGO 中的内联汇编（Rule 级别）

> **Rule（必须）**：CGO 代码中使用 `__asm__` / `asm volatile` 的 x86 内联汇编，必须用 ARM 等价指令或 GCC 内置函数替代。

**常见 x86 内联汇编到 ARM 的映射**：

| x86 汇编指令 | 用途 | ARM aarch64 替代 | 跨平台替代 |
|-------------|------|-----------------|-----------|
| `CPUID` | 读取 CPU 信息 | `mrs x0, MIDR_EL1` | `getauxval(AT_HWCAP)` |
| `RDTSC` | 读时钟周期 | `mrs %0, cntvct_el0` | `clock_gettime(CLOCK_MONOTONIC)` |
| `MFENCE`/`SFENCE` | 内存屏障 | `dmb ish` / `dsb ish` | `__sync_synchronize()` |
| `LOCK XADD` | 原子加 | `ldadd` / `ldaddal` | `__atomic_fetch_add()` |
| `LOCK CMPXCHG` | 原子比较交换 | `cas` / `ldxr`+`stxr` | `__atomic_compare_exchange_n()` |
| `BSF`/`BSR` | 位扫描 | `rbit`+`clz` 组合 | `__builtin_ctz()` / `__builtin_clz()` |

> **优先策略**：优先使用 GCC 内置函数（`__builtin_popcount` / `__builtin_ctz` / `__builtin_clz` / `__atomic_*`），编译器自动选择最优指令，无需手动区分架构。

***

### 4.2.5 补全 build tags（Suggestion 级别）

> **Suggestion（建议）**：报告中标记缺少 arm64 build tags 的文件，建议补充对应的 arm64 版本。

**问题定位**：报告给出有 `//go:build amd64` 但无对应 `//go:build arm64` 的文件。

**修改方法**：

1. **检查文件内容是否架构相关**：如果文件内容是纯 Go 且无平台假设，移除 build tags 即可跨平台
2. **如果是架构相关的实现**：创建对应的 arm64 版本文件

缓存行等硬件常量复用项目实际检测或经确认适用于目标机的规格，不把某一型号的数值推广到全部 arm64。保持同一导出接口并隔离架构实现。

***

### 4.2.6 处理类型大小假设（Suggestion 级别）

**问题定位**：报告标记了依赖特定类型大小的 Go 代码。

**修改方法**：

```go
// 问题：假设 int 为 32 位（Go 中 int 在 64 位平台上为 64 位，但不应假设具体宽度）
var size int = 0x7FFFFFFF

// 修改为：使用明确宽度类型
var size int32 = 0x7FFFFFFF
// 或
var size int64 = 0x7FFFFFFF
```

> **Go 的类型规则**：Go 中 `int` 在 64 位平台上为 64 位（amd64 和 arm64 均为 64 位），`uintptr` 与指针宽度一致。通常 Go 代码不存在 C/C++ 那样的类型大小问题，但 `unsafe` 操作中仍需注意。

***

### 4.2.7 处理平台特定 API 调用

**问题定位**：报告标记了直接使用平台特定 API 的代码。

**修改方法**：使用 Go 标准库的跨平台 API 替代。

| x86 特定调用 | 跨平台替代 |
|-------------|-----------|
| `syscall.Syscall` (x86 专属号) | 使用 `golang.org/x/sys/unix` 跨平台封装 |
| 直接 `unsafe.Pointer` 操作内存 | 使用 `reflect` 或标准库封装 |
| 硬编码字节序操作 | 使用 `encoding/binary` 标准库 |

***

## 4.3 修改完整性验证

独立 C/C++ 委托结果先按 [Native 迁移参考](references/native-loader-migration.md) §4～§5 核对修改范围。涉及 Native 生成物时，仅核对工具生成记录、产物存在性、接口声明及构建和分发配置。确认 NEON 保底，及当前 CPU 支持 SVE 时的工具生成和接入证据。其完整性由工具记录、构建和黑盒测试判断。

全部报告条目处理完毕后，执行以下检查，确认没有遗漏：

### 4.3.1 残留 x86 专属代码检查

- 从当前构建声明和实际目标选择逐文件范围，复用来源清单并补记新文件。仅在 CGO 路线内查 x86 intrinsics、头文件和内联汇编，以文件约束、宏条件和实际编译器选择核对隔离。
- 对普通 Plan 9 核对每个在用 amd64 声明的 arm64 分派、声明与实现。允许同包不同文件名、共享实现和已满足条件的纯 Go 路径。有同名文件仍需核对实际构建选择。对无法解析的选择登记阶段 5 验证项。
- 来源未知的路径只记录缺口。Native 生成物与其实现通过专用路线核对。

### 4.3.2 记录修改清单

本次实际修改、重新生成或集成 Native 时，在既有 `fix_history.txt` / `source_changes.txt` 中保存对应源文件/入口、原模式与命名、NEON/按需 SVE 生成记录、产物路径、集成和分发变更及验证状态；不能只用 diff 统计代替这些证据，也不把仅识别到 Native 记为已改造。

```bash
# 将本阶段的所有修改记录到工作目录
git -C "$PROJECT_ROOT" diff --stat "$MIGRATION_BASE_REV" 2>/dev/null \
  >> $WORK_DIR/reports/source_changes.txt
```

***

## 4.4 修改完成检查清单

**Rule 级别（必须完成）：**

- [ ] **4.2.0-prelude** 存在 Go 文件内 CGO 时已读取相应决定并确定 `SIMD_STRATEGY`；不存在则标记不适用
- [ ] **4.2.1** arm64 构建配置已添加（go mod 环境变量 / Bazel 配置段 / Blade 版本）
- [ ] **4.2.2** 已按来源分流处理普通 Plan 9 与 Native。普通 Plan 9 已逐函数落盘语义并评估向量化，在首次生成前登记候选与三类资源的核对结果；每轮生成、实际用法及模型补写均已追加，已生成候选有优化审阅及实际改动记录，失败或撤回记录和证据已保留，并记录验证计划、WORD 编码依据和必要回退
- [ ] 通过活动计划的 `check` 检查每个候选是否接入所有已规划的业务入口。核对实际生成回执、归档结果树和通过入口调用的差分回执。独立内核的测试、编译成功或调用方只执行回退路径时继续补接入和差分。阻断项记录证据和下一步。
- [ ] **4.2.3** 所有 CGO 代码中的 x86 intrinsics 已按 `SIMD_STRATEGY` 处理（NEON 替代 / avx2ki 兼容层 / 禁用）
- [ ] **4.2.4** 所有 CGO 代码中的 x86 内联汇编已用 ARM 等价或 GCC 内置函数替代

**Suggestion 级别（建议完成）：**

- [ ] **4.2.5** 缺少 arm64 build tags 的文件已补全
- [ ] **4.2.6** 类型大小假设已排查并改用明确宽度类型
- [ ] **4.2.7** 平台特定 API 调用已改用跨平台标准库

**通用完整性检查：**

- [ ] 残留检查按来源和实际构建选择完成，已记录仍需阶段 5 核实的路径
- [ ] 修改清单、实际 Go 工具链、语料及模板命中、应用后的模型改进、生成参数、WORD 作用范围和验证计划已按需写入 `$WORK_DIR/reports/source_changes.txt`
- [ ] 扫描或授权缺口已注明受影响项、保留路径和恢复条件，未完成项已交阶段 6 汇总
- [ ] 实际发生 Native 变更时，已记录源头风格、原 JIT/SL 模式、NEON/按需 SVE 的改造、重新生成和集成证据
- [ ] 确认所有修改中 x86 代码路径未被删除（最小侵入原则）
