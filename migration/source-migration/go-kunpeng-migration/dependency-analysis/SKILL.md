---
name: dependency-analysis
description: Go 鲲鹏迁移的静态依赖分析子 Skill。作为 go-kunpeng-migration 阶段 2 被调用，或用户需要静态评估 Go 项目依赖的鲲鹏（aarch64）兼容性以及查询 kunpeng_confirmed.md 免检清单时使用。依据已有源码、配置和元数据识别 go.mod、CGO、手写汇编、Native、vendor 二进制与 build tags 的适配线索和证据缺口。不执行环境搭建、源码改造、构建编译或运行验证。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

## Go 项目依赖静态分析功能描述

> **执行方式**：作为 go-kunpeng-migration 主 Skill 的阶段 2 子 Skill 调用，由主编排以子 agent 模式拉起执行（调起方式见主 SKILL 文末「调起约定与跨助手适配」）。当用户需要单独静态评估项目依赖的鲲鹏兼容性、查看预编译二进制架构、排查 CGO 依赖和手写汇编的适配线索、或查询 kunpeng_confirmed.md 免检清单时也可直接调用本子 Skill。
>
> **子 agent 边界**：子 agent **不向用户提问**，检测到的依赖冲突项按「子 agent 待确认项输出契约」写入 `$WORK_DIR/reports/stage_2_pending_items.md`；命中 `kunpeng_confirmed.md` 的依赖写入 `$WORK_DIR/reports/stage_2_switch_list.md` 待切换清单，由主编排在阶段 3 统一处理。

### 阶段 2 执行边界（强制，独立调用同样适用）

本阶段只做**静态分析、现有元数据查询和报告输出**。文中的“检查”仅指已有文件与元数据的静态核对；后续阶段建议只写入报告，不授权本阶段执行。此边界同样适用于本阶段读取的参考、脚本及委托任务。

- **允许**：读取已有源码、依赖声明、生成配置和阶段 1 报告；枚举文件；用 `file` 查询现有二进制类型；查询已安装工具的路径和版本（如 `clang --version`、`llvm-config --version`）。Go 版本/环境查询均须设置 `GOTOOLCHAIN=local`（如 `GOTOOLCHAIN=local go version`、`GOTOOLCHAIN=local go env GOMODCACHE`），失败就记录未知，不自动下载或切换工具链。Sonic Native 仍遵守下文的存在性/JIT/SL 识别边界。
- **禁止**：构建、编译、汇编、链接、代码生成、测试或运行探针，包括 `go build/test/run/install/generate`、`go tool compile/asm/link`、`go list -export`，向 Clang/GCC 输入源码进行预处理、语法检查或编译（含 `-E`、`-fsyntax-only`、`-S`、`-c`），以及执行 `configure`、CMake/Make/Ninja/Bazel/Blade 的配置、构建或测试流程。不得运行项目构建/生成脚本、构建 LLVM/`asm2arm_tool` 或调用 Native 生成流程，也不得下载/安装工具链或执行会修改依赖状态的 `go get`、`go mod tidy/download`。
- **无临时验证例外**：即使只编译一个函数、空程序、最小样例，使用 `go test -run '^$'`，输出到 `/tmp`、`$WORK_DIR`、源码副本或 `/dev/null`，或执行后删除产物，也属于越界。不得通过脚本、容器、远程执行、其他 Skill 或子 agent 间接完成这些操作；不得以“只是探测”“不改项目”“先验证一下”为理由放行。
- **证据不足就停止该项探测**：缺少依赖源码、版本来源或兼容性证据时，记录“未知/待验证”、已有证据、缺失条件和归属阶段；工具/输入准备留给阶段 4，编译与运行验证留给阶段 5，需用户决策的项交阶段 3。不得创建临时源码、模块或工程补证据。**存在待验证项不妨碍完成阶段 2；编译成功不是本阶段完成条件。**
- **写入与结束范围**：仅写本 Skill 规定的分析报告、待确认/待切换清单及首次免检清单模板；报告完成后返回主编排，不自行进入后续阶段。若已经误执行禁止操作，立即停止相关验证和排错，如实记录已执行命令、结果及产物位置并回报主编排，不继续修复或删除记录掩盖越界。

**结论口径**：只依据已有证据填写“静态未见架构障碍”“存在候选实现”“架构匹配/不匹配”“构建约束覆盖”或“未知/待验证”等结论，并注明文件、版本或历史记录来源。文件存在、版本符合、架构匹配均不等于编译或运行通过；不写“必定兼容”或未经验证的“可用”。后续建议标明阶段 3 决策、阶段 4 准备/适配或阶段 5 编译/运行验证，不为填满报告消除所有未知项。

**Sonic Native 识别即停止（优先于通用分析）**：只依据依赖声明、文件路径、已有生成配置和非生成的绑定声明，记录存在性及 `JIT / SL / 混合 / 未知`。确认存在后，转换/生成职责直接标记为“阶段 4：`asm2arm_tool`”，结束该 Native 项的实现分析；阶段 2 不阅读其 C/C++ 实现、生成的 Go 包装/机器码数组或汇编，不追踪 Loader 函数体、算法、ABI、栈元数据、转换可行性或 SVE 实现。模式证据不足就填“未知”并记录缺口，不通过研究实现补齐；同一项不重复识别。随后仅记录 LLVM/Clang 准备信息，继续分析其他普通依赖，不在本阶段运行工具。

### 输入参数

路径沿用[主 Skill 的工作目录约定](../SKILL.md#工作目录约定)。主编排传入只读原始路径 `SOURCE_ROOT`、工作目录 `WORK_DIR` 和供静态检查的副本路径 `PROJECT_ROOT="$WORK_DIR/source"`。`SKILL_DIR` 是本子 Skill 的上一级目录。

独立调用时可直接只读检查用户指定的 `SOURCE_ROOT`。此时本节只读命令中的 `PROJECT_ROOT` 指分析输入。报告和其他允许的写入放在与原始源码区分离的 `WORK_DIR`。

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

> **若环境检测报告不存在**（用户跳过阶段 1 直接执行阶段 2），仅根据已有文件识别构建系统；缺失信息记为未知，不补做环境搭建或验证：
> ```bash
> STAGE2_PRUNE=(); for d in .git .svn .hg .idea .vscode .vs .zcode .opencode .claude .cursor .codex .continue .codeium .tabnine .windsurf .trae .cline .copilot .roo .augment .agent .gemini .agents .aider node_modules .venv venv __pycache__ .cache .gradle .tox .pytest_cache .mypy_cache .devcontainer; do STAGE2_PRUNE+=(-name "$d" -o); done; unset 'STAGE2_PRUNE[-1]'
> find "$PROJECT_ROOT" \( "${STAGE2_PRUNE[@]}" \) -prune -o -maxdepth 3 -type f \
>   \( -name "go.mod" -o -name "WORKSPACE" -o -name "Makefile" \
>   -o -name "BLADE_ROOT" -o -name ".gitmodules" \) -print | sort
> ```

---

### 2. 读取免检清单（全局去重）

**在启动任何仓库分析之前**，先读取全局免检清单，复用已有适配记录，避免重复静态调查：

```bash
# 实例不存在时从 skill 模板复制（首次使用）；实例按 WORK_DIR 隔离，同一 IDE 工作区内
# 分析多个项目时随 WORK_DIR 复用积累；跨工作区不复用，需要迁移历史记录时手动合并文件
[ -f "$WORK_DIR/kunpeng_confirmed.md" ] || \
  cp "$SKILL_DIR/dependency-analysis/assets/kunpeng_confirmed_template.md" "$WORK_DIR/kunpeng_confirmed.md"
cat "$WORK_DIR/kunpeng_confirmed.md" 2>/dev/null
```

将免检清单的内容缓存在上下文中，供后续静态评估时比对；引用历史记录不代表本次已验证。

> **Native 免检边界**：应用下方免检规则前，仅依据当前项目及实际选用依赖（含 vendor、replace）的路径、生成配置和非生成声明识别独立 C/C++ 与 Sonic Native。按需读取 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §1；Sonic Native 一经识别就按上述停止规则移交阶段 4 的 `asm2arm_tool`，已记录项不再重复识别。不能因产物是 Go 字节数组而省略记录，也不能把生成的 `.s` 归入手写 Plan9。

> **在清单中命中的依赖，已知 ARM 适配方案**：在报告中**展示一条**并标注「已知 ARM 适配，待阶段 3 末尾切换」，把区块记录的 ARM 分支/commit/URL/备注记下供阶段 3 末尾切换，不再探测、不再询问用户。

**后续内容搜索范围**：先枚举文件路径，再以本节来源记录建立 Bash 文件数组 `STAGE2_GO_FILES`（普通 Go 源码）、`STAGE2_ASM_FILES`（手写汇编）、`STAGE2_BUILD_FILES`（普通构建声明）。每个元素必须是已确认非 Native 的具体文件绝对路径，不得填目录或通配符；Native 专用实现目录、生成物、疑似但来源未明的文件及 `.git` 元数据均不进入数组，不能在搜索后用 `grep -v` 才过滤。混合目录按文件排除，不排除整个依赖模块而漏掉普通 CGO/手写汇编。以下内容查询仅使用这些数组；未完成筛选或数组为空时跳过并记录缺口，不退回全目录搜索。目录枚举保留 `.gitmodules`，需要提交/来源证据时仅做定向只读 Git 查询。

数组构建骨架（先枚举后逐文件确认，禁止先全量搜索后 `grep -v` 反滤；非项目源码目录见排除约束，不进入数组）：

```bash
# 非项目源码目录一律 prune(清单见 references/migration-workspace.md,与脚本 EXCLUDED_DIRS 一致)
STAGE2_PRUNE=(); for d in .git .svn .hg .idea .vscode .vs .zcode .opencode .claude .cursor .codex .continue .codeium .tabnine .windsurf .trae .cline .copilot .roo .augment .agent .gemini .agents .aider node_modules .venv venv __pycache__ .cache .gradle .tox .pytest_cache .mypy_cache .devcontainer; do STAGE2_PRUNE+=(-name "$d" -o); done; unset 'STAGE2_PRUNE[-1]'
STAGE2_GO_FILES=(); STAGE2_ASM_FILES=(); STAGE2_BUILD_FILES=()
while IFS= read -r f; do
    case "$f" in
        *.s)  STAGE2_ASM_FILES+=("$f") ;;   # 仅小写 .s（Plan 9）；.S 大写按 C 侧登记，不入此数组
        *.go) STAGE2_GO_FILES+=("$f") ;;
        *)    STAGE2_BUILD_FILES+=("$f") ;;
    esac
done < <(find "$PROJECT_ROOT" \( "${STAGE2_PRUNE[@]}" \) -prune -o -type f \
    \( -name "*.go" -o -name "*.s" -o -name "*.S" -o -name "go.mod" \
       -o -name "WORKSPACE" -o -name "MODULE.bazel" -o -name "BUILD" \
       -o -name "BUILD.bazel" -o -name "Makefile" -o -name "*.mk" \
       -o -name "BLADE_ROOT" \) -print | sort)
```

枚举后逐文件按依赖声明、生成配置和路径证据确认非 Native；确认 Native 的文件移出数组并登记归属，`.S`（大写）文件按 CGO/C 侧登记（见 §5 后缀分流规则）。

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

#### 3.2 Go 模块依赖静态兼容性评估

**复用来源分类**：独立 C/C++ 标记为阶段 4 委托 `cpp-kunpeng-migration`；Sonic Native 直接复用已记录的存在性、模式和 `asm2arm_tool` 归属，不为进一步分类打开其实现。以下常规纯 Go 判定和 CGO/汇编检查只处理上述非 Native 文件数组。

**Sonic Native 环境检查边界（强制）**：存在 Sonic Native 时，不对其运行环境进行整体验证；仅依据已有环境报告、安装信息及版本命令，判断 LLVM 是否需要下载、LLVM/Clang 版本及定制工具链来源等准备条件，不运行 Native/Loader 测试，不检查 Go runtime/ABI 兼容性或 SVE 实现。将识别结果和准备情况写入现有依赖分析报告，需用户决策的项写入 `stage_2_pending_items.md`，由主编排在阶段 3 告知用户“尚未进行 Native 运行环境整体验证”。SVE 的 CPU 支持判断及生成参数选择留到阶段 4。

Go 模块依赖的 ARM 静态评估规则：

| 判定条件 | 结论 | 说明 |
|----------|------|------|
| 已有源码表明为纯 Go，且未发现架构限定 | **静态未见架构障碍** | 记录静态依据；模块名或开源来源本身不能证明兼容 |
| Go 模块包含 CGO 或汇编 | **需静态核对** | 记录相关依赖、文件及候选实现；不试编译 |
| 私有 Go 模块（公司内部仓库） | **需静态核对** | 仅查看已有源码和适配记录；证据不足记为未知 |
| replace 指向本地路径 | **需静态核对** | 以实际替换路径的已有文件为依据；路径缺失记为未知 |

> 纯 Go 也可能包含平台特定文件或约束；本阶段仅记录静态线索，编译与运行结果留到阶段 5。Sonic Native 按上述专用边界识别，不因机器码位于 `.go` 文件就归为纯 Go。

#### 3.3 静态核对含 CGO/汇编的依赖

对于含 CGO 或汇编的 Go 模块依赖，仅检查已有的 GOPATH/GOMODCACHE 源码，优先复用阶段 1 报告中的缓存路径。源码未缓存或路径查询失败时记录待验证，不下载依赖或试编译；不得使用空路径继续扫描。

```bash
# 查询本地缓存路径，不自动下载/切换 Go 工具链
if STAGE2_GOMODCACHE=$(GOTOOLCHAIN=local go env GOMODCACHE) && [ -d "$STAGE2_GOMODCACHE" ]; then
    printf '%s\n' "$STAGE2_GOMODCACHE"
    # 按实际模块版本定位已有目录；只枚举路径，再把确认非 Native 的文件加入上述数组
    # 不对整个模块缓存递归搜索内容，也不重新分析已识别的 Native
else
    echo "本地模块缓存不可用：记录待验证，不下载或试编译"
fi
```

```bash
# 顺带静态读取已缓存依赖自身 go.mod 的版本要求，与项目生效工具链（阶段 1 报告）比对
# 依赖要求版本 > 项目生效版本 → 写待确认项（选项：升级工具链 / 降级依赖 / 忽略）
rg -n "^go |^toolchain " --glob go.mod <已缓存依赖目录们>
```

---

### 4. 分析 CGO 依赖（C/C++ 库）

依据已有声明识别 CGO 引用的 C 库，记录库文件架构、已知适配信息和证据缺口，不验证链接或运行能力。

#### 4.1 识别 CGO 依赖

```bash
# 仅搜索已确认非 Native 的 Go 文件，不递归扫描目录
if ((${#STAGE2_GO_FILES[@]})); then
    rg -n 'import "C"|#cgo' -- "${STAGE2_GO_FILES[@]}"
    rg -n '#cgo.*LDFLAGS' -- "${STAGE2_GO_FILES[@]}" | grep -oE -- '-l[^[:space:]]+'
fi
```

#### 4.2 CGO 依赖 ARM 静态评估

对每个 CGO 依赖的 C 库，按以下规则判定：

| C 库类型 | 静态结论 | 本阶段依据/后续建议 |
|----------|-----------|---------|
| 系统通用库（zlib、openssl、curl、sqlite 等） | **已有适配线索，当前环境未验证** | 引用已有报告或包信息；不以通用库名称推断当前安装/链接可用 |
| 开源 C 库（有源码） | **有源码，待验证** | 阶段 3 决策，阶段 4 准备/适配，阶段 5 编译验证；本阶段仅记录 |
| 私有 C 库（预编译 .so/.a） | **架构匹配/不匹配或未知** | 依据现有文件元数据；仅识别为 archive 时不能推断成员架构 |
| 私有 C 库（仅有 x86 版本） | **架构不匹配，待决策** | 阶段 3 选项：从源码编译 / 提供已有包路径 / 禁用；本阶段不执行 |

仅在阶段 1 报告或 `#cgo -L` 声明给出的库目录中定位文件，并用 `file` 查询已定位库的元数据。路径缺失就记录未知，不扫描全盘或 `.git`，不打开 Native 生成物。

#### 4.3 CGO 代码中的 x86 专属代码检查

检查 CGO 代码（Go 文件中 C 部分或引用的 C 头文件）是否包含 x86 专属代码：

```bash
if ((${#STAGE2_GO_FILES[@]})); then
    rg -n '_mm|_mm256|_mm512|__m128|__m256|__m512|immintrin|emmintrin|xmmintrin' -- "${STAGE2_GO_FILES[@]}"
    rg -n '__asm__|asm volatile' -- "${STAGE2_GO_FILES[@]}"
    rg -n '#include.*<(immintrin|emmintrin|xmmintrin|cpuid)' -- "${STAGE2_GO_FILES[@]}"
fi
```

---

### 5. 分析 Go 汇编文件（*.s）

**后缀分流**：`.s`（小写）为 Plan 9 汇编，进 `STAGE2_ASM_FILES` 走本节流程；`.S`（大写）为 GNU as 汇编，按 CGO/C 侧登记（阶段 4 委托 `cpp-kunpeng-migration`），不入 Plan 9 数组。

**生成物分流**：复用已有来源记录；Sonic Native 已移交 `asm2arm_tool`，不再读取其文件来重复判断归属。来源未知的疑似生成物记录待确认，不以读取机器码或指令来分类。本节仅处理 `STAGE2_ASM_FILES` 中已确认的手写汇编。

本阶段只记录手写汇编的来源、arm64/纯 Go 候选实现及缺口，适配留到阶段 4。结合 Go 声明、`TEXT ... (SB)`、文件后缀和构建约束静态确认类型，不能仅凭 `.s` 判断；同样覆盖实际采用的依赖模块和 vendor 源码。

对普通 Plan 9 按生效的构建约束登记模块、包、源文件、Go 声明及实际业务入口。按入口逐个登记源 `TEXT`、直接调用或函数值分派的位置、CPU 条件、长度或容量守卫及回退。构建约束（如 `GOAMD64` 与构建标签）和项目运行时能力分档（如 `ArchLevel`）分别记录。

静态发现 AVX、AVX2、AVX-512 等向量版本时，记录实际向量工作所在的源函数和指令范围。区分已找到调用、在已检查的分派中未发现引用、间接分派待核实。相同入口下可能等价的变体可合并登记，保留各源符号，交阶段 4 核对契约和选择 SVE 候选的参考版本。按入口记录可复用的测试、benchmark 和 testdata 的源码位置。查表编码入口一并登记表项和输入字段的位布局、输出容量、残留位状态及续跑调用点的源码位置。

按入口顺带登记以下四项（写入报告第三章入口登记表）：

- **汇编规模**：`TEXT` 块源码行数与指令数，汇总为各内核占 amd64 全量汇编的占比——供阶段 3 主攻瓶颈一次性确认与阶段 4 算子流程内核分派矩阵"占比静态预估"直接消费
- **测试覆盖**：有 benchmark / 仅功能测试 / 无——覆盖缺口交阶段 4 补测（plan9_tests 生成），阶段 3 决策迁移范围时可见成本
- **现有性能基线**：项目已有 benchstat 结果或 CI 性能数据时登记数值与采集环境（作为阶段 5 择优的对照锚点）；无则记"无现成基线"
- **汇编构建参数**：`//go:asmflags` 指令与构建脚本中的 `-asmflags`——阶段 4 生成候选时须逐项传 `--asmflag`，阶段 2 先登记位置与取值

**阶段边界（仅评估）**：发现待迁移的 amd64 Go 手写 Plan9 汇编，尤其仅有 amd64 实现时，本阶段记录来源、现有实现与待确认项；汇编迁移技术参考由阶段 4「源码迁移扫描与适配」的 4.2.2 在选择方案或改写前读取，本阶段不加载。本节登记为**静态粗筛**，用于圈定迁移范围与阶段 3.4 交接；阶段 4 以 CPG 重新精确登记入口、变体与指令范围，以阶段 4 结果为准，不要求本节与 CPG 逐条对齐。

- 按文件/函数记录已有 arm64 或纯 Go 回退、符号/签名、build 约束、ABI/原子/向量/syscall 风险及推荐方案依据，写入依赖分析报告。
- 缺少候选实现时，按入口记录静态向量化线索、性能基线及证据缺口，交阶段 3 确认迁移范围。已有 arm64 或纯 Go 实现可用作基线或回退，仍将已纳入范围的入口交给阶段 4 做性能优化评估。阶段 3 按业务入口确认范围、部署能力和回退要求，阶段 4 在该范围内选择具体源变体。Go 汇编决策与 CGO SIMD 决策独立。
- **汇编含 SIMD 指令（SSE2 及以上）时，SVE 性能路线自动启用**（性能优先全局约束，不经用户确认、不生成待确认项；阶段 4 由算子路线统一处理——P0 门禁前置 + 候选生成约束，见 plan9-operator-workflow.md）。本阶段在报告登记"SVE 路线已自动启用"及**产物形态预判**（依据阶段 1 环境报告的项目 Go 版本：go1.16~1.26 实测均无 SVE 助记符 → WORD 编码路线为常态；1.27+ 需确认 GOEXPERIMENT=simd 是否开启），供阶段 4 直接消费。依据已有静态证据记录候选方案及潜在影响，证据不足保留"待验证"。Go 汇编决策与 CGO SIMD 决策独立——CGO 的 SIMD 替代方案仍由用户在阶段 3 确认。
- 本阶段只评估与报告，**不改写汇编、不修改构建配置、不提前执行阶段 4**。

```bash
# 汇编 SIMD 指令检测（启发式初筛；命中后人工复核，登记自动启用的 SVE 路线——性能优先全局约束，不生成待确认项）
# 注意：不含 MOVQ——它是 Plan9 amd64 的通用 64 位搬移，非 SIMD；族名与映射语料（SSE/AVX 规则）对齐
rg -n -i '\b(MOVOU?|MOVDQA?|MOVDQU|MOVUPS|MOVAPS|MOVHPS|PADD\w*|PSUB\w*|PMUL\w*|PMADDWD|PANDN?|POR|PXOR|PCMPEQ\w*|PCMPGT\w*|PSHUF\w*|PUNPCK\w*|PBLEND\w*|PSLL\w*|PSRL\w*|PSRA\w*|CRC32L|CRC32Q|VPADD\w*|VPCMPEQ\w*|VPMUL\w*|VPSHUF\w*|VMOVDQ\w*)' -- "${STAGE2_ASM_FILES[@]}"
```

**目标 ISA 对应物静态预警（强制登记，写入报告 3.2 入口登记表）**：对每个命中的 SIMD 内核，登记 arm64 侧对应物有无——NEON **无 gather/scatter**（`VGATHERDD`/`VPSCATTERQQ` 类）与**逐 lane 变长移位**（`VPSLLVQ` 类），命中即标注"NEON 侧必标量化/标量重写"；串行位流等**状态机内核**（工作流回炉判据桶 4）按配方有无预判工作量——本阶段即可用 `plan9_recipe_gen.py list --family <形状族>` 机械预查（kernel_shape 词表见桶 4a）：有配方（4a）标注"配方组合生成 + 差分"；无配方（4b）标注"跳过保回退、登记配方 backlog（两现原则）"。该预警供阶段 3 向用户明示工作量、阶段 4 直接消费——避免进入阶段 4 后才发现只能手写。

```bash
# 仅查看已确认的手写汇编文件头；Native 文件不进入此数组
for f in "${STAGE2_ASM_FILES[@]}"; do
    printf '%s\n' "$f"
    head -5 "$f"
done
```

**Go 汇编文件分析规则**：

| 情况 | 静态结论 | 本阶段记录与后续建议 |
|------|------|---------|
| 文件名含 `_amd64.s`，未发现同名 `_arm64.s` | **同名文件缺失** | 沿业务入口静态查找其他 arm64 实现、共享内核和纯 Go 回退 |
| 文件名含 `_amd64.s` 且有对应 `_arm64.s` | **存在候选实现** | 静态核对声明与构建约束；编译和运行留到阶段 5 |
| 文件名无架构后缀（如 `foo.s`） | **架构约束待静态核对** | 读取 build tags；需拆分时仅记为阶段 4 建议 |
| 汇编文件使用 x86 专属指令 | **存在架构限定** | 静态记录 arm64/纯 Go 候选；缺候选时自动纳入阶段 4 性能迁移范围（性能优先全局约束，不生成待确认项）；含 SIMD 指令时按上文规则自动启用 SVE 性能路线 |

---

### 6. 分析 vendor 目录中的预编译二进制

```bash
# 查找 vendor 目录中的预编译二进制文件(非项目源码目录 prune,清单同 §2 的 STAGE2_PRUNE)
STAGE2_PRUNE=(); for d in .git .svn .hg .idea .vscode .vs .zcode .opencode .claude .cursor .codex .continue .codeium .tabnine .windsurf .trae .cline .copilot .roo .augment .agent .gemini .agents .aider node_modules .venv venv __pycache__ .cache .gradle .tox .pytest_cache .mypy_cache .devcontainer; do STAGE2_PRUNE+=(-name "$d" -o); done; unset 'STAGE2_PRUNE[-1]'
find "$PROJECT_ROOT/vendor" \( "${STAGE2_PRUNE[@]}" \) -prune -o -type f \
    \( -name "*.so" -o -name "*.a" -o -name "*.dylib" -o -name "*.dll" \) -print 2>/dev/null

# 检查每个二进制文件的架构
while IFS= read -r -d '' f; do
    printf '%s\n' "$f"
    file "$f"
done < <(find "$PROJECT_ROOT/vendor" \( "${STAGE2_PRUNE[@]}" \) -prune -o -type f \( -name "*.so" -o -name "*.a" \) -print0 2>/dev/null)
```

**预编译二进制分析规则**：

| 已有架构证据 | 静态结论 | 后续阶段建议 |
|------|------|---------|
| 共享库元数据表明 ARM aarch64 | **架构匹配，未验证** | 阶段 5 编译/运行验证 |
| 共享库元数据表明 x86-64 | **架构不匹配** | 阶段 3 决策：替换 / 源码编译 / 移除 |
| 已有静态库成员架构信息表明 ARM aarch64 | **架构匹配，未验证** | 阶段 5 链接/运行验证 |
| 已有静态库成员架构信息表明 x86-64 | **架构不匹配** | 阶段 3 决策适配方案 |
| 仅识别为 archive 或架构信息缺失 | **架构未知/待验证** | 记录证据缺口，阶段 4 准备，阶段 5 验证；不试编译 |

---

### 7. 分析 build tags（平台约束）

```bash
if ((${#STAGE2_GO_FILES[@]})); then
    rg -n '//go:build|// \+build' -- "${STAGE2_GO_FILES[@]}"
fi
```

**build tags 分析规则**：

| 情况 | 静态结论 | 本阶段记录与后续建议 |
|------|------|---------|
| 有 `//go:build amd64` 文件但无对应 `//go:build arm64` | **缺少 arm64 候选** | 阶段 3 决策后，阶段 4 创建 arm64 版本或提供跨平台实现 |
| 有 `//go:build !amd64` | **该条件不排除 arm64** | 同时记录文件名及其他约束；不等于编译通过 |
| 同时有 amd64 和 arm64 版本 | **存在双架构候选** | 静态记录构建约束覆盖情况，阶段 5 验证 |
| 无 build tags 的纯 Go 文件 | **未声明显式 build tags** | 同时核对文件名及平台相关引用；未发现障碍时记为静态结论 |

同时登记项目已有的**负向语义标签**（如 `noasmtest` 强制纯 Go 回退的验证开关）与纯 Go 回退验证机制——阶段 5 用它验证回退路径；项目不存在该机制时记为阶段 4 建议新建。登记内容须包含**持有该标签分支的兜底文件清单**（文件名 + tag 原文），此清单是阶段 4 §4.2.5 新增 arm64 文件时负向标签互斥检查的强制输入（缺失会导致挂标签构建时实现与兜底同时入选、同名符号重声明）。

---

### 8. 分析平台特定代码

```bash
if ((${#STAGE2_GO_FILES[@]})); then
    rg -n 'runtime\.GOARCH|unsafe\.(Sizeof|Pointer|Alignof)|syscall\.|golang.org/x/sys|reflect\.' -- "${STAGE2_GO_FILES[@]}"
fi
```

---

### 9. 分析 Bazel/Blade 构建依赖（按需）

如果项目使用 Bazel 或 Blade 构建系统，还需分析构建文件中的依赖声明：

#### Bazel（rules_go）

```bash
if ((${#STAGE2_BUILD_FILES[@]})); then
    rg -n 'go_repository|http_archive|git_repository|go_library|go_binary|go_test' -- "${STAGE2_BUILD_FILES[@]}"
fi
```

#### Blade

```bash
if ((${#STAGE2_BUILD_FILES[@]})); then
    rg -n 'go_library|go_binary' -- "${STAGE2_BUILD_FILES[@]}"
fi
```

---

### 10. 生成报告（写入文件 + 输出到客户端）

> **输出方式**：报告以 Markdown 格式**写入** `$WORK_DIR/reports/dependency_analysis_<项目名>.md`；子 agent 最终回复仅返回「输出要求」第 7 条的摘要，**不全文回传报告**——完整报告由主编排与阶段 3～6 按文件路径消费。

#### 10.1 报告精简

独立 C/C++ 与 Native 生成物（JIT/SL）不适用下方“纯 Go 模块”省略规则。Sonic Native 仅保留是否存在、JIT/SL 模式、LLVM/Clang 准备情况及未解决项，并注明未做运行环境整体验证，不为填写报告扩展检查范围。

以下项目在已有静态证据未发现架构障碍或额外准备需求时，从报告明细中省略，仍计入总数；省略不表示本次已编译/运行验证。发现问题或证据不足的项必须保留，不能为满足省略条件追加实验：

| 判定条件 | 说明 |
|----------|------|
| 纯 Go 模块（无 CGO、无汇编、无 Native） | 已有源码未见架构限定，仅作静态结论 |
| 系统通用 C 库（zlib、openssl、curl、sqlite 等）通过 CGO 链接 | 已有报告/包信息支持适配线索，不验证当前链接或运行能力 |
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
- **Go 汇编候选缺口**：缺少 arm64/纯 Go 候选时记录阶段 3 待决策项，阶段 2 不实现或验证
- **开源免查分支名**：`github.com`/`gitlab.com` 等公开平台的 Go 模块默认跳过分支名分析
- **搜索工具可移植性**：`rg` 不可用时以 `grep -rnE` 等价回退；`grep -oP`（PCRE）不可用时用 `grep -oE` + 字符类改写（如 `[-]l[^[:space:]]+`），不因工具缺失中断分析
- **输出方式**：报告以 Markdown 格式写入 `$WORK_DIR/reports/dependency_analysis_<项目名>.md`；子 agent 最终回复仅返回「输出要求」第 7 条的摘要，不全文回传报告——完整报告由主编排与阶段 3～6 按文件路径消费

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
   - CGO 依赖数量、静态结论及证据来源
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
