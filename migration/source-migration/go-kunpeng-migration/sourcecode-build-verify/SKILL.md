---
name: sourcecode-build-verify
description: Go 鲲鹏迁移的编译验证子 Skill。作为 go-kunpeng-migration 阶段 5 被调用，或用户需要在鲲鹏（aarch64）环境编译 Go 项目、排查编译错误或查询鲲鹏迁移案例时使用。负责执行编译（原生编译或交叉编译）、提取关键错误，并依次查询 build-error-quickfix 速查表和 migration-cases 案例库完成修复与重试，直至编译成功。不负责前置环境准备、依赖分析和源码迁移扫描与适配。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 编译验证与循环修复功能描述

本阶段用于循环执行鲲鹏编译验证，分析编译错误，查阅案例库，修复后重试，直到编译成功。

**执行方式**：作为 go-kunpeng-migration 主 Skill 的阶段5 子 Skill 调用。

**前置条件**：阶段 4 完成，DevKit 扫描问题已处理，构建配置已适配。

**输入参数**：

路径沿用[主 Skill 的工作目录约定](../SKILL.md#工作目录约定)。`SOURCE_ROOT` 是只读原始源码，`WORK_DIR` 是外部工作目录，`PROJECT_ROOT="$WORK_DIR/source"` 是迁移副本，`SKILL_DIR` 是本子 Skill 的上一级目录。主编排传入这些路径。独立调用且尚无副本时，先按同一约定初始化工作目录和副本。

构建、生成和修复均在副本中执行。运行脚本前核对工作目录、符号链接、输出和缓存路径，以及 `go.work`、`replace` 等本地引用，确保写入落在工作目录。所有基线、候选和远端验证也使用临时副本。

---

# 使用流程

## 1. 确定编译命令

在第一次编译前，先查阅项目的 README、`Makefile`、`build.sh` 等构建脚本确定正确的编译命令和编译目标，不要盲目猜测。

### go mod 项目（Go 原生）

**ARM 原生编译**（在鲲鹏服务器上）：

```bash
# 确认架构
uname -m  # 应输出 aarch64

# 确认 Go 可用
go version

# 纯 Go 编译
COMPILE_CMD="CGO_ENABLED=0 go build -o <output> ./..."

# 含 CGO 编译（ARM 原生）
COMPILE_CMD="CGO_ENABLED=1 go build -o <output> ./..."

# 指定主编译目标（如 cmd/app）
COMPILE_CMD="CGO_ENABLED=1 go build -o bin/app ./cmd/app"
```

**交叉编译**（在 x86 上编译 arm64）：

```bash
# 纯 Go 交叉编译（无需 C 交叉编译器）
COMPILE_CMD="CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o <output> ./..."

# 含 CGO 交叉编译（需 C 交叉编译器）
COMPILE_CMD="CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc CXX=aarch64-linux-gnu-g++ go build -o <output> ./..."
```

> **编译目标来源**：来自阶段 1 环境检测报告表五——主构建系统决定本节分支，「封装层」列提供构建目标名与关键参数（`-ldflags`/`-tags`/GOOS/GOARCH 设置）；或用户在阶段 3 确认的目标名。
>
> **生效工具链与缓存（所有 go 命令通用）**：编译前读取阶段 1 环境报告表二「生效工具链（GOTOOLCHAIN）」——记录了 `goX.Y.Z` 时，下述 go 命令统一加 `GOTOOLCHAIN=<版本>` 前缀；未记录则不设置，避免意外下载工具链。所有 go 命令同时指定工作目录内缓存 `GOCACHE="$WORK_DIR/build/gocache" GOMODCACHE="$WORK_DIR/build/gomodcache"`（与原始源码区隔离，见工作目录约定）。

### Bazel 项目

```bash
# 确认架构
ARCH=$(uname -m)

# 确认 Bazel 可用
bazel version 2>&1 | head -3

# 编译命令（ARM 配置）
COMPILE_CMD="bazel --output_base=\"$WORK_DIR/build/bazel-output\" build //<主编译目标> --verbose_failures --config=linux_arm64"

# 若使用 build.sh 封装
COMPILE_CMD="bash build.sh"
```

> **--config 前置核对**：`--config=linux_arm64` 要求项目 `.bazelrc` 已定义该配置；未定义时改用 `--platforms` 平台约束，或向用户确认项目既有的 ARM 构建配置名，不得虚构配置名。

### Make 项目

```bash
# 确认 Makefile 中的 arm64 目标
grep -E "arm64|aarch64" $PROJECT_ROOT/Makefile

COMPILE_CMD="make build-arm64 2>&1"
# 或直接使用 go build
COMPILE_CMD="CGO_ENABLED=1 GOOS=linux GOARCH=arm64 go build -o bin/app ./cmd/app 2>&1"
```

### Blade 项目

```bash
# 确认 blade 可用（版本需 >= 3.0 以支持 arm64）
blade --version 2>/dev/null

COMPILE_CMD="blade build <目标> 2>&1"
```

---

## 2. 循环编译修复主流程

涉及独立 C/C++、Sonic Loader JIT 或工具生成的静态 Native 时，先读取阶段 4 的来源/委托记录及 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5，再按下方循环处理。Sonic Native 仅按已识别的存在性与 JIT/SL 模式确定工具参数，排错也不得分析生成代码具体逻辑，所有生成及重新生成必须且只能通过 `asm2arm_tool`。普通 Go 文件内嵌 CGO、手写 Plan9 和其他错误继续走原有两级查询；生成物的文件后缀不能改变其来源分类，原 JIT/SL 模式不得因报错擅自互换。

```
ATTEMPT = 1

while true:

    ┌─────────────────────────────────────────┐
    │  执行编译，输出重定向到日志              │
    └─────────────────────────────────────────┘

    LOG_FILE = $WORK_DIR/logs/build_${ATTEMPT}.log
    在 $PROJECT_ROOT 中执行 $COMPILE_CMD 并 tee 到 $LOG_FILE
    BUILD_EXIT_CODE = $?

    ┌─────────────────────────────────────────┐
    │  判断编译结果                           │
    └─────────────────────────────────────────┘

    if BUILD_EXIT_CODE == 0 && 日志中无 "error:" 行:
        → 编译成功，跳到第 7 节收尾

    ┌─────────────────────────────────────────┐
    │  提取关键错误信息                       │
    └─────────────────────────────────────────┘

    current_errors = 第 4 节的错误提取方法

    ┌─────────────────────────────────────────┐
    │  代码仓权限问题检测（特殊分支）         │
    └─────────────────────────────────────────┘

    if current_errors 命中代码仓权限问题关键字（见 2.1 节）:
        → 跳到 2.1 节权限问题处理（向用户提问）
        → 用户提供代码仓路径后，更新构建配置并继续编译
        → ATTEMPT += 1，继续循环

    依据阶段 4 记录核对报错来源；未记录的新错误先补查来源
    if current_errors 涉及独立 C/C++ 或 Native 生成链（JIT/SL）:
        → 独立 C/C++ 错误按原委托范围交给 cpp-kunpeng-migration 修复并回传
        → Loader/静态生成物错误按专用参考 §5 修复源码、工具或集成配置，保持原模式重新生成
        → 来源不明或阻塞未解决时记录并停止该项自动修复，交主编排处理，不进入下方通用修复
        → 在 fix_history.txt / source_changes.txt 续写实际改造、重新生成与集成证据，ATTEMPT += 1，继续循环

    ┌─────────────────────────────────────────┐
    │  分析错误并修复（两级查询）             │
    └─────────────────────────────────────────┘

    【第1级】查 build-error-quickfix.md 速查表
    路径：references/build-error-quickfix.md（扁平关键字表，扫描快）
    若速查表命中 → 按「修复」列描述修复

    【第2级】速查表未命中 → 查 migration-cases 案例库（详细兜底）
    路由：references/migration-cases/ 下 01/02/03 路由索引 → G/V/P-cases 案例库
    若案例库命中 → 按案例修复方法修复

    每次执行第2级案例库查询时，必须在交互界面输出醒目标识（格式见第 5 节）

    ┌─────────────────────────────────────────┐
    │  收敛保护                               │
    └─────────────────────────────────────────┘

    if ATTEMPT > 20 或 连续 3 次编译的错误摘要与修复前相同（修复无效）:
        → 停止自动修复，向用户提问（附错误摘要、已尝试的修复清单、剩余疑点）
        → 选项：继续自动修复（按用户给定的方向重置计数）/ 按用户人工指引修复 / 中止迁移
        → 用户选择与已尝试内容如实记录到 fix_history.txt；选择中止时交主编排处理

    记录修复操作到 $WORK_DIR/reports/fix_history.txt

    ATTEMPT += 1
```

---

## 2.1. 代码仓权限问题处理（向用户提问分支）

> **硬性约束**：遇到代码仓无权限访问时，**严禁在服务器其他目录查找相关代码仓**，**必须**向用户提问，由用户提供已下载好的代码仓路径。

### 2.1.1. 权限错误关键字识别

编译日志中出现以下任一关键字时，判定为代码仓权限问题：

| 关键字 | 典型场景 |
|--------|---------|
| `Permission denied (publickey)` | SSH 密钥未授权 |
| `could not read Username` / `Authentication failed` | HTTPS 仓库鉴权失败 |
| `Access denied` / `Repository not found` | 无仓库访问权限 |
| `fatal: unable to access` + `403`/`401` | HTTP 鉴权失败 |
| `ERROR: error cloning` + 权限相关字样 | Bazel `git_repository` 拉取失败 |
| `go: downloading` + `unexpected EOF` / `403` | go mod 拉取私有模块失败 |
| `fatal: could not clone` + 权限相关字样 | submodule 拉取失败 |

### 2.1.2. 向用户提问流程

检测到权限问题后，**立即停止自动修复**，**必须**向用户提问：

```
question:
  header: "代码仓权限"
  question: "编译过程中检测到代码仓 <仓库名/URL> 无访问权限（错误：<错误摘要>）。请提供已下载好的代码仓本地路径，或选择处理方式："
  options:
    - label: "提供本地路径"
      description: "我已在本地下载好该代码仓，将在后续提供路径"
    - label: "跳过该依赖"
      description: "暂不处理该依赖，继续编译其他目标（可能导致后续链接错误）"
    - label: "中止迁移"
      description: "中止整个迁移流程"
  multiSelect: false
```

### 2.1.3. 用户提供路径后的处理

1. **校验路径并复制**：确认用户提供的路径存在且包含代码仓内容（检查 `.git` 目录或关键文件如 `go.mod` / `WORKSPACE` / `Makefile`）。把构建需要的依赖复制到 `$WORK_DIR/downloads` 下的独立目录，并检查链接和缓存路径与原始源码区隔离。
2. **仅在迁移副本中更新构建配置**：
   - **go mod**：在 `go.mod` 中添加 `replace` 指令指向本地路径
     ```
     replace <模块名> => ../downloads/<依赖名>
     ```
   - **Bazel**：`git_repository` → `local_repository`，或修改 `url` 为工作目录下依赖副本的 `file://` 路径
   - **Make/Blade**：更新依赖路径变量指向本地目录
3. **记录到修复历史**：本机验证专用路径与可交付配置分开记录。在 `$WORK_DIR/reports/fix_history.txt` 记录权限问题、用户提供的路径、配置变更
4. **继续编译循环**：`ATTEMPT += 1`，重新执行编译

---

## 3. 执行编译命令（详细）

```bash
ATTEMPT=1  # 每次循环递增

LOG_FILE="$WORK_DIR/logs/build_${ATTEMPT}.log"
mkdir -p $WORK_DIR/logs

echo "=== 第 ${ATTEMPT} 次编译 [$(date)] ===" | tee -a $WORK_DIR/reports/fix_history.txt

cd -- "$PROJECT_ROOT" || exit 1

# 生效工具链与缓存：按阶段 1 环境报告与工作目录约束设置（见 §1）
export GOTOOLCHAIN=<阶段 1 表二记录的生效版本；未记录则删除本行>
export GOCACHE="$WORK_DIR/build/gocache" GOMODCACHE="$WORK_DIR/build/gomodcache"

# 执行编译（go mod 原生编译示例）
CGO_ENABLED=1 GOOS=linux GOARCH=arm64 go build -o bin/app ./cmd/app \
  2>&1 | tee $LOG_FILE

BUILD_EXIT_CODE=${PIPESTATUS[0]}
```

### 判断编译成功的标准

退出码为 0 且日志中无真实 `error:` 行才算成功：

```bash
REAL_ERRORS=$(grep -cE "^# |: error:|error: |undefined:" $LOG_FILE 2>/dev/null || echo 0)
# BUILD_EXIT_CODE -eq 0 且 REAL_ERRORS -eq 0 -> 编译成功，进入第 7 节收尾
# 否则进入第 4 节提取错误、第 5 节修复
```

> **Go 编译错误特征**：Go 编译器错误通常以 `# package/path` 开头，后跟具体错误行。链接错误包含 `undefined reference` 或 `cannot find -l<lib>`。

---

## 4. 提取关键错误信息

每次编译失败后，从 `$WORK_DIR/logs/build_${ATTEMPT}.log` 提取关键错误。日志可能很大，不要整篇读，按以下策略定位：

- **第一个 `: error:` 通常是根因**：后续错误常是连锁反应。定位第一个错误行，看其前后上下文。
- **Go 编译器错误格式**：`# package/path\n文件名:行号:列号: 错误信息`
- **CGO 编译错误**：CGO 编译失败时错误格式类似 C 编译器（`文件名:行号:列号: error: 信息`）
- **链接错误**：`undefined reference to '符号'` 或 `cannot find -l<库名>`
- **Bazel 的 FAILED 摘要在日志末尾**：Bazel 会在最后汇总失败目标和原因。
- **过滤误报**：含 `is error`/`no error`/`zero error` 的描述性文字不是真实错误。
- **退出码为 0 也要查**：部分构建系统即使编译失败也返回 0。

---

## 5. 错误修复查询（两级）

**来源路由优先**：独立 C/C++ 与 Native 生成链（JIT/SL）先按阶段 4 记录和 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5 回到原委托或生成流程；未记录来源的新错误先补查来源。仅涉及 Native 生成链时，只依据工具/构建日志修正输入配置、参数或集成代码，再通过 `asm2arm_tool` 重新生成；不得分析生成代码具体逻辑或手改生成机器码、静态汇编、元数据，不得用通用案例擅自互换 JIT/SL，或以新增纯 Go、CGO、标量实现规避 Native 适配；CGO 的 `disable` 决策不适用于该链。Native 修复继续沿用源头命名和 NEON 保底；当前 CPU 支持 SVE 时，重新生成也须添加 `--features=+sve` 的 SVE 生成轮，后续同时保留 NEON/SVE 两条路线与运行时分发条件。下方速查表、案例库和 Plan9 专项排错继续用于其原有代码范围。

**首要依据**：先核对 `$WORK_DIR/reports/devkit-*/` 的扫描建议，再按下方速查表 → 案例库顺序修复。

**Go Plan9 专项排错**：错误涉及 Go 手写汇编指令、操作数、栈帧、参数/返回值或 ABI 时，先核对 `$WORK_DIR/reports/fix_history.txt` 中阶段 4 的方案、技术依据和风险记录；需补充技术核查时返回 [阶段 4 源码适配](../source-migration-scan/SKILL.md) 的 4.2.2，由该阶段读取迁移参考并更新修复与验证要求，再继续本阶段编译循环。原有 DevKit/速查表/案例库查询顺序不变，CGO GAS 汇编不适用此分支。

> **修复优先级（两级查询）**：
> 1. **第1级 — 速查表**：查 [build-error-quickfix.md](references/build-error-quickfix.md)（扁平关键字表，扫描快）；命中则按「修复」列描述修复
> 2. **第2级 — 案例库**：速查表未命中时，查 [migration-cases/](references/migration-cases/) 案例库（结构化教案，详细兜底）；命中则按案例修复方法修复
>
> **醒目标识要求（强制）**：每次执行第2级案例库查询时，**必须**在 agent 交互界面输出醒目标识。无论命中与否都要输出，格式如下：
>
> ```
> [案例库查询] 错误关键字：<从日志提取的关键字>
>    查询路由：<generic-index / version-index / project-index> → <generic-cases / version-cases / project-cases>
>    查询结果：<命中 GENERIC-XX / VERSION-XX / PROJECT-XX，将按案例修复> 或 <未命中，尝试推理修复>
> ```

### 第1级：速查表

速查表已独立为 [build-error-quickfix.md](references/build-error-quickfix.md)，按错误类别分表（Go 汇编 / CGO 编译 / 链接错误 / build tags / 模块依赖），扁平关键字匹配，扫描快。命中即按「修复」列描述修复，未命中进入第2级。

### 第2级：案例库路由查询流程

案例库位于 `references/migration-cases/`，按错误类别分三系列，每系列有「路由索引 + 案例库」两文件：

| 系列 | 路由索引文件 | 案例库文件 | 适用错误 |
|------|------------|----------|---------|
| 通用 ARM 适配 | [generic-kunpeng-migration-index.md](references/migration-cases/generic-kunpeng-migration-index.md) | [generic-kunpeng-migration-cases.md](references/migration-cases/generic-kunpeng-migration-cases.md) | 通用 ARM 适配（Go 汇编指令、CGO intrinsics、build tags 等架构无关问题） |
| 版本兼容性 | [version-compatibility-index.md](references/migration-cases/version-compatibility-index.md) | [version-compatibility-cases.md](references/migration-cases/version-compatibility-cases.md) | 版本兼容性（Go 版本、依赖模块版本、CGO 库版本冲突） |
| 项目特有 | [project-specific-index.md](references/migration-cases/project-specific-index.md) | [project-specific-cases.md](references/migration-cases/project-specific-cases.md) | 项目特有（部署流水线、manifest、so 路径等项目级问题） |

**查询步骤**：

1. 从编译错误日志提取关键字
2. 按错误类别选路由索引文件，扫描「摘要」列匹配关键字 → 定位案例 ID
3. 跳到对应案例库文件，按 ID 查看完整修复方法
4. **输出醒目标识**（见上方格式），命中与否都要输出
5. 命中 → 按案例修复方法执行；未命中 → 基于错误信息与 ARM 迁移知识推理修复，继续循环

> **类别判定速查**：
> - 错误含 Go 汇编指令 / CGO intrinsics / build tags → **通用 ARM 适配系列**
> - 错误含 Go 版本 / 依赖模块版本 / CGO 库版本不一致 → **版本兼容性系列**
> - 错误含部署 / manifest / so 路径 / 流水线 → **项目特有系列**

---

## 6. 记录修复历史

每次修复后，立即追加记录到修复历史文件。实际涉及 Native 改造、重新生成或集成变更时，同时续写既有 `source_changes.txt`，保留源文件/入口、JIT/SL 模式、NEON/按需 SVE 产物、生成命令、集成与分发变更和验证状态，供阶段 6 按条件汇总；仅识别或未执行的工作如实记录：

```bash
FIX_LOG="$WORK_DIR/reports/fix_history.txt"

cat >> $FIX_LOG << EOF
=== 第 ${ATTEMPT} 次尝试 ===
时间：$(date)
错误摘要：<错误类型，如 "asm: unknown instruction MOVD in foo_arm64.s">
错误根因：<根因分析，如 "arm64 汇编使用了错误的指令助记符">
修复操作：<具体修改，如 "在 src/math/foo_arm64.s:23 将 MOVD 改为 MOVD ">
参考案例：<速查表表名 / migration-cases 案例ID / 阶段 4 汇编技术核查记录，若有>
修改文件：<文件路径>
修改范围：<行号>

EOF
```

---

## 7. 编译成功后收尾

涉及 Native 生成链（JIT/SL）时，先按 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5 通过工具记录、构建结果及黑盒测试验证实际 Loader/静态调用路径与目标平台行为，不分析生成代码具体逻辑。当前 CPU 支持 SVE 时，后续同时保留并验证 NEON/SVE 两条路线；核对 NEON 保底及“对应 SVE 产物已生成且运行 CPU 支持全部所需特性才选择 SVE”的分发配置，并确认 x86 逻辑未改。将实际重新生成、集成和验证证据及未执行项写入 `fix_history.txt` / `source_changes.txt`；编译成功不能证明性能无劣化。下方 §7.1 继续验证原有手写 Plan9（含其纯 Go 替代），不把工具生成的静态 Native 当作手写汇编；§7.2 通用收尾仍执行。

### 7.1 Go 汇编专项验证（条件执行）

先读取 `$WORK_DIR/reports/fix_history.txt` 的阶段 4 改造记录并核对实际源码。涉及 Go 汇编迁移（含纯 Go 替代）时，执行阶段 4 记录的验证计划和下列检查；原子、向量、syscall 等专项依据或验证要求缺失时，返回 [阶段 4 源码适配](../source-migration-scan/SKILL.md) 的 4.2.2 补充技术核查与记录，不跳过适用验证。

**测试复用三级优先（z04 强制，置于一切新测试编写之前）**：

| 级别 | 来源 | 操作 |
|---|---|---|
| **1. 项目已有测试** | `grep -r "func Test\|func Benchmark" $PROJECT_ROOT --include="*_test.go"` + 与阶段 2 入口登记表匹配 | 已有测试名**直接填入 entries.json 的 tests/benchmarks 字段**（verify_entries 已支持在候选树上执行），跳过差分渲染 |
| **2. 用例库匹配** | cases.json 按 family+selectors 匹配（`plan9_tests.py select --semantics`）+ **test_cache.json 结论缓存** | 同一入口已有 pass 结论的 case_ids **不重跑**；只跑增量 case + 新候选差分；跨项目同族内核结论直接引用（标注 cross-project） |
| **3. 最小手写差分** | 仅当 1/2 都不覆盖 | `plan9_tests.py render` 生成（**必须引用用例库 case 模板**，仅绑定项目特定 actual/reference——禁止从零发明测试结构）；完成后**测试文件+case_ids+结论回写 test_cache.json**，下次同族免写 |

**候选树测试工件治理（z07）**：
- 调试 / 二分 / 追踪测试文件**强制 `_dbg` 前缀**（如 `encv4_dbg_test.go`）——正式差分测试不带前缀
- 交付前清理：候选树接入 PROJECT_ROOT 时，`_dbg*` 文件**不随接入**；完整候选树（含调试文件）保留在 `build/` 供溯源
- 模型验证 / 精确边界测试：若语义等价于正式差分则合并入正式文件；否则同样 `_dbg` 前缀并在接入时排除
- **P0-2 并发压测（硬性前置，z07）**：SVE 候选接入前必须通过最小压测（8 goroutine × 3000 迭代 ≈ 30 秒，开 GC+异步抢占），未通过 → 撤回——此门禁不再推迟到部署前

- 按项目命令完成 linux/amd64 与 linux/arm64 构建，适用时执行目标平台 `go vet` 的 asmdecl 检查；交叉编译测试二进制不等于执行测试。
- 在可用的鲲鹏目标机执行单元/差分、边界输入与 amd64 回归测试；原子增加内存序审查与并发压力测试，向量增加尾部和 CPU 回退验证，syscall 增加错误/中断/结构体/runtime 边界验证。`-race` 可补充并发验证，但无法覆盖所有手写汇编访问。
- 按[逐入口验证](../references/plan9-operator-workflow.md#阶段-5-及-6)核对本轮匹配结果、已生成候选与实际接入的 ISA。缺少可行的 SVE 候选时返回阶段 4 补齐，包括需要 `WORD` 的版本。
- 所有迁移入口做功能验证。每个接入的算子候选都必须在同一个真实入口参加性能比较。SVE 候选先执行功能差分、实际分派及链接后指令编码核验，通过后在目标机与基线及其他候选实测。缺少 benchmark 时按入口补齐。未接入的可行 SVE、缺证据或缺目标机的比较均保留"待验证"。确认只有兼容或原子迁移的入口写"无需性能测试"。
- **SVE 择优专项（条件执行）**：阶段 4 按[算子流程](../references/plan9-operator-workflow.md)处理的 SIMD 汇编项（含 SIMD 前置 P0 门禁与 SVE/NEON 双候选），编译通过后须按其「阶段 5 及 6」择优纪律在交付目标鲲鹏服务器本尊上执行候选真机评估择优（含 P0-2 抢占压测、perf 归因、NEON 性能对照），执行器为 `plan9_verify_entries.py`（z04 起支持 `--rounds-adaptive` 自适应轮次、`--budget` 墙钟预算、`--test-cache` 用例结论缓存）；选定产物替换源码树中的候选版本并将结果写回 `fix_history.txt`。缺少目标机时整项标记"待验证"，不得以其他 SVE 开发机的择优结果替代交付。
- **Plan 9 候选验证接口**（阶段 4 → 阶段 5）：输入契约 = 阶段 4 交付的 `matches.json` / `candidate.json` / recipe / 入口登记表；执行器 = `$SKILL_DIR/scripts/plan9_verify_entries.py`（设计归属阶段 4，本阶段负责执行与迭代）；纪律规范 = [plan9-operator-workflow.md](../references/plan9-operator-workflow.md)「阶段 5 及 6」。
- **单一命令编排（z05 强制）**：上述步骤**必须**经 `plan9_migrate.py run --cpg ... --recipe-dir ... --output ... --budget 40m` 一次执行（含 auto-proof/停滞检测/自适应轮次/测试缓存），**不得手动逐命令执行管线**。仅当 orchestrator 自身报错时降级为手动，并在 fix_history 登记降级原因。**验收：`migration_report.json` 必须存在于输出目录**。仅当 auto-proof 报 `needs-agent` 时，主编排直接构造剩余证明（不开子 agent）。
- 分别记录双架构构建、目标机运行、专项验证、性能结果与日志到 `$WORK_DIR/reports/fix_history.txt`，供阶段 6 总结。缺少目标机或未执行的测试标记"待验证"，不得用"交叉编译通过"宣称迁移已完全验证；测试失败则按[归因-回炉规则](../references/plan9-operator-workflow.md#阶段-5-及-6)处理——生成侧缺陷回阶段 4 修正 recipe 或模板后重新生成，手写候选按约束修正后重跑，两轮仍失败记录撤回并留档；无法解决时记录人工介入。

### 7.2 通用收尾

编译成功后还需向用户提示：

- **x86 双架构验证**：提示用户在 x86 机器的临时源码副本应用交付补丁，再用项目的 x86 构建命令验证。
- **产物架构确认**：确认编译产物为 aarch64 架构——`file bin/app` 应输出 `ELF 64-bit LSB executable, ARM aarch64`。

```bash
# 确认产物架构
file $PROJECT_ROOT/bin/<产物名>
# 期望输出：ELF 64-bit LSB executable, ARM aarch64
```

---

## 8. 快速检查清单

编译验证阶段完成后，确认以下所有项均已完成：

- [ ] 已确定正确的编译命令（含 GOOS=linux GOARCH=arm64 或等效参数）
- [ ] 第 1 次编译已执行，日志已保存到 `$WORK_DIR/logs/build_1.log`
- [ ] 若失败，已提取并分析关键错误信息
- [ ] 遇到代码仓权限问题时，已向用户提供本地路径（未在服务器其他目录查找代码仓）
- [ ] 已查询速查表 / migration-cases 案例库匹配已知问题（两级查询）
- [ ] 每次修复均已记录到 `fix_history.txt`
- [ ] 实际发生 Native 变更时，已在既有记录中保留原 JIT/SL 模式、NEON/按需 SVE 改造、重新生成、集成与分发验证证据
- [ ] 编译循环未触发收敛保护；触发时已按用户选择处理并记录到 fix_history.txt
- [ ] 最终编译成功（退出码 0，无 `error:` 行）
- [ ] 产物架构已确认为 aarch64（`file` 命令验证）
- [ ] 已提示进行 x86 双架构兼容性验证
- [ ] 涉及 Go 汇编迁移时，已完成或明确标记待验证的双架构运行/专项/性能检查，未将交叉编译通过等同于迁移完全验证
- [ ] 已记录阶段 5 结束时间戳到 timeline.log
