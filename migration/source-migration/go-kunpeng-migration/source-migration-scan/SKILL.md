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

> **前置条件**：阶段 3 用户确认已完成。扫描和改造前按 [工作目录约定](../references/migration-workspace.md) 准备并核对新版副本，`PROJECT_ROOT` 指向该副本。独立调用或远程扫描也遵循此约束，原项目只读。

**无人值守执行**：遵循 [阶段 3.5](../SKILL.md#35-无人值守执行)。遇到原本需要确认的问题，依据真实统一委托自行选择最合适的选项并执行，不因缺少逐项确认而放弃。执行前将问题、选项、选择、理由/证据和 `agent_auto` 来源及委托依据追加到 `user_decisions.txt`，完成后补执行与验证结果；`source_changes.txt` 关联同一 `decision_id`。明确禁止、真实资源或权限缺口按统一规则处理，继续其余工作直到阶段 6；不弹窗、不等待回复、不返回阶段 3。

***

## 4.1 运行 DevKit 扫描

### 4.1.1 定位 DevKit 工具

首先确认 DevKit 是否已安装，以及可执行文件的路径：

```bash
# 尝试从系统 PATH 中查找
which devkit 2>/dev/null

# 或在常见安装路径中查找
find /opt /usr/local -name "devkit" -maxdepth 8 -type f 2>/dev/null | head -3

# 确认版本
<devkit路径> --version
```

若未找到可运行的 DevKit，按阶段 3 记录的工具准备方案处理。优先使用已提供且通过 `--version` 的路径；没有可用路径时，统一委托覆盖的工具准备可自行选择 4.1.1.1 并登记决策，无须逐工具确认。也可使用范围内已有可用访问权限的远程扫描环境。

**扫描门控**：扫描成功并取得本轮有效报告后才能进入 4.2。已选择停止、没有可用工具或环境、已授权的准备方案失败时，记录具体缺口、失败日志和恢复条件。跳过依赖扫描的修改，继续独立检查并交阶段 6 生成阶段性报告。

#### 4.1.1.1 自动下载安装 DevKit

确需准备工具时，依据阶段 3 直接决定或统一委托自动选择适用方案并记录，按 [DevKit 下载参考](references/devkit-download.md) 在工作目录下载、解压并验证 `--version`，将通过验证的路径赋给 `DEVKIT`。不能因无单独下载确认而跳过。实际无法取得可用工具时，按扫描门控记录未完成及失败证据。

### 4.1.2 确认扫描参数

根据阶段 1 `environment-prepare/SKILL.md` 的构建系统检测结果，确定 `-b` 参数：

| 构建系统 | `-b` 参数值 |
|----------|------------|
| Bazel | `bazel` |
| Make | `make` |
| Blade/其他 | `other` |
| go mod（Go 原生） | `other` |

> **Go 源码类型**：使用 `-s go` 指定扫描 Go 源码。若项目同时包含 CGO 的 C 代码和汇编，可使用 `-s go,c,c++,asm` 多类型扫描。

### 4.1.3 执行扫描

```bash
DEVKIT_REPORT_DIR="$WORK_DIR/reports/devkit-$(date +%Y%m%d%H%M%S)"
mkdir -p "$DEVKIT_REPORT_DIR"
cd -- "${PROJECT_ROOT:?}" || exit 1

"$DEVKIT" porting src-mig \
  -i "$PROJECT_ROOT" \
  -s go \
  -b <bazel|make|other> \
  -r all \
  -o "$DEVKIT_REPORT_DIR" \
  2>&1 | tee "$WORK_DIR/reports/devkit-scan.log"
DEVKIT_SCAN_EXIT=${PIPESTATUS[0]}
```

> `-s go` 指定扫描 Go 源码类型。`-r all` 表示扫描所有问题类型。

> **扫描失败时**：根据 DevKit 自身退出码、日志和本轮报告定位原因。在已有授权内修正参数、路径或准备受损工具后重试。恢复失败时按扫描门控收尾，将错误、已尝试的恢复操作和继续所需条件写入记录。

### 4.1.4 读取并汇总扫描报告

核对 DevKit 退出码及本轮 CSV/HTML 报告。报告必须对应当前扫描对象且可读，旧报告及单独的 `tee` 成功都不能代替。通过后汇总问题类型和数量：

```bash
# 查看报告目录
ls -la $DEVKIT_REPORT_DIR/

# 读取 CSV 报告（如果有）
cat $DEVKIT_REPORT_DIR/*.csv 2>/dev/null | head -50
```

**理解报告中的问题修改级别**：

| DevKit 问题修改级别 | 修改策略 |
|---------------------|---------|
| 规则项（Rule） | **必须**解决报告揭示的架构问题；实现还须符合项目版本、语义和性能目标，建议不能替代核验 |
| 建议项（Suggestion） | 参考 DevKit 扫描报告中的建议进行修改，酌情执行 |

**Go 项目报告中常见问题类型及对应修改级别**：

| 问题类型 | 修改级别 | 说明 |
|----------|---------|------|
| Go 汇编中使用 x86 专属指令 | **Rule（必须）** | 优先 SVE／NEON／其他等价 arm64 汇编，前述不能满足后才考虑已确认的纯 Go 回退 |
| CGO 代码中使用 x86 intrinsics（`_mm*` 等） | **Rule（必须）** | 必须用 NEON 替代或架构宏隔离 |
| CGO 代码中使用 x86 内联汇编 | **Rule（必须）** | 必须用 ARM 等价指令或 GCC 内置函数替代 |
| CGO 代码引用 x86 专属头文件 | **Rule（必须）** | 必须用架构条件编译保护 |
| build tags 缺少 arm64 分支 | Suggestion（建议） | 建议补充 `//go:build arm64` 版本文件 |
| 类型大小假设（`int`/`uintptr` 宽度） | Suggestion（建议） | 建议改用明确宽度类型 |
| 字节序假设 | Suggestion（建议） | 建议使用 `encoding/binary` 标准库 |

## 4.2 源码/构建适配修改

扫描完成后，按以下门控和依赖顺序进行源码与构建配置适配，并处理阶段 2/5 已登记的 arm64 性能热点。报告没有 x86 问题不关闭优化入口；没有 profile 时先建立基线，阶段 5 采样后返回本节。遇到超出阶段 3 决策范围的事项，按无人值守规则登记。所有修改须遵循**双架构兼容**原则：修改后 x86 和 kunpeng 均能正常编译，不删除任何原有的 x86 实现。

**先按来源分流（仅在命中时执行）**：核对阶段 2 报告，发现独立 C/C++、Sonic Loader JIT 或工具生成的静态 Native 时，必须读取 [Native 迁移参考](references/native-loader-migration.md) §2～§4。独立 C/C++（含 Native 生成链的非生成源码）限域委托 `cpp-kunpeng-migration`；对 Sonic Native 仅识别是否存在及原 JIT/SL 模式，用于 `asm2arm_tool` 参数选择，所有阶段及委托子任务均不得分析生成的 Native 代码具体逻辑。按固定提交获取工具，所有 Native 产物仅由 `asm2arm_tool` 按原模式生成并集成。Native 以 NEON 保底；当前 CPU 支持 SVE 时，额外使用配套 SVE 输入和 `--features=+sve` 参数生成 SVE，后续同时保留 NEON/SVE 两条路线；运行时该 SVE 产物已生成且 CPU 支持全部所需特性才选择 SVE，否则选择 NEON。来源不明或必需输入、工具缺失时，将相应生成路线记录为未完成并继续独立工作。按原来源保留归属。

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

以下构建命令用于确定或配置阶段 5 的调用方式；本节不运行构建验证，并行转换子任务也不得执行这些命令。实际构建由主编排在集成后前台串行执行。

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

函数较多或预计转换耗时较长时，先读取[批量并行转换](../references/plan9-parallel-migration.md)。扫描完成后核对函数调用、共享合同及写入范围，划分独立组和前置依赖；生成前登记后才派发隔离转换任务。主编排串行调用含探针的生成入口、处理公共改动与集成，阶段 5 仍前台串行验证。以下逐函数要求同时适用于每个子任务。

#### 4.2.2.1 选择与实施

1. 扫描完成后读取阶段 3 的作用范围、实现优先级、统一委托及 WORD 条件。范围内候选由代理构造、验证和选优。只有明确禁止或真实超出委托范围才限制相应候选；没有逐项决定时按无人值守规则自动选择并登记。普通 Plan 9 不继承 CGO 策略。
2. **CFG 后分析语义**。按[基本块事实与语义检索](../references/plan9-semantics.md)从阶段 2 的 CFG 遍历同一 TEXT 的可达区域，先覆盖入口跳转后的循环及尾部，再按范围跟踪可解析的跨 TEXT 直接目标。结合基本块事实、完整函数、Go 声明和调用点划定可独立改写的区域。核对跨迭代依赖、访存范围、别名、数值顺序、尾部和各个出口，把结论与源码依据写入 `$WORK_DIR/asm_graph/semantics/` 的现有 `regions` 记录。CFG 缺失时以当前源码定位并登记缺口。按需读取 [ABI 与迁移参考](references/go-plan9-asm-amd64-to-arm64-reference.md)及[版本能力](../references/go-version-capabilities.md)。
3. **判定候选并复用现有资源**。按[阶段 4 候选判定表](../references/kunpeng-920b-performance.md#阶段-4逐函数建立候选)逐区域核对语义、目标 ISA 和项目工具链，确定要生成的 SVE、NEON 和 ARM64 标量候选，或记录仅标量兼容及待验证的依据。按函数契约检索[整函数模板](../references/plan9-template-library.md)，让区域语义记录查找同一契约下的[代码块](../references/plan9-block-library.md)实现，保留适用及待验证的标量、NEON、SVE 路线。对其余指令查询[条件化映射](references/plan9-corpus-integration.md)。登记匹配区域数、可复用区域数、资源 ID 及缺口。整函数模板与可独立改写的区域可各自提出候选，阶段 5 再按实际入口的实测选型。
4. **生成前逐函数落盘并固定最小差分用例**。按[候选记录要求](references/plan9-corpus-integration.md#阶段-4--5--6-的记录)，在 `$WORK_DIR/reports/source_changes.txt` 写入语义记录路径、源文件、函数、`candidate_id` 与 `revision`，登记三类资源的拟用、未命中或不适用及依据。为同一函数的可比候选固定共同的正确性对照、具名差分用例、输入或种子及预期断言。按[语义测试模板](../references/plan9-test-templates.md)核对已有测试，选择用例并在 `WORK_DIR` 生成缺失的测试。适用范围外的用例和专项驱动按[最小差分与覆盖计划](../references/plan9-coverage.md#清单与缺失用例)准备。登记完成后再生成。零命中、临时试生成和最终不接入的候选同样执行。未生成的函数仍记录资源核对及原因。
5. **生成并核对实际用法**：按已核对的模板或条件化映射实例化、组合；模型补齐已登记的逻辑缺口。按候选与版本对照生成清单、实际源码和语义契约，追加三类资源的实际用法、与计划的差异、模型补写位置及依据、生成产物或失败诊断。保留每代证据交阶段 5 验证。
6. **探测实际编码路线**。阶段 2 的 WORD 记录提供静态线索，阶段 3 的决定提供条件授权。在目标机满足所需 ISA 条件时，对适用 SVE 候选使用 `--encoding auto`，传入阶段 1 锁定的 Go 工具链和该包实际汇编参数，在项目外探测所需指令和操作数。原生探测通过则生成 Plan 9 助记符。确认缺少汇编器支持且已有授权覆盖时，按[模板库授权接口](../references/plan9-template-library.md#阶段-3-授权接口)登记精确 `scope` 和编码器再生成 WORD。委托内发现新函数或工具时直接按该接口派生，阶段 4/5 不回到阶段 3 重复确认。方言、探针或参数错误先诊断，授权不足或条件不成立时验证可行的非 WORD 路线并记录缺口。保持调用、符号引用和栈变化对 Go 工具链可见。
7. 保留 amd64 接口和实现，在候选副本准备 arm64 CPU 特性分派。SVE 未选中时初始化不得提前执行专属指令。默认复用已有 CPU 检测，新增依赖必须兼容原 Go 版本。候选及分派待阶段 5 比较、选定并验收，按[性能选型规则](../references/kunpeng-920b-performance.md#阶段-5收益口径与强制采用)复验包含分派开销的实际入口。
8. 纯 Go 可作为正确性参考。只有以上汇编路线不能满足要求时，才可按阶段 3 直接决定或统一委托自动选择并记录纯 Go 回退作为迁移实现；不能因此省略可行汇编候选的验证。按阶段 3 已有授权和源函数契约核对浮点归约顺序与 FMA 语义。缺少语义变更授权时继续评估保语义候选。

- 先读取适用范围、§1～§3、§9；手写 arm64 时按 ABI/原子/向量/syscall 场景读取 §4～§6。两种方案均须读取 §7～§8：本阶段完成适配与静态风险核查，记录验证计划；最终双架构编译、运行、专项与性能验证由阶段 5 执行。
- **查询新增映射语料**：按[语料接入说明](references/plan9-corpus-integration.md)先核对共同前提，再从配套 CSV 检索实际指令形式和 S/V/C/M 规则；按命中编号读取 Markdown 的成立条件与证据。向量同时读取 KR 路线、父项与受限子项，未命中或条件不满足不能按助记符相似性强套规则。
- 先从 `$WORK_DIR/reports/user_decisions.txt` 读取逐项 Go 汇编决策；缺失则回到用户确认流程，不自行假定，不继承 CGO 的 `SIMD_STRATEGY`。用户已确认的方案优先于下方通用建议。
- 纯 Go 替代仍保留 amd64 能力，并隔离函数声明和实现，避免重复定义。记录文件/函数、方案、风险和验证要求到 `$WORK_DIR/reports/fix_history.txt`，供阶段 5 使用。使用语料时按接入说明一并记录 `corpus_ids`、`parent_ids`、`vector_route_id`、`original_category`、`selected_route`、`route_category`、`conditions_checked`、`toolchain`、`cpu_features`、`vl`、`verification_status`；可用对应自然语言字段，无关项填“不适用”。D/E/U 与验证状态分开，未满足的条件和证据缺口不能省略。
- 仅凭 `.s` 后缀不能判断类型；CGO 的 GNU/GAS 汇编、C 内联汇编、编译器生成汇编不适用该参考。无相关问题时不加载。
- 仍须遵循“扫描完成 → 读取用户决策和相关参考 → 源码适配”的顺序；参考不替代扫描、确认或目标机验证。

**SIMD 汇编 SVE 性能路线分流（条件委托）**：待迁移汇编确认为手写 Plan9 且含 SIMD 指令（SSE2 及以上），且阶段 3 用户决策选择了 SVE 性能路线时，本节不再走下方方法一/方法二，改为**委托 [simd-sve-migration](../simd-sve-migration/SKILL.md) 子 Skill**执行（含 P0 门禁实验与多候选转换）。其 P0 失败时按该子 Skill 的回退规则回到本节常规流程。用户未选 SVE 路线、或汇编为标量/非 SIMD 代码时，本节常规流程（方法一/方法二）不变。Go 汇编的 SVE 决策与 CGO 的 `SIMD_STRATEGY` 相互独立，不互相继承。语料的 `SVE2>SVE>NEON` 是已有性能路线内、满足目标能力和工具链条件后的候选顺序，不覆盖用户已选方案、已验证 arm64 资产和内核分派矩阵；不因语料含 SVE2 自动启用专项路线、升级工具链或重新询问已确认项。

**方法一：创建 arm64 对应的汇编文件**

对主项目的普通 Plan 9 候选执行[配方归档](../references/plan9-replay-and-delivery.md#阶段-4-与-5-的候选归档)。生成并在隔离副本接入后，使用固定的 `differential_tests` 和实际 `inputs` 运行 `plan9_replay.py record`，在 `source_changes.txt` 写入归档路径及摘要。失败的生成同样归档实际参数、可取得的产物及日志。交给阶段 5 的材料包括锁定的 Go 工具链、最小差分用例和该代可复现的完整接入改动。

复杂函数可评估整函数汇编和可独立验证的子路径。按实际接口核对边界条件、错误行为、状态变化和副作用，再实现并验证可行候选。预估收益有限或状态依赖复杂时，仍按既有流程完成可行候选的边界验证和性能比较。不能证明等价或尚未验证的路径保持未接入。即使最终仅保留原实现，也按候选 ID 与版本保留完整和分段路线的实际资源用法、生成、修复、差分失败或未执行及退出原因，供报告第八节查询。涉及完整/分段迁移取舍时，把原问题、各候选和实际选择写入 `user_decisions.txt`，验证证据与函数改动通过 `decision_id` 关联。

没有已有性能证据时，保留可运行基线供阶段 5 测量，同时建立当前可判断适用的候选。阶段 5 发现需要新增或改写的实现时返回本节，按受影响范围更新候选。每函数的评估、候选状态、适用条件和验证计划写入现有 `source_changes.txt`，分别记录具体不适用依据与实现或验证缺口。

生成前的记录保留原样；每次尝试、改动、模型补写或撤回都追加记录，关联原规则或模板、具体改动、适用条件和验证计划。文件级变更按位置记录，影响函数时关联其候选。阶段 4 向 `source_changes.txt` 追加，阶段 5 按同一候选与版本续写 `fix_history.txt`。旧候选快照或复现补丁、验证文件和日志均保存在项目外工作目录。

#### 4.2.2.2 版本、构建约束与验证交接

**禁止机械映射指令**：Go 汇编语法不是 GAS；标量位计数不能直接替换为向量计数，原子与屏障须按内存序实现，LSE 等可选指令须核对 CPU 支持和回退。详见共享参考 §2。语料中的 D 仅在对应形式的全部前提成立时适用；E 需落实完整展开；U 或未覆盖形式保留诊断，按用户已确认的替代方案处理或记录未解决项，不静默忽略操作。

**方法二：使用纯 Go 替代**

用户已选择纯 Go 替代时，可使用保持同等语义的纯 Go 实现（正确性与性能仍需阶段 5 验证）。完整可编译示例（byteswap 的纯 Go 替代 + build tags 处理）见 [migration-cases/generic-kunpeng-migration-cases.md](../sourcecode-build-verify/references/migration-cases/generic-kunpeng-migration-cases.md) GENERIC-01，此处不重复贴码。

> **迁移建议**：未确认方案时优先推荐纯 Go 替代；执行时遵循阶段 3 的逐项用户决策。上例仅在 arm64 编译，原 amd64 汇编函数的无函数体声明需限制为 amd64，避免与 arm64 的 Go 函数体重复声明。仅在性能关键路径且用户选择手写汇编时使用方法一。

**确保 build tags 正确**

每个架构特定的汇编文件必须有正确的 build tags：

```
// src/math/byteswap_amd64.s
//go:build amd64

#include "textflag.h"

// 汇编实现...
```

```
// src/math/byteswap_arm64.s
//go:build arm64

#include "textflag.h"

// ARM 汇编实现...
```

方法一/方法二的通用硬约束（2026-11 go-mig-v2 合并补入）：

- 保持项目 Go 版本和发行方；对 Go 1.16 等旧版，保留有效的 `// +build`，需要双版本兼容时与 `//go:build` 表达同一约束。文件后缀仍须以 `_arm64.go` / `_arm64.s` 或 `_amd64.go` / `_amd64.s` 结尾。
- ABI0 参数/返回区、专用寄存器、栈增长、GC 指针信息及外部调用按项目工具链验证。不能复制编译器 `<ABIInternal>` 输出充当普通包汇编。
- 普通模板或编码工具无法处理某一形式时，由模型生成适当的 Plan 9 结构、包装或重定位；不可用数值 WORD 隐藏未解决的栈/调用元数据，也不因复杂度停止分析。
- 原子汇编沿用原有重试和退出契约。覆盖计划仅登记待迁移函数已有的耗尽出口，禁止为测试覆盖率新增或调整业务汇编的重试上限及退出逻辑。
- 阶段 4 固定比较用的最小差分输入和断言，记录待补的覆盖与专项验证。阶段 5 执行候选比较，再按[覆盖规则](../references/plan9-coverage.md)针对最终实现补齐用例、取证及验收。未执行或未覆盖的项目标明缺口，amd64 保留兼容构建核验。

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

**CGO 代码中的架构隔离示例**：完整可编译示例（AVX/NEON/标量三路 `#if` 隔离的 `simd_add`）见 [migration-cases/generic-kunpeng-migration-cases.md](../sourcecode-build-verify/references/migration-cases/generic-kunpeng-migration-cases.md) GENERIC-02，此处不再重复贴码。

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

独立 C/C++ 委托结果先按 [Native 迁移参考](references/native-loader-migration.md) §4～§5 核对修改范围；涉及 Native 生成物时，仅核对工具生成记录、产物存在性、接口声明及构建/分发配置，不分析生成代码逻辑或元数据内部含义。确认 NEON 保底，且当前 CPU 支持 SVE 时已通过工具额外生成并接入 SVE 路线。下方 CGO 残留检查与手写汇编文件配对仍按原范围执行，排除 Native 生成物。不能因 JIT 产物没有同名 `_arm64.s` 而改写为手写汇编或纯 Go，也不能因 SL 产物是 `.s` 而手工改写；其完整性由工具记录与后续构建、黑盒测试结果判断。

全部报告条目处理完毕后，执行以下检查，确认没有遗漏：

### 4.3.1 残留 x86 专属代码检查

先按阶段 2/4 的来源记录建立文件数组 `STAGE4_CGO_FILES`（普通 Go 文件中的 CGO）与 `STAGE4_PLAN9_FILES`（确认的手写 Plan9）；元素为具体绝对路径。覆盖本项目及实际采用的 vendor/replace 依赖，但排除 Native 实现/生成物、来源未明文件和独立 C/C++ 委托范围。数组未建立或为空时记录不适用/证据缺口，不能退回全目录内容搜索。

```bash
# 结果仅为待核对位置；宏保护在其他行，不能用 grep -v 判断是否已经隔离。
if [ "${#STAGE4_CGO_FILES[@]}" -gt 0 ]; then
    rg -n '_mm|_mm256|_mm512|__m128|__m256|__m512|__asm__|asm volatile' -- "${STAGE4_CGO_FILES[@]}"
fi
```

对每个命中位置查看其非生成源码的条件编译上下文，确认符合阶段 3 已选 CGO 策略。对 `STAGE4_PLAN9_FILES` 则按阶段 4 改造记录逐函数核对：

- 保留的 amd64 实现、声明与构建选择正常；arm64 实际选择的符号/签名和 OS/tag 条件相符。
- 选手写汇编时核查实际 arm64 实现及语料条件；选纯 Go 时核查 Go 实现与声明隔离；选禁用时核查功能及调用端隔离。SIMD 专项若尚处于隔离候选择优，按候选完整项目树核查实现、声明与构建约束，记录正式集成待阶段 5 完成；不能把候选存在当作正式项目已迁移完成。
- 不要求每个 `_amd64.s` 都有同名 `_arm64.s`，也不把存在同名文件当作适配成功；纯 Go 回退、合并实现、已确认禁用均按实际符号和构建路径判断。缺实现、来源或条件证据时记录未解决项。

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

- [ ] **4.2.0-prelude** 相关 CGO 项已按 `user_decisions.txt` 确定 `SIMD_STRATEGY`（neon/ksl/disable）；无相关 CGO 项时标“不适用”，未从 Plan9 决策推导 CGO 策略
- [ ] **4.2.1** arm64 构建配置已添加（go mod 环境变量 / Bazel 配置段 / Blade 版本）
- [ ] **4.2.2** 已按来源分流处理普通 Plan 9 与 Native。普通 Plan 9 已逐函数落盘语义并评估向量化，在首次生成前登记候选与三类资源的核对结果；每轮生成、实际用法及模型补写均已追加，失败或撤回记录和证据已保留，并记录验证计划、WORD 授权和必要回退
- [ ] **4.2.3** 所有 CGO 代码中的 x86 intrinsics 已按 `SIMD_STRATEGY` 处理（NEON 替代 / avx2ki 兼容层 / 禁用）
- [ ] **4.2.4** 所有 CGO 代码中的 x86 内联汇编已用 ARM 等价或 GCC 内置函数替代

**Suggestion 级别（建议完成）：**

- [ ] **4.2.5** 缺少 arm64 build tags 的文件已补全
- [ ] **4.2.6** 类型大小假设已排查并改用明确宽度类型
- [ ] **4.2.7** 平台特定 API 调用已改用跨平台标准库

**通用完整性检查：**

- [ ] 已对限域搜索命中项核对实际架构保护，并按符号/签名和已选方案检查 arm64 汇编、Go 回退或明确禁用；未将搜索零结果视为语义证明
- [ ] 修改清单已记录到 `$WORK_DIR/reports/source_changes.txt`；实际 Go 工具链、语料及模板命中、生成参数、WORD 作用范围和配方归档路径已按需一并写入
- [ ] 使用 Plan9 语料时，已在 `fix_history.txt` 记录规则及父子关系、选定路线、成立条件、实际工具链/能力/VL、证据缺口和阶段 5 验证计划
- [ ] 扫描或授权缺口已注明受影响项、保留路径和恢复条件，未完成项已交阶段 6 汇总
- [ ] 实际发生 Native 变更时，已记录源头风格、原 JIT/SL 模式、NEON/按需 SVE 的改造、重新生成和集成证据
- [ ] 确认所有修改中 x86 代码路径未被删除（最小侵入原则）
