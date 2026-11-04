---
name: dependency-analysis
description: Go 鲲鹏迁移的依赖分析子 Skill。作为 go-kunpeng-migration 阶段 2 被调用，或用户需要分析 Go 项目依赖的鲲鹏（aarch64）兼容性以及查询 kunpeng_confirmed.md 免检清单时使用。负责识别 go.mod 依赖、CGO 的 C 依赖、Go 汇编文件、vendor 预编译二进制、build tags 及私有模块仓库的 ARM 兼容性。不负责环境检测、源码兼容性改造和编译验证。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

## Go 项目依赖分析功能描述

> **执行方式**：作为 go-kunpeng-migration 主 Skill 的阶段 2 子 Skill 调用，由主编排以子 agent 模式拉起执行（调起方式见主 SKILL 文末「调起约定与跨助手适配」）。当用户需要单独分析项目依赖的鲲鹏兼容性、检查预编译二进制架构、排查 CGO 依赖、检查 Go 汇编兼容性、或查询 kunpeng_confirmed.md 免检清单时也可直接调用本子 Skill。
>
> **子 agent 边界**：子 agent **不向用户提问**，检测到的依赖冲突项按「子 agent 待确认项输出契约」写入 `$WORK_DIR/reports/stage_2_pending_items.md`；命中 `kunpeng_confirmed.md` 的依赖写入 `$WORK_DIR/reports/stage_2_switch_list.md` 待切换清单，由主编排在阶段 3 统一处理。

### 阶段 2 执行边界（强制，独立调用同样适用）

本阶段只做**静态分析、现有元数据查询和报告输出**。“兼容性探测”“需检查”“需编译”等表述只表示待判定项或后续工作，不授权执行构建验证。此边界同样适用于本阶段读取的参考、脚本及委托任务。

- **允许**：读取已有源码、依赖声明、生成配置和阶段 1 报告；枚举文件；用 `file` 查询现有二进制类型；查询已安装工具的路径和版本（如 `clang --version`、`llvm-config --version`）。Go 版本/环境查询均须设置 `GOTOOLCHAIN=local`（如 `GOTOOLCHAIN=local go version`、`GOTOOLCHAIN=local go env GOMODCACHE`），失败就记录未知，不自动下载或切换工具链。Sonic Native 仍遵守下文的存在性/JIT/SL 识别边界。
- **禁止**：构建、编译、汇编、链接、代码生成、测试或运行探针，包括 `go build/test/run/install/generate`、`go tool compile/asm/link`、`go list -export`，向 Clang/GCC 输入源码进行预处理、语法检查或编译（含 `-E`、`-fsyntax-only`、`-S`、`-c`），以及执行 `configure`、CMake/Make/Ninja/Bazel/Blade 的配置、构建或测试流程。不得运行项目构建/生成脚本、构建 LLVM/`asm2arm_tool` 或调用 Native 生成流程，也不得下载/安装工具链或执行会修改依赖状态的 `go get`、`go mod tidy/download`。
- **无临时验证例外**：即使只编译一个函数、空程序、最小样例，使用 `go test -run '^$'`，输出到 `/tmp`、`$WORK_DIR`、源码副本或 `/dev/null`，或执行后删除产物，也属于越界。不得通过脚本、容器、远程执行、其他 Skill 或子 agent 间接完成这些操作；不得以“只是探测”“不改项目”“先验证一下”为理由放行。
- **证据不足就停止该项探测**：缺少依赖源码、版本来源或兼容性证据时，记录“未知/待验证”、已有证据、缺失条件和归属阶段；工具/输入准备留给阶段 4，编译与运行验证留给阶段 5，需用户决策的项交阶段 3。不得创建临时源码、模块或工程补证据。**存在待验证项不妨碍完成阶段 2；编译成功不是本阶段完成条件。**
- **写入与结束范围**：仅写本 Skill 规定的分析报告、待确认/待切换清单及首次免检清单模板；报告完成后返回主编排，不自行进入后续阶段。若已经误执行禁止操作，立即停止相关验证和排错，如实记录已执行命令、结果及产物位置并回报主编排，不继续修复或删除记录掩盖越界。

### 输入参数

本子 Skill 接收以下三个路径变量作为输入：

- `<项目绝对路径>` -> `PROJECT_ROOT`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（go-kunpeng-migration skill 目录）

- `SKILL_DIR`：本 skill 自知（go-kunpeng-migration 目录 = 本子 skill 目录的上一层）。
- `PROJECT_ROOT`、`WORK_DIR`：主编排调用时由主编排传入；独立调用时优先从用户提示词取，未提供则向用户提问获取。

支持以下 Go 构建系统的依赖分析：

| 系统 | 关键文件 | 依赖声明方式 |
|------|----------|-------------|
| **go mod**（Go 原生） | `go.mod`, `go.sum` | `require`, `replace`, `module` |
| **Bazel**（rules_go） | `WORKSPACE`, `MODULE.bazel`, `BUILD` | `go_repository`, `http_archive`, `git_repository` |
| **Make** | `Makefile`, `*.mk` | `go build` 封装、`go get` 脚本 |
| **Blade** | `BLADE_ROOT`, `BUILD` | `go_library`, `go_binary`, `deps` |
| **Git Submodule** | `.gitmodules` | `[submodule]` |
| **CGO 依赖** | `*.go`（`import "C"`） | `#cgo LDFLAGS`, `#cgo CFLAGS`, `CFLAGS` |
| **手动脚本** | `*.sh`（`wget`/`curl`） | 直接下载 URL（预编译库） |
| **系统包管理** | `*.sh`（`yum`/`apt`） | `yum install`, `apt-get install` |

---

## 使用流程

### 1. 从环境检测报告读取构建系统

> **从阶段 1 环境检测报告中读取**，不再重复检测。

```bash
REPORT="$WORK_DIR/reports/environment_check_report.md"
cat "$REPORT"
```

> **若环境检测报告不存在**（用户跳过阶段 1 直接执行阶段 2），则回退到自行检测：
> ```bash
> find $PROJECT_ROOT -maxdepth 3 \
>   \( -name "go.mod" -o -name "WORKSPACE" -o -name "Makefile" \
>   -o -name "BLADE_ROOT" -o -name ".gitmodules" \) | sort
> ```

---

### 2. 读取免检清单（全局去重）

**在启动任何仓库分析之前**，先读取全局免检清单，避免对已确认兼容的依赖重复探测：

```bash
# 实例不存在时从 skill 模板复制（首次使用）；实例随 $WORK_DIR 在同一 workspace 内跨项目积累
[ -f "$WORK_DIR/kunpeng_confirmed.md" ] || \
  cp "$SKILL_DIR/dependency-analysis/assets/kunpeng_confirmed_template.md" "$WORK_DIR/kunpeng_confirmed.md"
cat "$WORK_DIR/kunpeng_confirmed.md" 2>/dev/null
```

将免检清单的内容缓存在上下文中，供后续兼容性探测时比对。

> **Native 免检边界**：应用下方免检规则前，先检查当前项目及实际选用的模块源码（含 vendor、replace）是否存在独立 C/C++、Native 生成脚本、Sonic Loader JIT 入口或工具生成的静态 Native。发现时按需读取 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §1；对 Sonic Native 仅识别是否存在及 JIT/SL 模式，用于 `asm2arm_tool` 参数选择，不能因产物是 Go 字节数组而跳过，也不能把生成的 `.s` 归入手写 Plan9。

> **在清单中命中的依赖，已知 ARM 适配方案**：在报告中**展示一条**并标注「已知 ARM 适配，待阶段 3 末尾切换」，把区块记录的 ARM 分支/commit/URL/备注记下供阶段 3 末尾切换，不再探测、不再询问用户。

---

### 3. 分析 Go 模块依赖（go.mod）

#### 3.1 解析 go.mod

```bash
# 读取 go.mod 中的所有依赖
cat $PROJECT_ROOT/go.mod

# 提取 require 块中的依赖
grep -A 999 "^require" $PROJECT_ROOT/go.mod | grep -E "^\s+\S+ \S+" | head -50

# 检查 replace 指令（可能有私有仓库替换）
grep "^replace" $PROJECT_ROOT/go.mod

# 检查 exclude 指令
grep "^exclude" $PROJECT_ROOT/go.mod
```

#### 3.2 Go 模块依赖兼容性判定

**先按来源分类**：独立 C/C++（含 Native 生成链的非生成源码）标记为阶段 4 委托 `cpp-kunpeng-migration`；Sonic Native 仅记录是否存在及原有 JIT/SL 模式，供 `asm2arm_tool` 选择参数，不分析生成代码的具体逻辑。所有 Native 生成及重新生成必须且只能通过该工具，本阶段不迁移或生成。以下常规纯 Go 判定和 CGO/汇编检查只适用于已排除上述 Native 路径的代码。

**Sonic Native 环境检查边界（强制）**：存在 Sonic Native 时，不对其运行环境进行整体验证；仅依据已有环境报告、安装信息及版本命令，判断 LLVM 是否需要下载、LLVM/Clang 版本及定制工具链来源等准备条件，不运行 Native/Loader 测试，不检查 Go runtime/ABI 兼容性或 SVE 实现。将识别结果和准备情况写入现有依赖分析报告，需用户决策的项写入 `stage_2_pending_items.md`，由主编排在阶段 3 告知用户“尚未进行 Native 运行环境整体验证”。SVE 的 CPU 支持判断及生成参数选择留到阶段 4。

Go 模块依赖（纯 Go 库）的 ARM 兼容性判定规则：

| 判定条件 | 结论 | 说明 |
|----------|------|------|
| 开源 Go 模块（github.com/golang/*、golang.org/x/* 等） | **必定兼容** | Go 模块是源码分发，纯 Go 代码原生跨平台 |
| 开源 Go 模块但包含 CGO 或汇编 | **需检查** | 需进一步检查其 CGO 依赖和汇编文件 |
| 私有 Go 模块（公司内部仓库） | **需检查** | 需确认是否包含平台特定代码 |
| replace 指向本地路径 | **需检查** | 本地替换的模块需单独分析 |

> **Go 模块的 ARM 兼容性远优于 C/C++ 依赖**——Go 模块以源码形式分发，纯 Go 代码天然跨平台（GOARCH 无关）。只有当模块内部包含 CGO（`import "C"`）或 Go 汇编（`*.s`）时才需深入检查。

#### 3.3 深入检查含 CGO/汇编的依赖

对于含 CGO 或汇编的 Go 模块依赖，仅检查已有的 GOPATH/GOMODCACHE 源码，优先复用阶段 1 报告中的缓存路径。源码未缓存或路径查询失败时记录待验证，不下载依赖或试编译；不得使用空路径继续扫描。

```bash
# 查询本地缓存路径，不自动下载/切换 Go 工具链
if STAGE2_GOMODCACHE=$(GOTOOLCHAIN=local go env GOMODCACHE) && [ -d "$STAGE2_GOMODCACHE" ]; then
    # 查找已有的特定依赖源码（示例）
    find "$STAGE2_GOMODCACHE" -path "*<依赖名>*" -name "*.go" -exec grep -l 'import "C"' {} \; 2>/dev/null
    find "$STAGE2_GOMODCACHE" -path "*<依赖名>*" -name "*.s" 2>/dev/null
else
    echo "本地模块缓存不可用：记录待验证，不下载或试编译"
fi
```

---

### 4. 分析 CGO 依赖（C/C++ 库）

CGO 依赖是 Go 项目迁移到 ARM 的**核心痛点**。需识别所有 CGO 引用的 C 库并检查其 ARM 兼容性。

#### 4.1 识别 CGO 依赖

```bash
# 搜索所有 CGO 引用
grep -rn 'import "C"' --include="*.go" $PROJECT_ROOT

# 搜索 #cgo 指令（LDFLAGS/CFLAGS 指明链接的 C 库）
grep -rn '#cgo' --include="*.go" $PROJECT_ROOT

# 提取链接的 C 库名（从 LDFLAGS -l 后提取）
grep -rn '#cgo.*LDFLAGS' --include="*.go" $PROJECT_ROOT | grep -oP '\-l\S+'
```

#### 4.2 CGO 依赖 ARM 兼容性检查

对每个 CGO 依赖的 C 库，按以下规则判定：

| C 库类型 | 兼容性判定 | 检查方法 |
|----------|-----------|---------|
| 系统通用库（zlib、openssl、curl、sqlite 等） | **必定兼容** | 主流 Linux ARM 发行版均有对应包 |
| 开源 C 库（有源码） | **待后续编译验证** | 本阶段仅记录需求，阶段 3 确认后由后续阶段执行 |
| 私有 C 库（预编译 .so/.a） | **需检查架构** | `file *.so` 检查是否为 aarch64 |
| 私有 C 库（仅有 x86 版本） | **待确认** | 写入待确认项：从源码编译 / 提供已有包路径 / 禁用 |

```bash
# 检查 CGO 依赖的 C 库在 ARM 环境的可用性
# 示例：检查 libxxx
find / -name "libxxx*.so*" 2>/dev/null | head -5
file /usr/lib/*/libxxx.so 2>/dev/null  # 确认架构
```

#### 4.3 CGO 代码中的 x86 专属代码检查

检查 CGO 代码（Go 文件中 C 部分或引用的 C 头文件）是否包含 x86 专属代码：

```bash
# 搜索 CGO 代码中的 x86 intrinsics
grep -rn '_mm\|_mm256\|_mm512\|__m128\|__m256\|__m512\|immintrin\|emmintrin\|xmmintrin' \
  --include="*.go" $PROJECT_ROOT

# 搜索 CGO 代码中的内联汇编
grep -rn '__asm__\|asm volatile' --include="*.go" $PROJECT_ROOT

# 搜索 x86 专属头文件
grep -rn '#include.*<immintrin\|#include.*<emmintrin\|#include.*<xmmintrin\|#include.*<cpuid' \
  --include="*.go" $PROJECT_ROOT
```

---

### 5. 分析 Go 汇编文件（*.s）

**生成物分流**：先依据专用参考 §1 的来源规则区分手写汇编与 Native 编译/转换生成物；Sonic Loader JIT 与工具生成的静态 Native 均按 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §1 仅识别存在性与原 JIT/SL 模式，不进入下方手写 Plan9 的方案选择与纯 Go 回退流程。Go 文件内嵌 CGO 和手写 Plan9 的现有实现方式不变。

Go 汇编文件是平台特定的，需为 arm64 提供等价汇编或纯 Go 实现。先结合 Go 声明、`TEXT ... (SB)`、文件后缀和构建约束确认类型，不能仅凭 `.s` 判断；依赖模块和实际参与构建的 vendor 源码也须检查。

**阶段边界（仅评估）**：发现待迁移的 amd64 Go 手写 Plan9 汇编，尤其仅有 amd64 实现时，本阶段记录来源、现有实现与待确认项；汇编迁移技术参考由阶段 4「源码迁移扫描与适配」的 4.2.2 在选择方案或改写前读取，本阶段不加载。

- 按文件/函数记录已有 arm64 或纯 Go 回退、符号/签名、build 约束、ABI/原子/向量/syscall 风险及推荐方案依据，写入依赖分析报告。
- 缺少可用实现时，生成逐项待确认项（手写 arm64 / 纯 Go 替代 / 禁用该功能），注明纯 Go 替代或功能降级是否可行及影响，由阶段 3 统一确认；Go 汇编决策与 CGO SIMD 决策独立。
- 本阶段只评估与报告，**不改写汇编、不修改构建配置、不提前执行阶段 4**。

```bash
# 查找所有 Go 汇编文件
find $PROJECT_ROOT -name "*.s" | sort

# 检查汇编文件的 build tags（通常文件名含 _amd64 或文件头有 //go:build amd64）
find $PROJECT_ROOT -name "*_amd64.s" | sort

# 检查是否已有 arm64 版本
find $PROJECT_ROOT -name "*_arm64.s" | sort

# 检查汇编文件头部的 build 约束
for f in $(find $PROJECT_ROOT -name "*.s"); do
    echo "=== $f ==="
    head -5 "$f"
done
```

**Go 汇编文件分析规则**：

| 情况 | 结论 | 处理方式 |
|------|------|---------|
| 文件名含 `_amd64.s` 且无对应 `_arm64.s` | **需检查** | 先查纯 Go 回退；无可用实现再生成待确认项 |
| 文件名含 `_amd64.s` 且有对应 `_arm64.s` | **有候选实现，需核查** | 核对符号、签名、OS/架构约束和回退；运行兼容性由阶段 5 验证 |
| 文件名无架构后缀（如 `foo.s`） | **需检查** | 检查 build tags，可能需拆分为架构特定文件 |
| 汇编文件使用 x86 专属指令 | **需检查** | 先核对目标构建选用的 arm64/纯 Go 实现；无可用实现或需新方案决策时才生成待确认项 |

---

### 6. 分析 vendor 目录中的预编译二进制

```bash
# 查找 vendor 目录中的预编译二进制文件
find $PROJECT_ROOT/vendor -name "*.so" -o -name "*.a" -o -name "*.dylib" -o -name "*.dll" 2>/dev/null

# 检查每个二进制文件的架构
for f in $(find $PROJECT_ROOT/vendor -name "*.so" -o -name "*.a" 2>/dev/null); do
    echo "=== $f ==="
    file "$f"
done
```

**预编译二进制分析规则**：

| 架构 | 结论 | 处理方式 |
|------|------|---------|
| ELF 64-bit LSB shared object, ARM aarch64 | **兼容** | 无需处理 |
| ELF 64-bit LSB shared object, x86-64 | **不兼容** | 写入待确认项：替换为 arm64 版本 / 从源码编译 / 移除 |
| ELF 64-bit LSB archive, ARM aarch64 | **兼容** | 无需处理 |
| ELF 64-bit LSB archive, x86-64 | **不兼容** | 写入待确认项 |

---

### 7. 分析 build tags（平台约束）

```bash
# 搜索所有 build tags 约束
grep -rn '//go:build\|// +build' --include="*.go" $PROJECT_ROOT | grep -v vendor | head -50

# 专门搜索 amd64 约束
grep -rn '//go:build.*amd64\|// +build.*amd64' --include="*.go" $PROJECT_ROOT | grep -v vendor

# 专门搜索 arm64 约束
grep -rn '//go:build.*arm64\|// +build.*arm64' --include="*.go" $PROJECT_ROOT | grep -v vendor
```

**build tags 分析规则**：

| 情况 | 结论 | 处理方式 |
|------|------|---------|
| 有 `//go:build amd64` 文件但无对应 `//go:build arm64` | **需补全** | 记录阶段 4 待办：创建 arm64 版本或提供跨平台实现 |
| 有 `//go:build !amd64` | **兼容** | arm64 满足条件 |
| 同时有 amd64 和 arm64 版本 | **兼容** | 无需处理 |
| 无 build tags 的纯 Go 文件 | **兼容** | 跨平台 |

---

### 8. 分析平台特定代码

```bash
# 搜索 runtime.GOARCH 条件判断
grep -rn 'runtime\.GOARCH' --include="*.go" $PROJECT_ROOT | grep -v vendor

# 搜索 unsafe.Sizeof / unsafe.Pointer 相关（可能有指针大小假设）
grep -rn 'unsafe\.Sizeof\|unsafe\.Pointer\|unsafe\.Alignof' --include="*.go" $PROJECT_ROOT | grep -v vendor | head -20

# 搜索 syscall 直接调用（可能平台特定）
grep -rn 'syscall\.\|golang.org/x/sys' --include="*.go" $PROJECT_ROOT | grep -v vendor | head -20

# 搜索 reflect 操作（可能有内存布局假设）
grep -rn 'reflect\.' --include="*.go" $PROJECT_ROOT | grep -v vendor | head -20
```

---

### 9. 分析 Bazel/Blade 构建依赖（按需）

如果项目使用 Bazel 或 Blade 构建系统，还需分析构建文件中的依赖声明：

#### Bazel（rules_go）

```bash
# 搜索 go_repository（外部 Go 依赖）
grep -rn 'go_repository\|http_archive\|git_repository' $PROJECT_ROOT/WORKSPACE $PROJECT_ROOT/MODULE.bazel 2>/dev/null

# 搜索 BUILD 文件中的 go 依赖
find $PROJECT_ROOT -name "BUILD" -o -name "BUILD.bazel" | xargs grep -l 'go_library\|go_binary\|go_test' 2>/dev/null
```

#### Blade

```bash
# 搜索 BUILD 文件中的 go 依赖
find $PROJECT_ROOT -name "BUILD" | xargs grep 'go_library\|go_binary' 2>/dev/null
```

---

### 10. 生成报告（写入文件 + 输出到客户端）

> **输出方式**：报告以 Markdown 格式**写入** `$WORK_DIR/reports/dependency_analysis_<项目名>.md`，同时将完整内容**输出到客户端对话界面**。

#### 10.1 报告精简

独立 C/C++ 与 Native 生成物（JIT/SL）不适用下方“纯 Go 模块”省略规则。Sonic Native 仅保留是否存在、JIT/SL 模式、LLVM/Clang 准备情况及未解决项，并注明未做运行环境整体验证，不为填写报告扩展检查范围。

以下情况判定为「必定兼容」，从整个报告的所有章节中**完全省略**：

| 判定条件 | 说明 |
|----------|------|
| 开源纯 Go 模块（无 CGO、无汇编） | Go 源码天然跨平台，无需在本阶段编译验证 |
| 系统通用 C 库（zlib、openssl、curl、sqlite 等）通过 CGO 链接 | 主流 Linux ARM 发行版均有对应包 |
| 仓库内置二进制确认全部为**测试数据** | 不影响移植 |
| 通用跨平台工具脚本 | 脚本类工具无架构绑定 |

#### 10.2 报告末尾必须输出「待用户手动确认清单」

**只要存在任何待确认项，此章节不可省略**

> 建议按依赖深度标注优先级（P0 = 基础通信/IO 库，P1 = 核心基础设施客户端，P2 = 通用工具类库）

#### 10.3 报告模板

报告模板文件见 [report-template-example.md](assets/report-template-example.md)。

---

## 全局注意事项

- **子仓库优先适配策略**：存在私有模块依赖时，明确提示用户优先推动这些子仓库完成 ARM 适配
- **CGO 依赖是核心痛点**：Go 项目迁移难度与 CGO 使用量正相关，纯 Go 项目几乎零成本迁移
- **Go 汇编需 arm64 实现**：缺少 arm64 汇编实现是 Go 项目迁移的常见阻塞点
- **开源免查分支名**：`github.com`/`gitlab.com` 等公开平台的 Go 模块默认跳过分支名分析
- **输出方式**：报告以 Markdown 格式写入 `$WORK_DIR/reports/dependency_analysis_<项目名>.md`，同时输出到客户端对话界面

---

## 输出要求（硬性约束）

1. **必须**将依赖分析报告写入文件 `$WORK_DIR/reports/dependency_analysis_<项目名>.md`
2. **必须**将待确认项写入文件 `$WORK_DIR/reports/stage_2_pending_items.md`（格式见下方）
3. **必须**将待切换清单写入文件 `$WORK_DIR/reports/stage_2_switch_list.md`（格式见下方）
4. 即使无待确认项，也必须写入空清单并标注"无待确认项"
5. **严禁**向用户提问（你没有向用户提问的权限，需用户决策的项一律写入待确认项文件，由主编排在阶段 3 统一提问）
6. **严禁**修改项目源码或构建配置，以及执行上述「阶段 2 执行边界」禁止的任何临时构建、编译、生成或运行验证；报告中的兼容性结论注明静态证据，未验证项不得写成验证通过
7. 完成后，在你的最终回复中输出：
   - 依赖分析结论摘要
   - 识别到的 Go 模块依赖总数和分类
   - CGO 依赖数量及兼容性状态
   - Go 汇编文件数量及 arm64 缺失情况
   - vendor 预编译二进制检查结果
   - 待确认项数量
   - 待切换项数量（命中 kunpeng_confirmed.md 的依赖）
   - 未验证项及归属阶段；本阶段是否执行过构建/编译/生成/运行验证（正常应为“未执行”，越界时须如实披露）
   - 报告文件路径

## 待确认项格式

每条待确认项为一个 YAML 代码块：

```yaml
- id: dep_<依赖名>          # dep_ 前缀
  category: 依赖分析
  question: "<具体问题>"
  options:
    - id: <选项id>
      label: "<选项标签>"
  context: "<决策依据>"
  priority: P0/P1/P2/P3    # 依赖优先级
```

## 待切换清单格式

每条待切换项：

```
- dep_name: <依赖名>
  arm_branch: <ARM分支或commit>
  arm_url: <ARM版本URL（如有）>
  current_ref: <当前构建配置中的引用>
  switch_action: <具体切换操作描述>
  source: kunpeng_confirmed.md  # 来源
```
