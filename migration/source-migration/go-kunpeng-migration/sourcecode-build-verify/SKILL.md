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

**前置条件**：阶段 4 完成扫描与适配准备，构建配置已适配；SIMD 专项允许交接已完成集成准备的隔离候选，由本阶段构建、运行验证和择优后接入正式项目。

**输入参数**：

本子 Skill 接收以下三个路径变量作为输入：

- `<项目绝对路径>` -> `PROJECT_ROOT`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（go-kunpeng-migration skill 目录）

- `SKILL_DIR`：本 skill 自知（go-kunpeng-migration 目录 = 本子 skill 目录的上一层）。
- `PROJECT_ROOT`、`WORK_DIR`：主编排调用时由主编排传入；独立调用时优先从用户提示词取，未提供则向用户提问获取。

---

# 使用流程

## 1. 确定编译命令

在第一次编译前，先查阅项目的 README、`Makefile`、`build.sh` 等构建脚本确定正确的编译命令和编译目标，不要盲目猜测。

以下 `COMPILE_CMD` 是待执行命令的记录模板；Go、Bazel、Make、Blade 及包装脚本均使用第 3 节的同一日志/退出码处理：命令本体不再套 `tee`，包装脚本必须向外传递真实构建失败状态。实际执行选定命令时正确引用项目路径，不将日志、源码或不可信文本直接当 shell 命令求值。

### go mod 项目（Go 原生）

**ARM 原生编译**（在鲲鹏服务器上）：

```bash
# 确认架构
uname -m  # 应输出 aarch64

# 确认 Go 可用
go version

# 纯 Go 编译
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=0 go build -o <output> ./..."

# 含 CGO 编译（ARM 原生）
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=1 go build -o <output> ./..."

# 指定主编译目标（如 cmd/app）
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=1 go build -o bin/app ./cmd/app"
```

**交叉编译**（在 x86 上编译 arm64）：

```bash
# 纯 Go 交叉编译（无需 C 交叉编译器）
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o <output> ./..."

# 含 CGO 交叉编译（需 C 交叉编译器）
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc CXX=aarch64-linux-gnu-g++ go build -o <output> ./..."
```

> **编译目标来源**：来自阶段 1 environment-prepare/SKILL.md 的检测结果（通常在 Makefile 或 build.sh 中），或用户在阶段 3 确认的目标名。

### Bazel 项目

```bash
# 确认架构
ARCH=$(uname -m)

# 确认 Bazel 可用
bazel version 2>&1 | head -3

# 编译命令（ARM 配置）
COMPILE_CMD="cd $PROJECT_ROOT && bazel build //<主编译目标> --verbose_failures --config=linux_arm64"

# 若使用 build.sh 封装
COMPILE_CMD="bash $PROJECT_ROOT/build.sh"
```

### Make 项目

```bash
# 确认 Makefile 中的 arm64 目标
grep -E "arm64|aarch64" $PROJECT_ROOT/Makefile

COMPILE_CMD="cd $PROJECT_ROOT && make build-arm64"
# 或直接使用 go build
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=1 GOOS=linux GOARCH=arm64 go build -o bin/app ./cmd/app"
```

### Blade 项目

```bash
# 确认 blade 可用（版本需 >= 3.0 以支持 arm64）
blade --version 2>/dev/null

COMPILE_CMD="cd $PROJECT_ROOT && blade build <目标>"
```

---

## 2. 循环编译修复主流程

**SIMD 隔离候选入口**：阶段 4 尚未把 SVE/NEON 候选写入正式源码时，先读取其完整项目源码副本/overlay 及集成记录。逐候选以 `CANDIDATE_PROJECT_ROOT` 指向工作目录中的完整构建树，使用项目真实命令和下文相同的退出码/排错规则构建两架构，再进入 §7.1 的差分、目标运行与择优；不要求尚无 arm64 实现的正式项目先编译通过，也不以单文件汇编替代完整链接。候选任务只切换自身工作目录，主控 `PROJECT_ROOT` 始终表示正式项目；日志按候选 ID 区分并记入 `fix_history.txt`。选定后接入正式项目，再对正式 `PROJECT_ROOT` 执行完整构建与受影响回归，才能按正式产物收尾。无目标机时仅报告候选构建与待验证状态，或在已有授权内交付已验证回退，不把候选副本的成功当作正式项目成功。

涉及独立 C/C++、Sonic Loader JIT 或工具生成的静态 Native 时，先读取阶段 4 的来源/委托记录及 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5，再按下方循环处理。Sonic Native 仅按已识别的存在性与 JIT/SL 模式确定工具参数，排错也不得分析生成代码具体逻辑，所有生成及重新生成必须且只能通过 `asm2arm_tool`。普通 Go 文件内嵌 CGO、手写 Plan9 和其他错误继续走原有两级查询；生成物的文件后缀不能改变其来源分类，原 JIT/SL 模式不得因报错擅自互换。

```
ATTEMPT = 1

while true:

    ┌─────────────────────────────────────────┐
    │  执行编译，输出重定向到日志              │
    └─────────────────────────────────────────┘

    LOG_FILE = $WORK_DIR/logs/build_${ATTEMPT}.log
    按第 3 节执行选定构建命令并 tee 到 $LOG_FILE
    立即快照 Bash PIPESTATUS 数组（中间不执行其他命令）
    BUILD_EXIT_CODE = 快照[0]，LOG_EXIT_CODE = 快照[1]
    if LOG_EXIT_CODE != 0:
        → 日志写入失败，记录可获得的两项退出码并停止本轮收尾/自动修复
        → 先解决日志路径、权限或空间问题；本轮不得标为成功

    ┌─────────────────────────────────────────┐
    │  判断编译结果                           │
    └─────────────────────────────────────────┘

    if BUILD_EXIT_CODE == 0 && LOG_EXIT_CODE == 0 && 已核实构建系统真实成功:
        → 编译成功，跳到第 7 节收尾（专项验证仍须执行）
    else:
        → 非零构建码必为失败；日志没有 error: 不能改变此结论
        → 包装脚本掩盖失败或真实结果不明时先核查，不进入成功收尾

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

    手写 Plan9 错误先读取阶段 3 决策与阶段 4 记录，按第 5 节的 Plan9 路由补查规则/工具链/条件
    CGO 错误沿用对应 SIMD_STRATEGY；来源、语义或方案未明确时不直接套修复

    【第1级】查 build-error-quickfix.md 速查表
    路径：references/build-error-quickfix.md（扁平关键字表，扫描快）
    若速查表命中 → 核对来源、已选方案和成立条件后执行适用修复

    【第2级】速查表未命中 → 查 migration-cases 案例库（详细兜底）
    路由：references/migration-cases/ 下 generic-kunpeng-migration-index.md / version-compatibility-index.md / project-specific-index.md → 对应案例库
    若案例库命中 → 核对来源、已选方案和成立条件后执行适用修复

    每次执行第2级案例库查询时，必须在交互界面输出醒目标识（格式见第 5 节）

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

1. **校验路径**：确认用户提供的路径存在且包含代码仓内容（检查 `.git` 目录或关键文件如 `go.mod` / `WORKSPACE` / `Makefile`）
2. **更新构建配置**：
   - **go mod**：在 `go.mod` 中添加 `replace` 指令指向本地路径
     ```
     replace <模块名> => /本地/路径
     ```
   - **Bazel**：`git_repository` → `local_repository`，或修改 `url` 为 `file://` 本地路径
   - **Make/Blade**：更新依赖路径变量指向本地目录
3. **记录到修复历史**：在 `$WORK_DIR/reports/fix_history.txt` 记录权限问题、用户提供的路径、配置变更
4. **继续编译循环**：`ATTEMPT += 1`，重新执行编译

---

## 3. 执行编译命令（详细）

使用 Bash；必须在管道结束后立即保存整个 `PIPESTATUS`，再分别取构建命令和 `tee` 的状态。不能先取 `[0]` 再读取 `[1]`，因为赋值本身也会覆盖 `PIPESTATUS`。下面的 `if` 两分支都立即快照，使启用 `errexit`/`pipefail` 的调用环境也能保留失败状态。

```bash
ATTEMPT=1  # 每次循环递增
LOG_FILE="$WORK_DIR/logs/build_${ATTEMPT}.log"
mkdir -p "$WORK_DIR/logs" "$WORK_DIR/reports" || exit 1
printf '=== 第 %s 次编译 [%s] ===\n' "$ATTEMPT" "$(date)" \
  >> "$WORK_DIR/reports/fix_history.txt" || exit 1
cd "$PROJECT_ROOT" || exit 1

# 这里替换为第 1 节实际选定的构建命令；示例为 Go arm64 构建。
if CGO_ENABLED=1 GOOS=linux GOARCH=arm64 go build -o bin/app ./cmd/app \
     2>&1 | tee "$LOG_FILE"; then
    BUILD_PIPE_STATUS=("${PIPESTATUS[@]}")
else
    BUILD_PIPE_STATUS=("${PIPESTATUS[@]}")
fi
BUILD_EXIT_CODE=${BUILD_PIPE_STATUS[0]}
LOG_EXIT_CODE=${BUILD_PIPE_STATUS[1]}
printf 'build_exit=%s log_exit=%s log=%s\n' \
  "$BUILD_EXIT_CODE" "$LOG_EXIT_CODE" "$LOG_FILE" \
  >> "$WORK_DIR/reports/fix_history.txt" || exit 1

if [ "$LOG_EXIT_CODE" -ne 0 ]; then
    printf '构建退出码=%s；日志写入失败（退出码=%s）：%s\n' \
      "$BUILD_EXIT_CODE" "$LOG_EXIT_CODE" "$LOG_FILE" >&2
    exit "$LOG_EXIT_CODE"  # 停止本轮；先修复日志条件，不按编译成功收尾。
fi
# BUILD_EXIT_CODE 非零：进入第 4/5 节排错；为零：按下文核实真实构建结果。
```

### 判断编译成功的标准

- 构建命令真实退出码必须为 0，日志写入也必须成功。任何非零构建码均是失败，即使日志只有 `asm: unknown instruction`、没有 `error:` 字样，也不能进入成功收尾。
- 确认选定目标在本轮真实完成；需要产物的目标核对本轮产物，不能以历史残留文件作为成功证据。包装脚本吞掉下游退出码时，先修复状态传递或直接取得底层构建码；结果不明标“未确认”。
- 日志关键词用于定位错误和发现包装脚本异常，不作为成功判定器。`# package/path` 也可能是警告上下文，须读具体诊断；“没有匹配到 error”不等于编译通过。
- 两项退出码与实际构建结果确认成功后进入第 7 节，语义、目标运行和性能验证仍单独执行。

---

## 4. 提取关键错误信息

每次编译失败后，从 `$WORK_DIR/logs/build_${ATTEMPT}.log` 提取关键错误。日志可能很大，不要整篇读，按以下策略定位：

- **第一个 `: error:` 通常是根因**：后续错误常是连锁反应。定位第一个错误行，看其前后上下文。
- **Go 编译器错误格式**：`# package/path\n文件名:行号:列号: 错误信息`
- **CGO 编译错误**：CGO 编译失败时错误格式类似 C 编译器（`文件名:行号:列号: error: 信息`）
- **链接错误**：`undefined reference to '符号'` 或 `cannot find -l<库名>`
- **Bazel 的 FAILED 摘要在日志末尾**：Bazel 会在最后汇总失败目标和原因。
- **过滤误报**：含 `is error`/`no error`/`zero error` 的描述性文字不是真实错误。
- **包装脚本退出码为 0 也要核实**：若其吞掉下游失败状态，按第 3 节取得真实构建码；不能靠一组关键词排除所有失败。

---

## 5. 错误修复查询（两级）

**来源路由优先**：独立 C/C++ 与 Native 生成链（JIT/SL）先按阶段 4 记录和 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5 回到原委托或生成流程；未记录来源的新错误先补查来源。仅涉及 Native 生成链时，只依据工具/构建日志修正输入配置、参数或集成代码，再通过 `asm2arm_tool` 重新生成；不得分析生成代码具体逻辑或手改生成机器码、静态汇编、元数据，不得用通用案例擅自互换 JIT/SL，或以新增纯 Go、CGO、标量实现规避 Native 适配；CGO 的 `disable` 决策不适用于该链。Native 修复继续沿用源头命名和 NEON 保底；当前 CPU 支持 SVE 时，重新生成也须添加 `--features=+sve` 的 SVE 生成轮，后续同时保留 NEON/SVE 两条路线与运行时分发条件。下方速查表、案例库和 Plan9 专项排错继续用于其原有代码范围。

**首要依据**：先核对 `$WORK_DIR/reports/devkit-*/` 的扫描建议，再按下方速查表 → 案例库顺序修复。

**Go Plan9 专项排错**：错误涉及手写汇编指令、操作数、栈帧、参数/返回值、ABI 或文件选择时，先核对 `user_decisions.txt` 与 `fix_history.txt` 中阶段 4 的方案、语料规则/父项、KR、条件、工具链和验证记录。错误说明原条件未成立或证据不足时，返回 [阶段 4 源码适配](../source-migration-scan/SKILL.md) 4.2.2，按[语料接入说明](../source-migration-scan/references/plan9-corpus-integration.md)补查具体形式并更新修复/验证计划，再继续编译。速查表和案例只帮助定位错误，不提供另一套无条件映射；不得因报错自动改纯 Go、WORD、禁用或升级工具链。已确认方案内可修复的直接继续，确需改变方案时按主流程补齐决策。CGO GAS 和 Native 不进入此分支。

> **修复优先级（两级查询）**：
> 1. **第1级 — 速查表**：查 [build-error-quickfix.md](references/build-error-quickfix.md)（扁平关键字表，扫描快）；命中后核对来源、已选方案、工具链和成立条件，再执行适用修复
> 2. **第2级 — 案例库**：速查表未命中时，查 [migration-cases/](references/migration-cases/) 案例库（结构化教案，详细兜底）；命中后在来源与已确认方案内执行适用修复
>
> **醒目标识要求（强制）**：每次执行第2级案例库查询时，**必须**在 agent 交互界面输出醒目标识。无论命中与否都要输出，格式如下：
>
> ```
> [案例库查询] 错误关键字：<从日志提取的关键字>
>    查询路由：<generic-index / version-index / project-index> → <generic-cases / version-cases / project-cases>
>    查询结果：<命中 GENERIC-XX / VERSION-XX / PROJECT-XX，将按案例修复> 或 <未命中，尝试推理修复>
> ```

### 第1级：速查表

速查表已独立为 [build-error-quickfix.md](references/build-error-quickfix.md)，按错误类别分表（Go 汇编 / CGO 编译 / 链接错误 / build tags / 模块依赖），扁平关键字匹配，扫描快。命中后按上述来源/决策/条件约束修复，不能仅凭错误文字应用替换；未命中进入第2级。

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
5. 命中 → 按适用条件及已确认方案修复；未命中 → 在相同来源范围内分析，Plan9 补查具体语料/工具链证据；未知语义或需改变方案时记录并交主编排处理，不为通过编译静默降级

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
修复操作：<实际修改；Plan9 同时记录采用规则、条件核查及验证计划变化>
参考案例：<速查表表名 / migration-cases 案例ID / 阶段 4 汇编技术核查记录，若有>
修改文件：<文件路径>
修改范围：<行号>

EOF
```

---

## 7. 编译成功后收尾

涉及 Native 生成链（JIT/SL）时，先按 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5 通过工具记录、构建结果及黑盒测试验证实际 Loader/静态调用路径与目标平台行为，不分析生成代码具体逻辑。当前 CPU 支持 SVE 时，后续同时保留并验证 NEON/SVE 两条路线；核对 NEON 保底及“对应 SVE 产物已生成且运行 CPU 支持全部所需特性才选择 SVE”的分发配置，并确认 x86 逻辑未改。将实际重新生成、集成和验证证据及未执行项写入 `fix_history.txt` / `source_changes.txt`；编译成功不能证明性能无劣化。下方 §7.1 继续验证原有手写 Plan9（含其纯 Go 替代），不把工具生成的静态 Native 当作手写汇编；§7.2 通用收尾仍执行。

### 7.1 Go 汇编专项验证（条件执行）

先读取 `$WORK_DIR/reports/fix_history.txt` 的阶段 4 改造记录并核对实际源码。涉及 Go 汇编迁移（含纯 Go 替代）时，执行阶段 4 记录的验证计划和下列检查；原子、向量、syscall 等专项依据或验证要求缺失时，返回 [阶段 4 源码适配](../source-migration-scan/SKILL.md) 的 4.2.2 补充技术核查与记录，不跳过适用验证。使用映射语料的项目先核对记录中的规则ID/父项、KR、选定路线与未满足条件，按[语料接入说明](../source-migration-scan/references/plan9-corpus-integration.md)落实条件对应的测试；D/E/U 是文档分类，不能作为测试通过状态。

- 按项目命令完成 linux/amd64 与 linux/arm64 构建，适用时执行目标平台 `go vet` 的 asmdecl 检查；交叉编译测试二进制不等于执行测试。
- 在可用的鲲鹏目标机执行单元/差分、边界输入与 amd64 回归测试；原子增加内存序审查与并发压力测试，向量增加尾部和 CPU 回退验证，syscall 增加错误/中断/结构体/runtime 边界验证。
- 语料命中项按实际语义覆盖位宽/部分寄存器写回、flags 来源与消费者、别名、立即数边界；向量增加 legacy/VEX/EVEX 高位、掩码、128 位分组、保护页与实际支持 VL 的边界。使用新命名形式或 WORD 时按项目实际工具链核对编码/反汇编，再做差分验证；编译通过不能代替语义验证。
- 性能关键路径在目标鲲鹏 CPU 上执行基准测试。优化候选在相同语义合同与输入下对比 NEON/SVE/SVE2 的适用路线，同时记录微基准与端到端结果、实际 CPU/工具链/VL和状态搬运开销；最终以端到端收益选择，缺实测则保留“待验证”。`-race` 仅作补充，不能保证覆盖全部手写汇编访问。
- **SVE 路线专项（条件执行）**：阶段 4 委托了 [simd-sve-migration](../simd-sve-migration/SKILL.md) 的汇编项，各候选完整项目构建通过后按其 Skill 3 在实际交付的鲲鹏目标机上执行候选真机评估择优（含 P0-2 抢占压测、perf 打分、NEON 性能对照；历史案例目标为 920B），将选定产物接入正式源码树，重新执行正式项目双架构构建及受影响回归，并将结果写回 `fix_history.txt`。涉及 SVE2 时独立验证能力、具体形式和回退，不从 SVE 结果推断。缺少实际目标机时整项标记"待验证"，不得以其他 SVE 开发机的择优结果替代交付。
- 分别记录双架构构建、目标机运行、专项验证、性能结果与日志到 `$WORK_DIR/reports/fix_history.txt`，供阶段 6 总结。缺少目标机或未执行的测试标记“待验证”，不得用“交叉编译通过”宣称迁移已完全验证；测试失败则修复后重新构建/验证，无法解决时记录人工介入。

### 7.2 通用收尾

编译成功后还需向用户提示：

- **x86 双架构验证**：提示用户在 x86 机器上验证编译未被破坏——执行 `cd $PROJECT_ROOT && go build -o /tmp/test_x86 ./...`（或项目的 x86 构建命令），确认 x86 编译不受影响。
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
- [ ] 最终真实构建退出码为 0，日志写入成功，且已核实选定目标在本轮完成；未用 `tee` 状态或关键词未命中代替构建结果
- [ ] 产物架构已确认为 aarch64（`file` 命令验证）
- [ ] 已提示进行 x86 双架构兼容性验证
- [ ] 涉及 Go 汇编迁移时，已完成或明确标记待验证的双架构运行/专项/性能检查，未将交叉编译通过等同于迁移完全验证
- [ ] 使用 Plan9 语料时，规则条件和路线已对应到实际测试，构建/语义/性能及未执行项分别写入 `fix_history.txt`
- [ ] 已记录阶段 5 结束时间戳到 timeline.log
