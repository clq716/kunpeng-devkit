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

> **前置条件**：阶段 3 用户确认已完成，私有依赖的 kunpeng 兼容性信息已获取。扫描和改造的 `PROJECT_ROOT` 按 [工作目录约定](../references/migration-workspace.md) 指向新版副本。独立调用涉及写入时也先准备副本。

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

若上述均未找到，**不得跳过扫描**。复用阶段 3 已确认的工具准备方案；无授权时登记新增事项并返回主控阶段 3，集中询问：

```
question: "未在系统中检测到 DevKit，如何继续阶段 4 扫描？"
options:
  - id: provide_path   label: "我知道路径，手动提供 DevKit 安装路径"
  - id: download       label: "由 Skill 自动下载安装 DevKit"
  - id: abort          label: "中止阶段 4"
```

按用户选择处理：

- **provide_path**：用户给出路径后，将其作为 `DEVKIT` 继续后续步骤；若该路径 `--version` 仍失败，返回阶段 3 补充确认
- **download**：由 agent 执行 DevKit 下载安装逻辑（详见下方 4.1.1.1），安装完成后继续后续步骤
- **abort**：终止阶段 4，不进入 4.2

#### 4.1.1.1 自动下载安装 DevKit

用户选择 `download` 时，agent **必须读取文件** `references/devkit-download.md` 按其中步骤执行：从华为云镜像站动态匹配最新 `DevKit-CLI-*-Linux-Kunpeng.tar.gz`，下载解压并验证 `--version`，最终将路径赋值给 `DEVKIT` 变量供 4.1.2 使用。失败且超出既有授权时返回主控阶段 3 补充确认。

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
cd "$PROJECT_ROOT"

"$DEVKIT" porting src-mig \
  -i "$PROJECT_ROOT" \
  -s go \
  -b <bazel|make|other> \
  -r all \
  -o "$DEVKIT_REPORT_DIR" \
  2>&1 | tee "$WORK_DIR/reports/devkit-scan.log"
```

> `-s go` 指定扫描 Go 源码类型。`-r all` 表示扫描所有问题类型。

> **扫描命令调不起来时**：若 `$DEVKIT porting src-mig` 无法启动，视为已定位的 DevKit 包损坏或架构不符，不要反复重试扫描——回到 4.1.1.1 重新下载安装后再回本步重试；重下仍失败则将新事项交主控阶段 3 集中确认。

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

扫描完成后，按以下顺序进行源码与构建配置适配，并处理阶段 2/5 已登记的 arm64 性能热点。报告没有 x86 问题不关闭优化入口；没有 profile 时先建立基线，阶段 5 采样后返回本节。涉及新决策的告知统一交主控阶段 3。所有修改须遵循**双架构兼容**原则：修改后 x86 和 kunpeng 均能正常编译，不删除任何原有的 x86 实现。

**先按来源分流（仅在命中时执行）**：核对阶段 2 报告，发现独立 C/C++、Sonic Loader JIT 或工具生成的静态 Native 时，必须读取 [Native 迁移参考](references/native-loader-migration.md) §2～§4。独立 C/C++（含 Native 生成链的非生成源码）限域委托 `cpp-kunpeng-migration`；对 Sonic Native 仅识别是否存在及原 JIT/SL 模式，用于 `asm2arm_tool` 参数选择，所有阶段及委托子任务均不得分析生成的 Native 代码具体逻辑。按固定提交获取工具，所有 Native 产物仅由 `asm2arm_tool` 按原模式生成并集成。Native 以 NEON 保底；当前 CPU 支持 SVE 时，额外使用配套 SVE 输入和 `--features=+sve` 参数生成 SVE，后续同时保留 NEON/SVE 两条路线；运行时该 SVE 产物已生成且 CPU 支持全部所需特性才选择 SVE，否则选择 NEON。来源不明、必需输入或工具缺失时记录阻塞，不把生成物转交手写 Plan9 或 CGO 流程。

**沿用源头代码风格**：本次新增或修改的包、目录、文件、方法、函数、变量和类型均沿用目标项目原有组织与命名。已有 `avx` / `avx2` / `sse` 分层时，在同层增加 `neon` 和按需 `sve`，同一入口对外接口同名；同包架构实现沿用已有内部标识方式，不为迁移强制拆包或重命名无关代码。委托输出、生成模板和集成代码都遵循这一约束。

下列既有 CGO 与手写 Plan9 方法继续用于原有范围；Native 生成链不继承其中的纯 Go 替代或 CGO `SIMD_STRATEGY=disable` 决策，不擅自互换 JIT/SL。委托范围、实际 Native 改造、生成链与模式、重新生成命令及产物、集成与分发变更和未解决项按专用参考记入现有 `fix_history.txt` / `source_changes.txt`，供阶段 5 按来源排错、阶段 6 条件汇总。

> **修改顺序**：
> 1. 存在 Go 文件内 CGO 时，先执行 4.2.0-prelude 读取阶段 3 的 SIMD/CGO 决策；没有该类代码时标记不适用，不新增 CGO 确认
> 2. 4.2.1（arm64 构建配置）— 编译前必做基础配置
> 3. 4.2.2 ~ 4.2.7 按 DevKit 扫描报告逐条处理源码问题（Rule 级别优先）

***

### 4.2.0-prelude 确定 SIMD / CGO 替代策略

> **仅存在 Go 文件内 CGO 时执行本节**；普通 Plan 9 与 Native 不因缺少 CGO 策略而阻塞。从阶段 3 写入的 `$WORK_DIR/reports/user_decisions.txt` 读取用户对 CGO 中 x86 intrinsics/汇编的替代决策。

读取并解析用户决策文件：

```bash
cat $WORK_DIR/reports/user_decisions.txt
```

按用户选择确定策略变量：

| 决策维度 | 阶段 3 用户选项 | 策略变量取值 | 后续执行路径 |
|---------|---------------|------------|-----------|
| CGO intrinsics 替代 | 使用 NEON 替代 | `SIMD_STRATEGY=neon` | 4.2.3 鲲鹏侧引入 `<arm_neon.h>` 并手写 NEON 实现 |
| CGO intrinsics 替代 | 使用鲲鹏加速库 KSL | `SIMD_STRATEGY=ksl` | 4.2.3 鲲鹏侧引入 `<avx2ki.h>` 兼容层 |
| CGO intrinsics 替代 | 禁用 | `SIMD_STRATEGY=disable` | 4.2.3 策略 C（整体禁用该功能） |

> **未读取到决策时的兜底**：若 `user_decisions.txt` 中缺失对应决策项，登记缺失事项并返回主控阶段 3 确认，不在本阶段自行提问或假定。

***

### 4.2.1 添加 arm64 构建配置

**按构建系统添加 arm64 编译支持：**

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

#### 4.2.2.1 选择与实施

1. 扫描完成后读取阶段 3 的作用范围、实现优先级及 WORD 条件授权；不继承 CGO 策略。缺失或超范围的项交主控阶段 3 增量确认，其余独立项可继续。
2. 按需读取 [Plan 9 ABI 与迁移参考](references/go-plan9-asm-amd64-to-arm64-reference.md)、[版本能力](../references/go-version-capabilities.md)、[模板库](../references/plan9-template-library.md)。整函数模板未命中或需要核对源指令时，读取 [映射语料接入说明](references/plan9-corpus-integration.md)，通过查询器按规则 ID 或源形式加载条件、父子关联与证据。
3. 对范围内每个普通 Plan 9 函数按 [候选覆盖与选型](../references/kunpeng-920b-performance.md#普通-plan-9-的候选覆盖与选型) 分析算法、数据依赖与向量化机会，登记标量及可行向量候选。按语义、项目实际工具链、ABI、ISA、输入与向量长度检索。SVE 优先，并实际生成、验证适用的 NEON 等候选；源实现为标量、兼容迁移、收益未知或已有标量收益都不能豁免。模板历史结果不替代当前项目验证。
4. 整函数模板命中后按项目声明实例化并纳入候选，不以标量模板命中或逐指令翻译代替整函数算法优化。未命中时按 [指令规则与代码块](../references/plan9-block-library.md) 分解函数，由模型确定跨块活跃值、标志位依赖、字段布局与分支出口，绑定参数后组合。语料的 D/E/U 描述规则完整程度，各块的生成、功能和性能证据分别核对。未覆盖的逻辑、外部调用、非叶函数、栈和重定位继续由模型分析。
5. 对命中的 SVE 模板使用 `--encoding auto`，传入阶段 1 锁定的 Go 工具链和该包实际的汇编参数。生成器在项目外探测模板所需指令和操作数，验证通过则输出原生 Plan 9 助记符。只有确认缺少指令支持且阶段 3 授权覆盖时，才由固定编码器生成 WORD。已有条件授权直接复用，不能因维护成本、代码长度或可读性放弃 WORD 候选。方言映射或探针出错时先核对诊断，不当作缺少支持。保持调用、符号引用和栈变化对 Go 工具链可见。
6. 保留 amd64 接口和实现，为 arm64 接入 CPU 特性分派。SVE 未选中时初始化不得提前执行专属指令；默认复用已有 CPU 检测，新增依赖必须兼容原 Go 版本。阶段 5 比较最佳已验证标量与登记的可行向量候选，复验包含分派开销的实际入口，另测原版 arm64 与最终版本的总收益。
7. 纯 Go 可作为正确性参考；只有以上汇编路线不能满足要求、且阶段 3 已确认回退时才作为迁移实现。浮点默认保持源契约，改变归约顺序或 FMA 语义需确认。

没有已有性能证据时，先保留可运行基线，交阶段 5 建立测量后返回本节继续候选实现与调优。每函数的评估、候选状态、适用条件和验证计划写入现有 `source_changes.txt`；具体不适用依据与实现/验证未完成必须分开。阶段 5 按统一完成条件检查覆盖，不能因未实现而遗漏可行路线。

普通 Plan 9 汇编实际新增、修改、删除或重命名后，逐函数、代码块或文件级位置记录改动前后的实现、改动原因和实际优化点。未命中语料或模板的改动也要记录。有命中时，按源位置记录应用结果。模型在应用后补齐能力或改进实现时，关联原规则或模板，写明现有缺口、实际改动、适用范围、可回填内容和验证计划。统一按 [记录字段](references/plan9-corpus-integration.md#阶段-4--5--6-的记录) 写入 `$WORK_DIR/reports/source_changes.txt`，同时保留签名、参数绑定、编码和授权依据。验证文件统一放在项目外工作目录。

#### 4.2.2.2 版本、构建约束与验证交接

- 保持项目 Go 版本和发行方；对 Go 1.16 等旧版，保留有效的 `// +build`，需要双版本兼容时与 `//go:build` 表达同一约束。文件后缀仍须以 `_arm64.go` / `_arm64.s` 或 `_amd64.go` / `_amd64.s` 结尾。
- ABI0 参数/返回区、专用寄存器、栈增长、GC 指针信息及外部调用按项目工具链验证。不能复制编译器 `<ABIInternal>` 输出充当普通包汇编。
- 普通模板或编码工具无法处理某一形式时，由模型生成适当的 Plan 9 结构、包装或重定位；不可用数值 WORD 隐藏未解决的栈/调用元数据，也不因复杂度停止分析。
- 阶段 4 记录静态核查及待执行用例；阶段 5 负责实际版本的双架构编译、差分、边界、调用/runtime 和性能验证。未执行的检查明确标记待验证。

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

缓存行等硬件常量复用项目实际检测或已确认的 920B 规格，不把某一型号的数值推广到全部 arm64。保持同一导出接口并隔离架构实现。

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

```bash
# 检查 CGO 代码中是否还有未隔离的 x86 intrinsics
grep -rn '_mm\|_mm256\|_mm512\|__m128\|__m256\|__m512' \
  --include="*.go" $PROJECT_ROOT \
  | grep -v '__x86_64__\|__aarch64__\|//.*_mm'

# 检查是否还有未隔离的 x86 内联汇编
grep -rn '__asm__\|asm volatile' --include="*.go" $PROJECT_ROOT \
  | grep -v '__x86_64__\|__aarch64__\|#if'

# 检查是否有 amd64 汇编文件缺少 arm64 对应版本
for f in $(find $PROJECT_ROOT -name "*_amd64.s" -not -path "*/vendor/*"); do
    arm64_file="${f%_amd64.s}_arm64.s"
    if [ ! -f "$arm64_file" ]; then
        echo "缺少 arm64 版本: $f"
    fi
done
```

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
- [ ] **4.2.2** 已按来源分流处理普通 Plan 9 与 Native。普通 Plan 9 已逐函数评估算法与向量化，登记可行候选、具体不适用依据或未完成状态及验证计划；实际修改、优化点、WORD 授权和必要回退均有记录
- [ ] **4.2.3** 所有 CGO 代码中的 x86 intrinsics 已按 `SIMD_STRATEGY` 处理（NEON 替代 / avx2ki 兼容层 / 禁用）
- [ ] **4.2.4** 所有 CGO 代码中的 x86 内联汇编已用 ARM 等价或 GCC 内置函数替代

**Suggestion 级别（建议完成）：**

- [ ] **4.2.5** 缺少 arm64 build tags 的文件已补全
- [ ] **4.2.6** 类型大小假设已排查并改用明确宽度类型
- [ ] **4.2.7** 平台特定 API 调用已改用跨平台标准库

**通用完整性检查：**

- [ ] 残留检查通过（`grep` 无遗漏的未保护 x86 代码）
- [ ] 修改清单、实际 Go 工具链、语料及模板命中、应用后的模型改进、生成参数、WORD 作用范围和验证计划已按需写入 `$WORK_DIR/reports/source_changes.txt`
- [ ] 实际发生 Native 变更时，已记录源头风格、原 JIT/SL 模式、NEON/按需 SVE 的改造、重新生成和集成证据
- [ ] 确认所有修改中 x86 代码路径未被删除（最小侵入原则）
