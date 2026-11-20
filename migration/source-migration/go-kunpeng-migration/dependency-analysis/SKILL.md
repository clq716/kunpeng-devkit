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
> **子 agent 边界**：子 agent **不向用户提问**，需要用户提供资源或决定依赖变更的事项按「子 agent 待确认项输出契约」写入 `$WORK_DIR/reports/stage_2_pending_items.md`；命中 `kunpeng_confirmed.md` 的依赖写入 `$WORK_DIR/reports/stage_2_switch_list.md` 待切换清单，由主编排在阶段 3 统一处理。

### 阶段 2 执行边界（强制，独立调用同样适用）

本阶段只做**静态分析、现有元数据查询和报告输出**。文中的“检查”仅指已有文件与元数据的静态核对；后续阶段建议只写入报告，不授权本阶段执行。此边界同样适用于本阶段读取的参考、脚本及委托任务。

- **允许**：读取已有源码、依赖声明、生成配置和阶段 1 报告；枚举文件；用 `file` 查询现有二进制类型；查询已安装工具的路径和版本（如 `clang --version`、`llvm-config --version`）；用预先准备的只读提取器生成普通 Plan 9 CFG 报告。Go 版本/环境查询均须设置 `GOTOOLCHAIN=local`（如 `GOTOOLCHAIN=local go version`、`GOTOOLCHAIN=local go env GOMODCACHE`），失败就记录未知，不自动下载或切换工具链。Sonic Native 仍遵守下文的存在性/JIT/SL 识别边界。
- **禁止**：构建、编译、汇编、链接、代码生成、测试或运行探针，包括 `go build/test/run/install/generate`、`go tool compile/asm/link`、`go list -export`，向 Clang/GCC 输入源码进行预处理、语法检查或编译（含 `-E`、`-fsyntax-only`、`-S`、`-c`），以及执行 `configure`、CMake/Make/Ninja/Bazel/Blade 的配置、构建或测试流程。不得运行项目构建/生成脚本、构建 LLVM/`asm2arm_tool` 或调用 Native 生成流程，也不得下载/安装工具链或执行会修改依赖状态的 `go get`、`go mod tidy/download`。
- **无临时验证例外**：即使只编译一个函数、空程序、最小样例，使用 `go test -run '^$'`，输出到 `/tmp`、`$WORK_DIR`、源码副本或 `/dev/null`，或执行后删除产物，也属于越界。不得通过脚本、容器、远程执行、其他 Skill 或子 agent 间接完成这些操作；不得以“只是探测”“不改项目”“先验证一下”为理由放行。
- **证据不足就停止该项探测**：缺少依赖源码、版本来源或兼容性证据时，记录“未知/待验证”、已有证据、缺失条件和归属阶段；工具/输入准备留给阶段 4，编译与运行验证留给阶段 5，需用户决策的项交阶段 3。不得创建临时源码、模块或工程补证据。**存在待验证项不妨碍完成阶段 2；编译成功不是本阶段完成条件。**
- **写入与结束范围**：仅写本 Skill 规定的分析报告、待确认/待切换清单、首次免检清单模板及 `$WORK_DIR/asm_graph/` 下本轮的 CFG 报告和任务交接；报告完成后返回主编排，不自行进入后续阶段。若已经误执行禁止操作，立即停止相关验证和排错，如实记录已执行命令、结果及产物位置并回报主编排，不继续修复或删除记录掩盖越界。

**结论口径**：只依据已有证据填写“静态未见架构障碍”“存在候选实现”“架构匹配/不匹配”“构建约束覆盖”或“未知/待验证”等结论，并注明文件、版本或历史记录来源。文件存在、版本符合、架构匹配均不等于编译或运行通过；不写“必定兼容”或未经验证的“可用”。后续建议标明阶段 3 决策、阶段 4 准备/适配或阶段 5 编译/运行验证，不为填满报告消除所有未知项。

**Sonic Native 识别即停止（优先于通用分析）**：只依据依赖声明、文件路径、已有生成配置和非生成的绑定声明，记录存在性及 `JIT / SL / 混合 / 未知`。确认存在后，转换/生成职责直接标记为“阶段 4：`asm2arm_tool`”，结束该 Native 项的实现分析；阶段 2 不阅读其 C/C++ 实现、生成的 Go 包装/机器码数组或汇编，不追踪 Loader 函数体、算法、ABI、栈元数据、转换可行性或 SVE 实现。模式由当前构建的生成配置或非生成绑定声明确定，路径仅作发现线索；证据不足或冲突就填“未知”并记录缺口，不通过研究实现补齐；同一项不重复识别。随后仅记录 LLVM/Clang 准备信息，继续分析其他普通依赖，不在本阶段运行工具。

**项目版本约束**：复用阶段 1 的 `PROJECT_GO`、完整版本/发行方及原始 `go`/`toolchain` 声明。按需读取 [版本能力参考](../references/go-version-capabilities.md)，仅静态核对候选依赖的最低 Go 要求；包含 Go 1.16 等旧项目，不能为 SVE、CPU 检测包、模板或 Loader 升级/降级 Go。免检记录若要求更高 Go，也仅作为不匹配候选，不能自动切换。

**确认与后续自动选择**：本阶段保持静态边界，已知切换和需要用户决定的项交阶段 3 集中处理。所有用户确认仅在阶段 3；后续依赖兼容调整按[无人值守规则](../SKILL.md#35-无人值守执行)自行选择，并遵循[记录、切换与校验流程](references/kunpeng-confirmed-write.md)。阶段 3 明确包含后续自动选择的统一迁移确认，或本会话已有的同等明确委托，可以覆盖范围内新增的分支 / commit / URL 调整；缺少单项记录不等于缺少授权。主编排须先将问题、选项、选择、理由及证据、`source=agent_auto`、委托依据写入 `user_decisions.txt`，再操作工作目录中的新版副本，校验并按需回滚，关联 `source_changes.txt` / `fix_history.txt` 的 `decision_id`。阶段 4 新切换仍须先扫描再修改；显式拒绝、实际权限、原 Go 版本、amd64 兼容和功能契约约束不变。

### 性能基线静态登记

本次包含普通 Plan9 迁移，或有其他性能验证目标时，从迁移前源码、构建约束和已有运行记录中登记原版 arm64 入口、分派、可用 benchmark 和可运行性证据。已知无 arm64 支持时标记项目级仅测迁移后绝对性能，可运行性缺少证据时标为待实测。将结果写入依赖分析报告供主编排阶段 3 告知。

### 输入参数

本子 Skill 接收以下三个路径变量作为输入：

- `<项目绝对路径>` -> `PROJECT_ROOT`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（go-kunpeng-migration skill 目录）

- `SKILL_DIR`：本 skill 自知（go-kunpeng-migration 目录 = 本子 skill 目录的上一层）。
- `PROJECT_ROOT`、`WORK_DIR`：主编排调用时由主编排传入；独立调用时优先从用户提示词取；关键参数缺失时记录待确认项，交主编排阶段 3 统一处理，不自行猜测路径。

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
> find "$PROJECT_ROOT" -maxdepth 3 -name .git -prune -o -type f \
>   \( -name "go.mod" -o -name "WORKSPACE" -o -name "Makefile" \
>   -o -name "BLADE_ROOT" -o -name ".gitmodules" \) -print | sort
> ```

---

### 2. 读取免检清单（全局去重）

**在启动任何仓库分析之前**，先读取全局免检清单，复用已有适配记录，避免重复静态调查：

```bash
# 实例不存在时从 skill 模板复制（首次使用）；实例随 $WORK_DIR 在同一 workspace 内跨项目积累
[ -f "$WORK_DIR/kunpeng_confirmed.md" ] || \
  cp "$SKILL_DIR/dependency-analysis/assets/kunpeng_confirmed_template.md" "$WORK_DIR/kunpeng_confirmed.md"
cat "$WORK_DIR/kunpeng_confirmed.md" 2>/dev/null
```

将免检清单的内容缓存在上下文中，供后续静态评估时比对；引用历史记录不代表本次已验证。

> **Native 免检边界**：应用下方免检规则前，仅依据当前项目及实际选用依赖（含 vendor、replace）的路径、生成配置和非生成声明识别独立 C/C++ 与 Sonic Native。按需读取 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §1；Sonic Native 一经识别就按上述停止规则移交阶段 4 的 `asm2arm_tool`，已记录项不再重复识别。不能因产物是 Go 字节数组而省略记录，也不能把生成的 Sonic Native `.s` 归入普通 Plan 9。

> **在清单中命中的依赖，复用 ARM 适配线索**：在报告中**展示一条**并标注「已有 ARM 记录，待核对当前项目适用条件」，记下 ARM 分支/commit/URL/备注及静态版本冲突，供阶段 3 汇总选择并在末尾切换。本阶段不重复调查历史实现、不询问用户、不自动切换；历史记录不能替代本次授权或验证。

**后续内容搜索范围**：先枚举文件路径，再按[来源清单](../references/migration-workspace.md#按来源准备-devkit-扫描)保存 `asm_graph/source-routes.json`。由同一分类建立 Bash 文件数组 `STAGE2_GO_FILES`（普通 Go 源码）、`STAGE2_ASM_FILES`（普通 Go Plan 9 汇编，含已确认由 Avo 等生成、直接交 Go 汇编器构建的普通源码）、`STAGE2_BUILD_FILES`（普通构建声明）。每个元素填写具体文件绝对路径。选择时排除 Native 专用实现及生成物、来源未知的疑似文件和 `.git` 元数据。混合目录逐文件处理，保留普通 CGO 和手写汇编。以下内容查询仅使用这些数组；未完成筛选或数组为空时跳过并记录缺口。目录枚举保留 `.gitmodules`，需要提交或来源证据时仅做定向只读 Git 查询。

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
# 查询已锁定项目工具链的本地缓存；PROJECT_GO 缺失时先记录未知
if [ -n "${PROJECT_GO:-}" ] && STAGE2_GOMODCACHE=$(GOTOOLCHAIN=local "$PROJECT_GO" env GOMODCACHE) && [ -d "$STAGE2_GOMODCACHE" ]; then
    printf '%s\n' "$STAGE2_GOMODCACHE"
    # 按实际模块版本定位已有目录；只枚举路径，再把确认非 Native 的文件加入上述数组
    # 不对整个模块缓存递归搜索内容，也不重新分析已识别的 Native
else
    echo "本地模块缓存不可用：记录待验证，不下载或试编译"
fi
```

---

### 4. 分析 CGO 依赖（C/C++ 库）

依据已有声明识别 CGO 引用的 C 库，记录库文件架构、已知适配信息和证据缺口，不验证链接或运行能力。

#### 4.1 识别 CGO 依赖

```bash
# 仅搜索已确认非 Native 的 Go 文件，不递归扫描目录
if ((${#STAGE2_GO_FILES[@]})); then
    rg -n 'import "C"|#cgo' -- "${STAGE2_GO_FILES[@]}"
    rg -n '#cgo.*LDFLAGS' -- "${STAGE2_GO_FILES[@]}" | grep -oP '\-l\S+'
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

**生成物分流**：复用已有来源记录；Sonic Native 已移交 `asm2arm_tool`，不再读取其文件来重复判断归属。来源未知的疑似生成物记录待确认，不以读取机器码或指令来分类。本节仅处理 `STAGE2_ASM_FILES` 中已确认的普通 Plan 9 汇编。

本阶段记录普通 Plan 9 的来源、静态控制流、arm64/纯 Go 候选实现及缺口，适配留到阶段 4。结合 Go 声明、`TEXT ... (SB)`、文件后缀和构建约束静态确认类型，不能仅凭 `.s` 判断；同样覆盖实际采用的依赖模块和 vendor 源码。

**阶段边界（仅评估）**：发现待迁移的 amd64 普通 Go Plan 9 汇编，尤其仅有 amd64 实现时，本阶段将来源、可达性依据、现有实现和候选写入依赖报告及任务交接；汇编迁移技术参考由阶段 4「源码迁移扫描与适配」的 4.2.2 在选择方案或改写前读取，本阶段不加载。

- 按文件/函数记录已有 arm64 或纯 Go 回退、符号/签名、build 约束、ABI/原子/向量/syscall 风险及推荐方案依据。结合已有基准/profile 和源码记录性能热点候选；没有性能证据标“待测”，不在本阶段采样。已能在 arm64 运行的普通 Plan9 仍可登记优化候选，不因复杂度、函数长度、调用或栈帧排除。
- 静态关联本次函数及相关辅助调用链的现有功能用例、断言/正确性参考、各 ISA 分派路径与 benchmark，记录缺失用例和未知调用。按[覆盖规则](../references/plan9-coverage.md)交阶段 4/5 补齐；测试存在不等于已覆盖，本阶段不运行跟踪或用例。
- 按需读取 [Plan9 模板库说明](../references/plan9-template-library.md) 的索引/元数据，按源文件/函数登记可复用算法或 ABI 模板的 ID、适用条件和待核对状态；此阶段不展开生成、试编译或套用模板。复杂函数可拆分语义单元、组合模板或提出新实现，复杂度决定验证要求，不是准入限制。
- 分别登记源码中可静态识别的既有 `WORD`（文件、函数、位置和已知用途），以及本次候选可能需要的 SVE 等可选指令、目标 ISA 和当前 Go 助记符支持线索。既有 WORD 作为源码事实单列。本次是否新增 WORD 无法静态确定时标“阶段 4 待核实”。
- 普通 Plan 9 的 SVE 路径记录用途、目标功能和候选标识，交阶段 4 使用锁定工具链探测助记符及操作数。匹配硬件而汇编器确实缺少支持时自动生成 WORD，并保留编码与校验记录。
- 记录保持 x86、项目 Go 不变的性能优化候选及静态可见风险，复杂函数记录位流、边界、错误行为等验证线索。记录现有 Go 等价入口、状态和堆引用的更新位置，供阶段 4/5 比较完整汇编与 Go 和汇编协同方案。有待用户决定的回退或语义取舍交阶段 3，同时记录后续自动选择的委托范围；扫描后新发现的选项按[无人值守规则](../SKILL.md#35-无人值守执行)自行选择并留痕，不再次询问。纯 Go 可作正确性对照；Go 汇编与 CGO SIMD 决策独立。
- 普通 Plan 9 主项目有迁移或优化候选时，按[任务交接](../references/plan9-parallel-migration.md#阶段-2-的任务交接)记录函数身份、Go 调用、递归组线索、公共结构与状态依赖。函数较多时补充复杂度与分组依据。阶段 2 依据本次构建条件、Go 入口、分派及跨函数引用登记可达性。全部可达及待判定的源 `TEXT` 进入交接，排除项须有同配置证据；阶段 4 扫描后复核依赖。
- 本阶段只评估与报告，**不改写汇编、不修改构建配置、不提前执行阶段 4**。

```bash
# 仅查看已确认的普通 Go Plan 9 文件头；Native 文件不进入此数组
for f in "${STAGE2_ASM_FILES[@]}"; do
    printf '%s\n' "$f"
    head -5 "$f"
done
```

对已确认的 amd64 / arm64 普通 Plan 9 文件执行 [阶段 2 CFG 提取](../references/plan9-cfg.md#阶段-2静态出图)。仅使用环境报告中的已备工具和明确的文件清单。将 `cfg.json`、`cfg.md`、主项目的 `task-handoff.json` 的位置、范围、解析状态及缺口加入依赖报告，供后续阶段读取。以正式提取器原图和锁定源文件中的 TEXT 声明逐项对账。可达函数缺图时记录缺口并恢复提取；保留函数名和 Go 回退入口只供诊断。可达性依据来源架构的调用和分派，目标架构现有 Go 回退可用于后续性能基线。

每当依赖分析发现具体 SVE 方向，排程须覆盖所属函数。把函数、区域 ID、指令行和数据流依据填入[任务交接的 `sve_regions`](../references/plan9-parallel-migration.md#阶段-2-的任务交接)。同一函数里的独立方向分别登记，包含尚需守卫、回退或模型补写才能验证的区域。阶段 4 直接读取这些条目安排生成，报告引用相同 ID。

对每个普通 Plan 9 热循环，核对交接中独立的完整循环和局部计算范围。引用循环入口、回边、退出、可观察写入和跨迭代进度，补充实际 Go 调用及边界依据。相同的外层可包含多个子块。局部模板的命中、缺失或预测收益只影响该块的实现路线。尚待核实的边或副作用随外层交接；实测排序留给阶段 4。

**Go 汇编文件分析规则**：

| 情况 | 静态结论 | 本阶段记录与后续建议 |
|------|------|---------|
| 文件名含 `_amd64.s` 且无对应 `_arm64.s` | **未发现同名 arm64 候选** | 保留所有可达及可达性未知的 `TEXT`，写入阶段 4 的任务交接，标注现有回退 |
| 文件名含 `_amd64.s` 且有对应 `_arm64.s` | **存在候选实现** | 静态核对声明与构建约束；编译和运行留到阶段 5 |
| 文件名无架构后缀（如 `foo.s`） | **架构约束待静态核对** | 读取 build tags；需拆分时仅记为阶段 4 建议 |
| 汇编文件使用 x86 专属指令 | **存在架构限定** | 将 arm64/纯 Go 候选和风险写入技术报告，由阶段 4/5 验证 |

---

### 6. 分析 vendor 目录中的预编译二进制

```bash
# 查找 vendor 目录中的预编译二进制文件
find "$PROJECT_ROOT/vendor" -name .git -prune -o -type f \
    \( -name "*.so" -o -name "*.a" -o -name "*.dylib" -o -name "*.dll" \) -print 2>/dev/null

# 检查每个二进制文件的架构
while IFS= read -r -d '' f; do
    printf '%s\n' "$f"
    file "$f"
done < <(find "$PROJECT_ROOT/vendor" -name .git -prune -o -type f \( -name "*.so" -o -name "*.a" \) -print0 2>/dev/null)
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

> **输出方式**：报告以 Markdown 格式**写入** `$WORK_DIR/reports/dependency_analysis_<项目名>.md`，同时将完整内容**输出到客户端对话界面**。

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

只列需要客户决定的外部资源、依赖变更或业务约束。可达 `TEXT` 和 SVE/WORD 线索填入第 3 节及任务交接，Go 版本由阶段 1 的选择器处理。记录已知选项及后续自动选择的建议范围，由主控结合真实用户决定或既有明确委托处理；本报告不新增阶段 4/5 的确认要求。

> 建议按依赖深度标注优先级（P0 = 基础通信/IO 库，P1 = 核心基础设施客户端，P2 = 通用工具类库）

#### 10.3 报告模板

报告模板文件见 [report-template-example.md](assets/report-template-example.md)。

---

## 全局注意事项

- **子仓库优先适配策略**：存在私有模块依赖时，明确提示用户优先推动这些子仓库完成 ARM 适配
- **兼容与性能分别记录**：纯 Go、已有 arm64 实现或历史适配记录均不证明当前项目性能达标；本阶段只记录静态候选，阶段 5 实测。
- **Go 汇编候选缺口**：缺少 arm64/纯 Go 候选时记录阶段 4 适配和阶段 5 验证任务。阶段 2 不实现或验证
- **开源免查分支名**：`github.com`/`gitlab.com` 等公开平台的 Go 模块默认跳过分支名分析
- **输出方式**：报告以 Markdown 格式写入 `$WORK_DIR/reports/dependency_analysis_<项目名>.md`，同时输出到客户端对话界面

---

## 输出要求（硬性约束）

1. **必须**将依赖分析报告写入文件 `$WORK_DIR/reports/dependency_analysis_<项目名>.md`
2. **必须**将待确认项写入文件 `$WORK_DIR/reports/stage_2_pending_items.md`（格式见下方）
3. **必须**将待切换清单写入文件 `$WORK_DIR/reports/stage_2_switch_list.md`（格式见下方）
4. 即使无待确认项，也必须写入空清单并标注"无待确认项"
5. **严禁**向用户提问（你没有向用户提问的权限，需用户决策的项一律写入待确认项文件，由主编排经阶段 3.1 的正式提问入口筛选）
6. **严禁**修改项目源码或构建配置，以及执行上述「阶段 2 执行边界」禁止的任何临时构建、编译、生成或运行验证；报告中的兼容性结论注明静态证据，未验证项不得写成验证通过
7. 普通 Plan 9 CFG 和主项目任务交接的文件路径、输入范围、生成状态及待核对依赖写入报告，仅引用实际生成的文件。
8. 完成后，在你的最终回复中输出：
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
  decision:
    action: dependency_change
    subject: "<拟变更的外部依赖>"
    evidence: "<约束、冲突或现有资源>"
  question: "<需要客户决定的具体依赖变更>"
  options:
    - id: <选项id>
      label: "<选项标签>"
  context: "<决策依据>"
  priority: P0/P1/P2/P3    # 依赖优先级
```

## 待切换清单格式

每条待切换项写明依赖、当前引用、候选分支/commit 或 URL 及操作；从已有构建区分路线时可另填 `route`。历史适配记录供技术核对，本次切换授权归阶段 3.1 核对。无项时填空列表或“无待切换项”。

```
- dep_name: <依赖名>
  arm_branch: <ARM分支或commit>
  arm_url: <ARM版本URL（如有）>
  current_ref: <当前构建配置中的引用>
  switch_action: <具体切换操作描述>
  source: kunpeng_confirmed.md  # 来源
```
