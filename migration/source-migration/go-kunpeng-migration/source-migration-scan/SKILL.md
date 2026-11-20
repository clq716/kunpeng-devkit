---
name: source-migration-scan
description: Go 鲲鹏迁移的源码迁移扫描子 Skill。作为 go-kunpeng-migration 阶段 4 被调用，或用户需要对 Go 项目执行鲲鹏 DevKit 扫描、处理 Go 汇编 x86 指令、CGO 中的 x86 代码、补全 build tags 或适配 arm64 构建配置时使用。负责先生成并分析 DevKit 扫描报告，再依据报告完成架构相关源码和构建系统改造。不负责通用环境准备、依赖兼容性分析和最终编译验证。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 阶段 4：源码迁移扫描与适配

本文档描述如何运行华为鲲鹏 DevKit 对 Go 源码进行 x86 兼容性扫描，以及如何根据扫描报告对源码进行架构适配修改。

> **范围说明**：本文档涵盖 DevKit 工具调用（`-s go`）、Go 汇编迁移、CGO 中 x86 代码适配、build tags 补全、平台特定代码处理，以及构建系统配置的架构适配。

> **前置条件**：阶段 3 用户确认已完成，私有依赖的 kunpeng 兼容性信息已获取。

按主流程的[工作目录约定](../SKILL.md#工作目录约定)使用 `PROJECT_ROOT="$WORK_DIR/source"`。独立调用时同样先按约定准备临时源码树。DevKit 扫描、构建配置修改、普通 Plan 9/CGO 迁移、Native 生成和委托的接入均使用工作区内的路径。在执行工具或委托前核对工作目录、写入目标和符号链接解析路径，写入须留在 `WORK_DIR` 内的指定目录。原始 `SOURCE_ROOT` 全程只读。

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

若上述均未找到，先核对阶段 1 环境检测报告的 DevKit 记录——缺失已作为待确认项在阶段 3 处理时，**沿用用户已确认的处理方式**（提供路径 / 自动下载），不重复提问。环境报告无记录时，**不得跳过扫描**，**必须**向用户提问让其决策如何处理：

```
question: "未在系统中检测到 DevKit，如何继续阶段 4 扫描？"
options:
  - id: provide_path   label: "我知道路径，手动提供 DevKit 安装路径"
  - id: download       label: "由 Skill 自动下载安装 DevKit"
  - id: abort          label: "中止阶段 4"
```

按用户选择处理：

- **provide_path**：用户给出路径后，将其作为 `DEVKIT` 继续后续步骤；若该路径 `--version` 仍失败，回到本提问
- **download**：由 agent 执行 DevKit 下载安装逻辑（详见下方 4.1.1.1），安装完成后继续后续步骤
- **abort**：终止阶段 4，不进入 4.2

#### 4.1.1.1 自动下载安装 DevKit

用户选择 `download` 时，agent **必须读取文件** `references/devkit-download.md` 按其中步骤执行：从华为云镜像站动态匹配最新 `DevKit-CLI-*-Linux-Kunpeng.tar.gz`，下载解压并验证 `--version`，最终将路径赋值给 `DEVKIT` 变量供 4.1.2 使用。失败时回到 4.1.1 提问。

### 4.1.2 确认扫描参数

根据阶段 1 `environment-prepare/SKILL.md` 的构建系统检测结果，确定 `-b` 参数：

| 构建系统 | `-b` 参数值 |
|----------|------------|
| Bazel | `bazel` |
| Make | `make` |
| Blade/其他 | `other` |
| go mod（Go 原生） | `other` |

> **封装层项目**：按阶段 1 表五的**主构建系统**取 `-b`——主=go mod 时传 `other`（即使存在 Makefile 封装）；封装层仅写入报告记录，阶段 5 编译命令按封装层实际入口执行。

> **Go 源码类型**：使用 `-s go` 指定扫描 Go 源码。若项目同时包含 CGO 的 C 代码和汇编，可使用 `-s go,c,c++,asm` 多类型扫描。

### 4.1.3 执行扫描

```bash
cd "$PROJECT_ROOT" || exit 1
DEVKIT_REPORT_DIR="$WORK_DIR/reports/devkit-$(date +%Y%m%d%H%M%S)"
mkdir -p "$DEVKIT_REPORT_DIR"

"$DEVKIT" porting src-mig \
  -i "$PROJECT_ROOT" \
  -s go \
  -b <bazel|make|other> \
  -r all \
  -o "$DEVKIT_REPORT_DIR" \
  2>&1 | tee "$WORK_DIR/reports/devkit-scan.log"
```

> `-s go` 指定扫描 Go 源码类型。`-r all` 表示扫描所有问题类型。
>
> **扫描范围**：`-i` 指向的副本已在复制时按 `EXCLUDED_DIRS` 排除版本库元数据、AI 智能体目录、IDE 状态与依赖缓存（见[原始源码隔离与补丁交付](../references/migration-workspace.md)）；CPG 出图与后续适配的文件选取同样以该清单为准。扫描报告若仍出现这些目录下的路径（如工具自行遍历命中 `.git` 或 `.zcode` 内文件），一律视为工具噪音不计入迁移范围与修改清单。

> **扫描命令调不起来时**：若 `$DEVKIT porting src-mig` 无法启动，视为已定位的 DevKit 包损坏或架构不符，不要反复重试扫描——回到 4.1.1.1 重新下载安装后再回本步重试；重下仍失败则回 4.1.1 向用户提问。

### 4.1.4 读取并汇总扫描报告

读取扫描报告目录中的 CSV/HTML 报告，汇总问题类型和数量：

```bash
# 查看报告目录
ls -la $DEVKIT_REPORT_DIR/

# 读取 CSV 报告（如果有）
cat $DEVKIT_REPORT_DIR/*.csv 2>/dev/null | head -50
```

**理解报告中的问题修改级别**：

| DevKit 问题修改级别 | 修改策略 |
|---------------------|---------|
| 规则项（Rule） | **必须**采用 DevKit 扫描报告中的建议进行修改，不可跳过 |
| 建议项（Suggestion） | 参考 DevKit 扫描报告中的建议进行修改，酌情执行 |

**Go 项目报告中常见问题类型及对应修改级别**：

| 问题类型 | 修改级别 | 说明 |
|----------|---------|------|
| Go 汇编中使用 x86 专属指令 | **Rule（必须）** | 按 §4.2.2 评估并生成可行的 arm64 性能候选（**DevKit 不覆盖 Plan 9 汇编，实际由阶段 2 登记检出**） |
| CGO 代码中使用 x86 intrinsics（`_mm*` 等） | **Rule（必须）** | 必须用 NEON 替代或架构宏隔离 |
| CGO 代码中使用 x86 内联汇编 | **Rule（必须）** | 必须用 ARM 等价指令或 GCC 内置函数替代 |
| CGO 代码引用 x86 专属头文件 | **Rule（必须）** | 必须用架构条件编译保护 |
| build tags 缺少 arm64 分支 | Suggestion（建议） | 建议补充 `//go:build arm64` 版本文件 |
| 类型大小假设（`int`/`uintptr` 宽度） | Suggestion（建议） | 建议改用明确宽度类型 |
| 字节序假设 | Suggestion（建议） | 建议使用 `encoding/binary` 标准库 |

> **DevKit 对 Plan 9 汇编零覆盖（预期行为，实测确认）**：DevKit 的 Go 扫描器不做 Plan 9 汇编语法（`TEXT ·name(SB)`、`MOVQ x+0(FP)`、CRC32L、MOVOU 等）的 x86 专属指令识别——**0 规则项时，迁移范围仍以阶段 2 入口登记 + 用户确认范围为准**（含手写 Plan 9 汇编的项目）；含 CGO 的项目用 `-s go,c,c++,asm` 多类型扫描仍可获得 C 侧结果。

## 4.2 源码/构建适配修改

扫描完成后，按以下顺序进行源码与构建配置适配。所有修改须遵循**双架构兼容**原则：修改后 x86 和 kunpeng 均能正常编译，不删除任何原有的 x86 实现。

**先按来源分流（仅在命中时执行）**：核对阶段 2 报告，发现独立 C/C++、Sonic Loader JIT 或工具生成的静态 Native 时，必须读取 [Native 迁移参考](references/native-loader-migration.md) §2～§4。独立 C/C++（含 Native 生成链的非生成源码）限域委托 `cpp-kunpeng-migration`；对 Sonic Native 仅识别是否存在及原 JIT/SL 模式，用于 `asm2arm_tool` 参数选择，所有阶段及委托子任务均不得分析生成的 Native 代码具体逻辑。按最新代码获取工具（见 Native 迁移参考 §3），所有 Native 产物仅由 `asm2arm_tool` 按原模式生成并集成。Native 以 NEON 保底；当前 CPU 支持 SVE 时，额外使用配套 SVE 输入和 `--features=+sve` 参数生成 SVE，后续同时保留 NEON/SVE 两条路线；运行时该 SVE 产物已生成且 CPU 支持全部所需特性才选择 SVE，否则选择 NEON。来源不明、必需输入或工具缺失时记录阻塞，不把生成物转交手写 Plan9 或 CGO 流程。

avo 生成源按阶段 3 的路线选择分流：选 avo 生成的按 [avo 生成链迁移参考](references/avo-generation.md) §4 再生成并集成，其文件不进 CPG/算子匹配；选算子匹配的按 §4.2.2 原流程。同一路径只走一条，不双重处理。

**沿用源头代码风格**：本次新增或修改的包、目录、文件、方法、函数、变量和类型均沿用目标项目原有组织与命名。已有 `avx` / `avx2` / `sse` 分层时，在同层增加 `neon` 和按需 `sve`，同一入口对外接口同名；同包架构实现沿用已有内部标识方式，不为迁移强制拆包或重命名无关代码。委托输出、生成模板和集成代码都遵循这一约束。

下列既有 CGO 与手写 Plan9 方法继续用于原有范围；Native 生成链不继承其中的纯 Go 替代或 CGO `SIMD_STRATEGY=disable` 决策，不擅自互换 JIT/SL。委托范围、实际 Native 改造、生成链与模式、重新生成命令及产物、集成与分发变更和未解决项按专用参考记入现有 `fix_history.txt` / `source_changes.txt`，供阶段 5 按来源排错、阶段 6 条件汇总。

> **修改顺序**：
> 1. 4.2.0-prelude（确定 SIMD/CGO 替代策略）— 须最先完成，读取阶段 2 用户决策
> 2. 4.2.1（arm64 构建配置）— 编译前必做基础配置
> 3. 4.2.2 ~ 4.2.7 按 DevKit 扫描报告逐条处理源码问题（Rule 级别优先）

***

### 4.2.0-prelude 确定 SIMD / CGO 替代策略

> **本节须最先执行**：从阶段 3 写入的 `$WORK_DIR/reports/user_decisions.txt` 读取用户对 CGO 中 x86 intrinsics/汇编的替代决策。

读取并解析用户决策文件：

```bash
cat $WORK_DIR/reports/user_decisions.txt
```

按用户选择确定策略变量：

| 决策维度 | 阶段 2 用户选项 | 策略变量取值 | 后续执行路径 |
|---------|---------------|------------|-----------|
| CGO intrinsics 替代 | 使用 NEON 替代 | `SIMD_STRATEGY=neon` | 4.2.3 鲲鹏侧引入 `<arm_neon.h>` 并手写 NEON 实现 |
| CGO intrinsics 替代 | 使用鲲鹏加速库 KSL | `SIMD_STRATEGY=ksl` | 4.2.3 鲲鹏侧引入 `<avx2ki.h>` 兼容层 |
| CGO intrinsics 替代 | 禁用 | `SIMD_STRATEGY=disable` | 4.2.3 策略 C（整体禁用该功能） |

> **未读取到决策时的兜底**：若 `user_decisions.txt` 中缺失对应决策项，**必须向用户提问**确认替代方案，不得自行假定。

***

### 4.2.1 添加 arm64 构建配置

**按构建系统添加 arm64 编译支持：**

#### go mod（Go 原生）

Go 原生支持 arm64 编译，通常无需修改 go.mod。但需确保编译时设置正确的环境变量：

```bash
# ARM 原生编译（在鲲鹏服务器上）
CGO_ENABLED=1 go build -o <output> ./...

# 交叉编译（在 x86 上编译 arm64）
CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc go build -o <output> ./...

# 纯 Go 交叉编译（无 CGO）
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o <output> ./...
```

> **makefile 中的编译命令**：如果项目使用 Makefile 封装 go build，需确保 Makefile 中的编译命令支持 arm64 目标：
> ```makefile
> # Makefile 示例
> build-arm64:
>     CGO_ENABLED=1 GOOS=linux GOARCH=arm64 go build -o bin/app-arm64 ./cmd/app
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

确保 Blade 版本 >= 3.0 以支持 arm64。在 BUILD 文件中：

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

### 4.2.2 处理 Go 汇编文件（Rule 级别）

> 阶段 3 确认范围内可达的 x86 汇编业务入口必须在 arm64 上具有等价实现。按构建条件与实际分派核对入口覆盖。

在 DevKit 扫描完成后，对已确认迁移的普通 Plan 9 执行[属性图、原子规则及算子生成流程](../references/plan9-operator-workflow.md)。涉及识别资产（原子库 / 算子库 / 算子优化库）的结构、新增算子或双引擎差分时，读取[三库架构参考](references/plan9/operator-libraries.md)。同一入口有可达且契约等价的 SSE2、AVX、AVX2、AVX-512 等源向量版本时，优先参考其实际向量工作区域。**候选生成仅来自三库（三库未覆盖跳过政策见主控「核心原则」）。含 SIMD 指令的手写 Plan 9 统一走算子流程（P0 门禁+候选约束）。按项目 Go 的实际支持逐形式使用助记符或经独立核验的 `WORD`，接入真实入口并保留适用回退。阶段 5 先验证差分与分派，再按同入口实测选型。含 SIMD 指令（SSE2 及以上）的手写 Plan 9 统一走算子流程——前置 P0 门禁，按内核分派矩阵与「SVE/NEON 候选生成约束」生成候选；性能交付形态统一为算子流程；方法一（手写 arm64）仅用于兼容迁移场景。

#### 4.2.2.1 Go 汇编迁移方法

**按需必读（阶段 4）**：报告或源码核查发现待迁移的 amd64 Go 手写 Plan9 汇编（如 `TEXT ... (SB)`、`*_amd64.s`）时，选择方案或改写前**必须读取** [Go Plan9 汇编迁移参考](references/plan9/go-plan9-asm-amd64-to-arm64-reference.md)。实际路径为 `$SKILL_DIR/source-migration-scan/references/plan9/go-plan9-asm-amd64-to-arm64-reference.md`，`SKILL_DIR` 指本子 Skill 上一级的 `go-kunpeng-migration` 目录，不是项目目录。阶段 5 反馈需补充技术核查的汇编问题时，也回到本节读取对应内容并更新改造记录。

- 先读取适用范围、§1～§3、§9；手写 arm64 时按 ABI/原子/向量/syscall 场景读取 §4～§6。两种方案均须读取 §7～§8：本阶段完成适配与静态风险核查，记录验证计划；最终双架构编译、运行、专项与性能验证由阶段 5 执行。
- 先从 `$WORK_DIR/reports/user_decisions.txt` 读取阶段 3 的确认记录，核对迁移范围和基线路径。Go 汇编独立于 CGO 的 `SIMD_STRATEGY`。已确认范围内按性能优先规则生成候选。
- 纯 Go 替代仍保留 amd64 能力，并隔离函数声明和实现，避免重复定义。记录文件/函数、方案、风险和验证要求到 `$WORK_DIR/reports/fix_history.txt`，供阶段 5 使用。
- 仅凭 `.s` 后缀不能判断类型；CGO 的 GNU/GAS 汇编、C 内联汇编、编译器生成汇编不适用该参考。无相关问题时不加载。
- 仍须遵循“扫描完成 → 读取用户决策和相关参考 → 源码适配”的顺序；参考不替代扫描、确认或目标机验证。

**多档位项目分流（条件执行）**：源码核查发现同一实际入口存在多个档位变体（`detect_*.s` 特性检测梯、`ArchV<n>`/`V<n>` 内核命名、宿主 `>=`/`switch` 档位分发、函数值分派）时，先用 `$SKILL_DIR/scripts/plan9_tier_select.py --cpg ... --matches ... [--coverage ...]` 输出源档排序提案，再**按 [isa-tier-dispatch 参考](references/plan9/isa-tier-dispatch.md) 执行**源档选择（E 覆盖驱动）、arm64 目标阶梯构建与默认双候选（NEON+SVE）规则。脚本输出为提案：agent 确认分组与契约等价后，只深读被选档位的区域，其余变体仅登记"合并覆盖"。单档位、无分派结构的项目本段不触发，常规流程不变。

**方法一：创建 arm64 对应的汇编文件**

Go 汇编文件可通过架构后缀或构建标签隔离。以业务入口和实际契约组织 arm64 实现，契约一致的多个源变体可共用一个内核。以下是单个入口按文件后缀隔离的示例。

```
# 原有文件
src/math/byteswap_amd64.s   // x86 汇编实现

# 需新增
src/math/byteswap_arm64.s   // ARM 汇编实现
```

**禁止机械映射指令**：Go 汇编语法不是 GAS；标量位计数不能直接替换为向量计数，原子与屏障须按内存序实现，LSE 等可选指令须核对 CPU 支持和回退。详见共享参考 §2。

**方法二：使用纯 Go 替代**

可用等价纯 Go 实现作为功能参考、实测基线或运行回退。具体编译隔离如下。

```go
// 原有：使用汇编的 byteswap
// src/math/byteswap_amd64.s

// 替代：纯 Go 实现（跨平台，无需汇编）
// src/math/byteswap_arm64.go
//go:build arm64

package math

func Bswap32(v uint32) uint32 {
    return v<<24 | v>>24 | (v&0xFF00)<<8 | (v&0xFF0000)>>8
}

func Bswap64(v uint64) uint64 {
    return uint64(Bswap32(uint32(v)))<<32 | uint64(Bswap32(uint32(v>>32)))
}
```

> 上例仅在 arm64 编译，原汇编函数的无函数体声明须限制为 amd64。对已确认迁移的入口继续生成和测试可行的向量候选，由阶段 5 实测选型。

#### 4.2.2.2 确保 build tags 正确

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

> **ksl 路线前置**：`<avx2ki.h>` 依赖鲲鹏加速库（KSL）已在目标环境安装；缺失时不静默切换策略，记录待确认项（安装 KSL / 改走 neon / disable）交用户确认。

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
>
> **与共享参考的关系**：本表是 CGO 内联汇编场景的速查；BSF/BSR/CMPXCHG/XADD/MFENCE/RDTSC 等指令的语义与映射方向权威规则见共享参考 §2.2（Go 汇编场景同一套语义）。

***

### 4.2.5 补全 build tags（Suggestion 级别）

> **Suggestion（建议）**：报告中标记缺少 arm64 build tags 的文件，建议补充对应的 arm64 版本。

**问题定位**：报告给出有 `//go:build amd64` 但无对应 `//go:build arm64` 的文件。

**修改方法**：

1. **检查文件内容是否架构相关**：如果文件内容是纯 Go 且无平台假设，移除 build tags 即可跨平台
2. **如果是架构相关的实现**：创建对应的 arm64 版本文件

**负向标签互斥规则（新增 arm64 实现文件的前置检查，强制）**：

项目常带纯 Go 回退兜底文件，其 tag 含负向标签分支（典型形态 `(!amd64 && !arm64) || noasmtest`——`noasmtest` 等负向标签挂上时该文件对**任何架构**生效，用于阶段 5 的纯 Go 对拍）。新增 `*_arm64.go` 前**必须**：

1. 读取阶段 2 登记的负向语义标签与兜底文件清单（`$WORK_DIR/reports/` 依赖分析记录；未登记时对包内 `grep -l "|| noasmtest"` 及同类 fallback tag 兜底）；
2. 包内存在该类兜底文件时，新增实现文件的 tag **必须显式排除**对应的负向标签（`arm64 && !noasmtest`），否则挂上负向标签构建时实现与兜底同时入选，同名符号重声明；
3. 顺带核对兜底文件自身的 tag：旧式裸 `!amd64` 形态未排除 arm64 时，建议同步升级为 `(!amd64 && !arm64) || noasmtest`，保持"实现文件互斥 + 兜底独占负向标签"的结构（参考典型多架构项目 `internal/cpu` 的 detect 文件组结构）。

违反第 2 条的后果（实测）：`GOARCH=arm64 go build -tags noasmtest` 报 `X redeclared in this block`。

```go
// 原有：src/arch/cache_amd64.go
//go:build amd64

package arch

func CacheLineSize() int {
    return 64 // x86 cache line
}
```

```go
// 新增：src/arch/cache_arm64.go
//go:build arm64 && !noasmtest
// （noasmtest 属阶段 2 登记的负向标签时必须排除；项目无该机制时用 arm64 即可）

package arch

func CacheLineSize() int {
    return 128 // 鲲鹏 cache line（实际值需查询鲲鹏处理器规格）
}
```

> **新增架构时的排除式标签连锁（实测教训）**：项目已有的 `!amd64` 排除式回退文件（`*_other.go`、`detect.go` 等）在 arm64 上同样成立，新增 `*_arm64.go` 时会与之重声明冲突（`cpuArchLevel redeclared`，实测连锁 5 个文件）——所有 `!amd64` 排除式回退文件须统一重审为 `(!amd64 && !arm64) || noasmtest` 类条件（`+build` 行同步）；更稳妥的项目写法是 `amd64 || arm64` 排他式正向标签 + 显式回退。

#### 4.2.5a 负向标签恢复（项目曾整体禁用 arm64 的场景）

> 适用条件：阶段 2 登记"上游通过 `!arm64` 负向标签禁用了全部或大量 arm64 构建"（如 without-arm 分支恢复支持）。
> 此场景的修改主体是**剥离负向标签**而非新增 arm64 实现文件，与上文"补全"路径互为反向。

**分类判定（每处 `!arm64` 逐一过表）**：

| 判定 | 条件 | 操作 |
|---|---|---|
| **可剥** | 文件内容为纯 Go、无架构专属代码（无汇编、无平台 API、无类型宽度假设） | 移除 `!arm64`（`//go:build` 行与 `+build` 行同步修改） |
| **须保留** | 文件为范围外架构专属（如 `darwin/arm64`、`windows/arm64` 的实现） | 保留原样，与阶段 3 确认的迁移范围一致 |
| **须拆分** | 版本约束与架构约束合取（如 `go1.17 && !arm64`） | 保留版本约束、剥离架构约束：`go1.17` / `!go1.17` |
| **须新增** | 文件含 arm64 专属逻辑但 arm64 版本不存在 | 走 4.2.2（Go 汇编）或 4.2.5 上文的"新增 arm64 文件"路径 |

**互斥核查（强制，改完后执行）**：

```bash
cd <迁移副本>
go list -f '{{.GoFiles}} {{.IgnoredGoFiles}}' ./... > /tmp/arm64_files.txt
GOARCH=amd64 go list -f '{{.GoFiles}}' ./... > /tmp/amd64_files.txt
```

- 同一包内 arm64 与 amd64 文件集**不得有交集**（同名符号重声明）。
- 兜底文件（`!amd64 && !arm64` 形态）在两个架构下都不得与实现文件同时入选。
- 版本拆分后的文件（如 `go1.17`）须确认在目标 Go 版本下正确入选/排除。

**实测案例规模参考**：gomonkey without-arm 分支恢复 linux/arm64——27 处 `!arm64` 剥离 + 7 个新增 arm64 实现文件，互斥核查通过后全量测试一次性全绿。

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

独立 C/C++ 委托结果先按 [Native 迁移参考](references/native-loader-migration.md) §4～§5 核对修改范围；涉及 Native 生成物时，仅核对工具生成记录、产物存在性、接口声明及构建/分发配置，不分析生成代码逻辑或元数据内部含义。确认 NEON 保底，且当前 CPU 支持 SVE 时已通过工具额外生成并接入 SVE 路线。下方 CGO 残留检查与普通 Plan 9 入口核对各自使用已确认的源码范围，排除 Native 生成物与已选 avo 生成路线的产物。JIT/SL 产物保持工具生成形态（即使 JIT 产物无同名 `_arm64.s`、SL 产物是 `.s`）；其完整性由工具记录与后续构建、黑盒测试结果判断。

全部报告条目处理完毕后，执行以下检查，确认没有遗漏：

### 4.3.1 残留 x86 专属代码检查

```bash
# 检查 CGO 代码中是否还有未隔离的 x86 intrinsics
grep -rn --exclude-dir={.git,.svn,.hg,.idea,.vscode,.vs,.zcode,.opencode,.claude,.cursor,.codex,.continue,.codeium,.tabnine,.windsurf,.trae,.cline,.copilot,.roo,.augment,.agent,node_modules,.venv,venv,__pycache__,.cache,.gradle,.tox,.pytest_cache,.mypy_cache,.devcontainer} '_mm\|_mm256\|_mm512\|__m128\|__m256\|__m512' \
  --include="*.go" $PROJECT_ROOT \
  | grep -v '__x86_64__\|__aarch64__\|//.*_mm'

# 检查是否还有未隔离的 x86 内联汇编
grep -rn --exclude-dir={.git,.svn,.hg,.idea,.vscode,.vs,.zcode,.opencode,.claude,.cursor,.codex,.continue,.codeium,.tabnine,.windsurf,.trae,.cline,.copilot,.roo,.augment,.agent,node_modules,.venv,venv,__pycache__,.cache,.gradle,.tox,.pytest_cache,.mypy_cache,.devcontainer} '__asm__\|asm volatile' --include="*.go" $PROJECT_ROOT \
  | grep -v '__x86_64__\|__aarch64__\|#if'
```

> **命中复核规则**：行级 grep 无法判断多行架构宏块——命中行位于 `#if defined(__x86_64__)` 等架构条件分支内的，视为已隔离（合法保留的 x86 实现），不算残留；只有既无架构宏保护、又无 arm64 等价实现的新增命中才算残留，逐条进入修复。

普通 Plan 9 按阶段 2 登记的实际入口和已确认范围核对 arm64 的 Go 声明、源文件构建条件、调用路径和回退。对每个源符号标明对应的 arm64 实现、共用的内核或待补证项。实际选中的文件和真实分派由阶段 5 验证。

### 4.3.1a 负向标签互斥检查（新增 arm64 文件后必做）

对本次新增/修改 tag 的 Go 文件所在包，静态核查"同符号在任意构建标签组合下至多一个实现文件命中"。兜底标签（`noasmtest` 等阶段 2 登记的负向标签）挂上时，实现文件与纯 Go 兜底同时入选会直接重声明：

```bash
# 每个本次触碰过的包执行：负向标签下逐符号收集命中文件数
PKG=<相对包路径>
for SYM in $(GOOS=linux GOARCH=arm64 go list -f '{{.GoFiles}}' -tags noasmtest "$PKG" 2>/dev/null \
    && grep -h '^func ' "$PKG"/*.go | grep -oE 'func [A-Za-z_][A-Za-z0-9_]*' | sort -u | awk '{print $2}'); do
    HITS=$(GOOS=linux GOARCH=arm64 go list -f '{{range .GoFiles}}{{println .}}{{end}}' -tags noasmtest "$PKG" \
        | while read -r F; do grep -l "func ${SYM}(" "$PKG/$F" 2>/dev/null; done | sort -u | wc -l)
    [ "$HITS" -gt 1 ] && echo "互斥冲突: $SYM 命中 $HITS 个文件（noasmtest 下重声明）"
done
```

更直接的对拍预检（快速路径，能抓绝大多数形态）：

```bash
GOOS=linux GOARCH=arm64 go build -tags noasmtest ./... && echo "noasmtest 构建通过"
GOOS=linux GOARCH=amd64 go build -tags noasmtest ./... && echo "amd64 noasmtest 构建通过"
```

冲突处理：实现文件补 `!noasmtest` 排除（§4.2.5 互斥规则）；兜底文件 tag 非独占负向标签时同步升级为 `(!amd64 && !arm64) || noasmtest` 形态。检查结果记入 `fix_history.txt`。

### 4.3.2 记录修改清单

本次实际修改、重新生成或集成 Native 时，在既有 `fix_history.txt` / `source_changes.txt` 中保存对应源文件/入口、原模式与命名、NEON/按需 SVE 生成记录、产物路径、集成和分发变更及验证状态；不能只用 diff 统计代替这些证据，也不把仅识别到 Native 记为已改造。

```bash
# 记录临时源码相对迁移基线的改动，包含新增文件
{
  git -C "$PROJECT_ROOT" diff --stat HEAD
  git -C "$PROJECT_ROOT" status --short --untracked-files=all
} >> "$WORK_DIR/reports/source_changes.txt"
```

***

## 4.4 修改完成检查清单

**Rule 级别（必须完成）：**

- [ ] **4.2.0-prelude** 已读取 `user_decisions.txt` 并确定 `SIMD_STRATEGY`（neon/ksl/disable）
- [ ] **4.2.1** arm64 构建配置已添加（go mod 环境变量 / Bazel 配置段 / Blade 版本）
- [ ] **4.2.2** 已评估迁移范围内各 Plan 9 入口，已生成并接入可行的 SVE 候选，已将候选和基线交给阶段 5。仍待补齐的技术证据随入口记录。
- [ ] **4.2.3** 所有 CGO 代码中的 x86 intrinsics 已按 `SIMD_STRATEGY` 处理（NEON 替代 / avx2ki 兼容层 / 禁用）
- [ ] **4.2.4** 所有 CGO 代码中的 x86 内联汇编已用 ARM 等价或 GCC 内置函数替代

**Suggestion 级别（建议完成）：**

- [ ] **4.2.5** 缺少 arm64 build tags 的文件已补全，新增实现文件已通过负向标签互斥检查（§4.2.5 规则）
- [ ] **4.2.6** 类型大小假设已排查并改用明确宽度类型
- [ ] **4.2.7** 平台特定 API 调用已改用跨平台标准库

**通用完整性检查：**

- [ ] 残留检查通过（`grep` 无遗漏的未保护 x86 代码）
- [ ] 负向标签互斥检查通过（§4.3.1a：noasmtest 等标签下构建无重声明）
- [ ] 修改清单已记录到 `$WORK_DIR/reports/source_changes.txt`
- [ ] 实际发生 Native 变更时，已记录源头风格、原 JIT/SL 模式、NEON/按需 SVE 的改造、重新生成和集成证据
- [ ] 确认所有修改中 x86 代码路径未被删除（最小侵入原则）
