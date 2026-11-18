---
name: sourcecode-build-verify
description: Go 鲲鹏迁移的编译验证子 Skill。作为 go-kunpeng-migration 阶段 5 被调用，或用户需要在鲲鹏（aarch64）环境编译 Go 项目、排查编译错误或查询鲲鹏迁移案例时使用。负责执行编译（原生编译或交叉编译）、提取关键错误，并依次查询 build-error-quickfix 速查表和 migration-cases 案例库完成修复与重试，在项目实际 Go 版本下完成双架构兼容、专项验证和鲲鹏 920B 性能优化闭环。不负责前置环境准备、静态依赖分析或替代阶段 4 的来源分流。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 编译验证与循环修复功能描述

本阶段循环编译、功能验证与性能测量。普通 Plan 9 迁移须满足 [候选覆盖与完成条件](../references/kunpeng-920b-performance.md#普通-plan-9-的完成条件)，不因“兼容”目标或标量已有收益而提前结束；其他部分按本次已确认目标验证。编译成功只是进入运行和性能验证的条件。无法解决的限制记入修复历史，验证其余可独立完成的部分，再交阶段 6 汇总实际结果。

**执行方式**：作为 go-kunpeng-migration 主 Skill 的阶段 5 子 Skill 调用。主编排直接在前台依次执行构建、运行与专项验证（含 Native 黑盒测试）、实机覆盖取证及无调试器复验、每轮 benchmark 和适用的 `benchstat`，等待当前命令退出并记录结果后才启动下一项。远程验证通过保持连接的前台 SSH 命令执行。不得用 shell `&`、`nohup`、`ssh -f`、分离会话或后台子任务运行这些步骤。

长命令如分段返回输出或返回仍在运行的会话，继续在同一会话读取输出直至退出。连接中断或命令超时时，先核实当前进程已结束再重试。用前台 `tee` 保留输出和日志时，记录实际验证命令的退出码。

**前置条件**：读取阶段 4 的扫描及改造状态。DevKit 扫描门控未满足时，只执行可独立完成且不需要源码或构建配置修改的验证；其余标为未执行并交阶段 6。

若阶段 4 使用并行转换，先核对本批次已结束生成并归档，按[集成与串行验证](../references/plan9-parallel-migration.md#集成与串行验证)固定候选比较所需的依赖和源码，比较后集成并验收交付树。验证期间保持被测副本固定，停止测试机上的其他迁移生成、探针或构建任务。需要修复时，结束当前验证并返回阶段 4，之后复验受影响实现与最终集成版本。

**输入参数**：

主编排传入原始项目 `ORIGINAL_PROJECT_ROOT`、工作目录 `WORK_DIR`、新版工作副本 `PROJECT_ROOT` 和旧版快照 `BASELINE_ROOT`。本子 Skill 的 `SKILL_DIR` 为上一级 go-kunpeng-migration 目录。

按 [迁移源码副本与交付](../references/migration-workspace.md) 先准备并核对实际运行主机的 `WORK_DIR` 和副本。新版在候选副本或其验证副本构建和测试，原版在从 `BASELINE_ROOT` 派生的测量副本构建和测试。无原版 arm64 基线时仅测新版。独立调用和远程执行同样先核对工作目录，所有改动、临时用例、缓存和产物都写在工作目录内。关键路径缺失时从既有记录恢复，仍不能确定时只继续其他可安全执行的步骤。

---

# 使用流程

## 1. 确定编译命令

在第一次编译前，先查阅项目的 README、`Makefile`、`build.sh` 等构建脚本确定正确的编译命令和编译目标，不要盲目猜测。脚本中选择 SDK、容器镜像或依赖整理的步骤也须遵守项目版本锁定，不因包装脚本存在而忽略。

### 项目版本与决策约束

先读取阶段 1 的 `PROJECT_GO`、完整版本/发行方及阶段 3 决策。所有编译、`go tool asm`、`vet`、测试和依赖整理使用该实际工具链，并设置 `GOTOOLCHAIN=local` 防止自动切换；构建系统内注册的 Go SDK 也必须一致。核对运行前后的 `go`/`toolchain` 声明和实际 `go version`，不能为 SVE、Loader 或模板升级/降级项目 Go。版本细节按需读取 [Go 版本与能力边界](../references/go-version-capabilities.md)。

只验证项目实际使用版本；用户/项目明确声明额外版本时才扩展，不强制 Go 1.20–1.26 全版本矩阵。旧 Go 1.16 的代码、构建标签和测试命令应采用该版本支持的形式，例如不能强行使用新版本 fuzz 子命令；可用普通随机/差分测试完成对应验证。

按[无人值守执行规则](../SKILL.md#35-无人值守执行)复用阶段 3 直接决定及统一委托。范围内的修复、WORD、兼容依赖调整和工具准备，没有逐项确认时自动比较选项、选定并执行，不能直接记为缺授权。执行前在 `user_decisions.txt` 记录原问题、各选项、选择及理由、`agent_auto` 和委托依据；`fix_history.txt` 关联 `decision_id` 并补实际验证结果。保持契约和明确限制；真实权限/资源缺口或无可行方案时保留最佳已验证实现，记录未完成项，继续独立验证并交阶段 6。本阶段不提问、不等待、不回跳阶段 3。

### 普通 Plan 9 规则与组合候选

接手或恢复候选时，包括独立调用和收到改写后的候选，先读取 `$WORK_DIR/reports/source_changes.txt` 中阶段 4 在首次生成汇编前写入的记录及生成结果，以及已有的 `fix_history.txt`。以源文件路径、函数符号和 `candidate_id` 关联候选，核对待验证的 `revision`、[整函数模板、代码块模板、指令映射](../source-migration-scan/references/plan9-corpus-integration.md#资源术语)三类资源各自的拟用、实际应用、仅参考或未命中，以及参数绑定、适用条件和模型补写。模板元数据自动继承的 `corpus_ids` 仅是来源线索，实际应用须有对应实现位置和用途。按 [阶段 4～6 的记录约定](../source-migration-scan/references/plan9-corpus-integration.md#阶段-4--5--6-的记录) 核对生成清单或实现证据。若已生成而缺事前记录，在日志中标明缺口，诊断时按现有证据补记为“事后追溯”。所有新候选，以及改变汇编、Go 宿主或生成输入的修复，都先回阶段 4，按 §6 完成生成前检查。仅复验同一产物时留在阶段 5。

用项目实际工具链验证完整函数、所有出口及 amd64 构建隔离，补充跨块 flags、寄存器别名、访存边界和调用/runtime 检查。LZ77 等有状态函数还需核对返回偏移、token、表与直方图以及分块续跑。精确差分应选择使用相同算法的对照，允许算法差异的参考用于压缩解压往返和性能比较。

按 [修复历史](#6-记录修复历史) 为每轮构建、修复、差分、复验及撤回追加记录。未运行的检查或未测量的收益分别标注“待验证”或“待测”。

主项目普通 Plan 9 先[比较候选](../references/plan9-replay-and-delivery.md#候选比较)。在候选副本上使用本阶段的构建、差分和性能入口，沿用阶段 4 固定的最小差分用例。每次修复封存新代次并先重跑原反例。通过适用正确性检查后，按[阶段 5 实测选型](../references/kunpeng-920b-performance.md#阶段-5收益口径与强制采用)比较含分派的实际入口，记录采用、已测未采用或仍待验证及待测的依据。

选型后执行[交付验收](../references/plan9-replay-and-delivery.md#交付验收)。用 `prepare` 和 `run` 从基线和选中代次重建、验证实际交付树，在真实入口补齐分派、回退、覆盖和性能证据。按[结果复用与复测规则](../references/plan9-replay-and-delivery.md#结果复用与复测)在 `fix_history.txt` 关联复用证据、提案、复测和各轮失败日志。缺证据或验证失败时继续可独立验证的目标，阶段 6 按实际合格子集或阶段性报告交付。

所有验证代码、驱动、缓存和原始产物放在项目外工作目录。语料分类、片段可汇编和历史模板证据分别记录，完整函数通过相应运行验证后再更新本次验证状态。涉及逻辑重写时按阶段 4 的技术流程继续迭代，授权缺口按无人值守执行规则处理。Native 继续执行专用生成链及黑盒验证。

### go mod 项目（Go 原生）

**ARM 原生编译**（在鲲鹏服务器上）：

```bash
# 确认架构
uname -m  # 应输出 aarch64

# 确认项目工具链与阶段 1 记录一致
GOTOOLCHAIN=local "$PROJECT_GO" version

# 纯 Go 编译
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=0 GOTOOLCHAIN=local \"$PROJECT_GO\" build -o <output> ./..."

# 含 CGO 编译（ARM 原生）
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=1 GOTOOLCHAIN=local \"$PROJECT_GO\" build -o <output> ./..."

# 指定主编译目标（如 cmd/app）
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=1 GOTOOLCHAIN=local \"$PROJECT_GO\" build -o bin/app ./cmd/app"
```

**交叉编译**（在 x86 上编译 arm64）：

```bash
# 纯 Go 交叉编译（无需 C 交叉编译器）
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=0 GOOS=linux GOARCH=arm64 GOTOOLCHAIN=local \"$PROJECT_GO\" build -o <output> ./..."

# 含 CGO 交叉编译（需 C 交叉编译器）
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc CXX=aarch64-linux-gnu-g++ GOTOOLCHAIN=local \"$PROJECT_GO\" build -o <output> ./..."
```

> **编译目标来源**：来自阶段 1 environment-prepare/SKILL.md 的检测结果（通常在 Makefile 或 build.sh 中），或用户在阶段 3 确认的目标名。

### Bazel 项目

```bash
# 确认架构
ARCH=$(uname -m)

# 确认 Bazel 可用
bazel version 2>&1 | head -3

# 编译命令（ARM 配置）
COMPILE_CMD="cd \"$PROJECT_ROOT\" && bazel --output_base=\"$WORK_DIR/build/bazel-candidate\" build //<主编译目标> --verbose_failures --config=linux_arm64"

# 若使用 build.sh 封装
COMPILE_CMD="cd \"$PROJECT_ROOT\" && bash ./build.sh"
```

### Make 项目

```bash
# 确认 Makefile 中的 arm64 目标
grep -E "arm64|aarch64" $PROJECT_ROOT/Makefile

COMPILE_CMD="cd $PROJECT_ROOT && make build-arm64 2>&1"
# 或直接使用 go build
COMPILE_CMD="cd $PROJECT_ROOT && CGO_ENABLED=1 GOOS=linux GOARCH=arm64 GOTOOLCHAIN=local \"$PROJECT_GO\" build -o bin/app ./cmd/app 2>&1"
```

### Blade 项目

```bash
# 确认 blade 可用（版本需 >= 3.0 以支持 arm64）
blade --version 2>/dev/null

COMPILE_CMD="cd $PROJECT_ROOT && blade build <目标> 2>&1"
```

---

## 2. 循环编译修复主流程

涉及独立 C/C++、Sonic Loader JIT 或工具生成的静态 Native 时，先读取阶段 4 的来源/委托记录及 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5，再按下方循环处理。Sonic Native 仅按已识别的存在性与 JIT/SL 模式确定工具参数，排错也不得分析生成代码具体逻辑，所有生成及重新生成必须且只能通过 `asm2arm_tool`。普通 Go 文件内嵌 CGO、手写 Plan9 和其他错误继续走原有两级查询；生成物的文件后缀不能改变其来源分类，原 JIT/SL 模式不得因报错擅自互换。

使用构建工具及依赖客户端支持的非交互模式，沿用已有凭据和仓库信任配置。工具准备或兼容调整在统一委托内时自动选择并登记；仅缺逐项记录不得结束尝试。缺真实凭据、权限或不可推导的必要输入时，记录所选备选及其结果，继续独立目标。在没有新修复依据时结束该目标的重试。

```
ATTEMPT = 1

while true:

    ┌─────────────────────────────────────────┐
    │  前台编译并保存输出到日志              │
    └─────────────────────────────────────────┘

    LOG_FILE = 第 3 节为本轮创建的独立日志路径
    前台执行 $COMPILE_CMD 并 tee 到 $LOG_FILE，等待退出
    BUILD_EXIT_CODE = 编译命令的退出码（Bash 中为 ${PIPESTATUS[0]}）
    → 追加本次构建结果及实际日志路径；普通 Plan 9 按 §6 关联实际参与的 candidate_id 和 revision
    → 日志写入失败时，保留现有证据，记录缺口，恢复日志写入后再执行本轮验证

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
        → 按 2.1 节复用已授权的路径或获取方式，校验并重试
        → 仍缺访问条件时记录未完成项，继续其他独立工作，完成后交阶段 6

    依据阶段 4 记录核对报错来源；未记录的新错误先补查来源
    if current_errors 涉及独立 C/C++ 或 Native 生成链（JIT/SL）:
        → 独立 C/C++ 错误按原委托范围交给 cpp-kunpeng-migration 修复并回传
        → Loader/静态生成物错误按专用参考 §5 修复源码、工具或集成配置，保持原模式重新生成
        → 来源不明或缺口未解决时记录该项未完成，继续其他独立目标，不进入下方通用修复
        → 获得新修复时续写 fix_history.txt / source_changes.txt，ATTEMPT += 1，重新验证受影响目标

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

    记录修复或未完成项到 $WORK_DIR/reports/fix_history.txt

    有新修复时 ATTEMPT += 1，继续验证
    无可执行修复时结束受影响目标，继续其他独立目标
    所有可执行验证结束后，交阶段 6 汇总实际结果
```

---

## 2.1. 代码仓权限问题处理

> **硬性约束**：遇到代码仓无权限访问时，**严禁在服务器其他目录查找相关代码仓**。按既有授权检查明确提供的路径或获取方式，缺少访问条件时记录未完成项。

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

### 2.1.2. 缺少访问条件时记录并继续

已有明确路径和授权时按下节处理。仍无法访问时，记录仓库标识、脱敏错误摘要、受影响的目标及恢复所需的授权路径或凭据条件。停止该项自动修复，继续不依赖该仓库的构建与验证。没有可继续的独立工作时，直接交阶段 6 生成阶段性报告。

### 2.1.3. 复用已授权本地路径

1. **校验并复制依赖**：核对所需版本、项目 Go 兼容性及替换授权。把用户提供的路径当作只读取源，将测试所需依赖复制到 `WORK_DIR` 内。
2. **调整验证配置**：仅在临时验证副本或命令参数中，将 Go `replace`、Bazel `local_repository` 或 Make/Blade 依赖路径指向工作目录内的依赖副本。该临时路径不纳入最终 patch。若交付确需变更依赖，使用可复现的依赖引用并记录其验证结果。
3. **记录到修复历史**：在 `$WORK_DIR/reports/fix_history.txt` 记录权限问题、依赖来源、验证副本及实际使用的构建配置
4. **继续编译循环**：`ATTEMPT += 1`，重新执行编译

---

## 3. 执行编译命令（详细）

```bash
ATTEMPT=${ATTEMPT:-1}  # 同一轮循环内递增，恢复调用时可以从 1 开始
cd -- "${PROJECT_ROOT:?}" || exit 1

mkdir -p "$WORK_DIR/logs" "$WORK_DIR/reports" || exit 1
LOG_FILE=$(mktemp "$WORK_DIR/logs/build_${ATTEMPT}.XXXXXXXX.log") || exit 1
FIX_LOG="$WORK_DIR/reports/fix_history.txt"

printf '=== 第 %s 次编译 [%s] 日志 %s ===\n' "$ATTEMPT" "$(date)" "$LOG_FILE" >> "$FIX_LOG" || exit 1

# 前台执行编译（go mod 原生编译示例）
if GOTOOLCHAIN=local CGO_ENABLED=1 GOOS=linux GOARCH=arm64 "$PROJECT_GO" build -o bin/app ./cmd/app \
  2>&1 | tee "$LOG_FILE"; then
  PIPE_EXIT_CODES=("${PIPESTATUS[@]}")
else
  PIPE_EXIT_CODES=("${PIPESTATUS[@]}")
fi
BUILD_EXIT_CODE=${PIPE_EXIT_CODES[0]}
LOG_EXIT_CODE=${PIPE_EXIT_CODES[1]}
printf '编译退出码 %s，日志写入退出码 %s，日志 %s\n' "$BUILD_EXIT_CODE" "$LOG_EXIT_CODE" "$LOG_FILE" >> "$FIX_LOG" || exit 1
```

### 判断编译成功的标准

日志写入成功后，编译退出码为 0 且日志中无真实 `error:` 行才算成功。日志写入失败时，先保存已有日志并处理记录缺口。

```bash
REAL_ERRORS=$(grep -cE "^# |: error:|error: |undefined:" "$LOG_FILE" || test "$?" -eq 1)
# LOG_EXIT_CODE -eq 0 且 BUILD_EXIT_CODE -eq 0 且 REAL_ERRORS -eq 0 -> 第 7 节收尾
# 日志写入成功但编译失败 -> 第 4 节提取错误、第 5 节修复
```

> **Go 编译错误特征**：Go 编译器错误通常以 `# package/path` 开头，后跟具体错误行。链接错误包含 `undefined reference` 或 `cannot find -l<lib>`。

---

## 4. 提取关键错误信息

每次编译失败后，从本轮记录的 `$LOG_FILE` 提取关键错误。日志可能很大，不要整篇读，按以下策略定位：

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

**Go Plan9 专项排错**：错误涉及 Go 手写汇编指令、操作数、栈帧、参数/返回值或 ABI 时，先核对 `$WORK_DIR/reports/source_changes.txt` 与 `$WORK_DIR/reports/fix_history.txt` 中的方案、技术依据和风险记录；需补充技术核查时返回 [阶段 4 源码适配](../source-migration-scan/SKILL.md) 的 4.2.2，由该阶段读取迁移参考并更新修复与验证要求，再继续本阶段编译循环。原有 DevKit/速查表/案例库查询顺序不变，CGO GAS 汇编不适用此分支。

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

普通 Plan 9 候选的每次构建、修复、差分、复验与最终处置发生后，立即向 `$WORK_DIR/reports/fix_history.txt` 追加事件。每条记录沿用源文件路径、函数符号、`candidate_id` 和 `revision`，涉及阶段 3 委托决策时另关联 `decision_id`。

- 记录每次执行的命令、所测版本与对照、结果和日志位置；同一轮构建或测试涉及多个函数时，可共享日志并列出对应的候选和版本。差分失败保留首个反例或其可重放输入/种子、预期与实际结果，以及已证实的根因或“根因待查”。
- 修复前将受影响的失败版本保存在 `WORK_DIR` 的隔离目录，记录副本或可相对明确基线重放的补丁路径及摘要。修改普通 Plan 9 候选的汇编、Go 宿主或生成输入前，沿用 `candidate_id` 增加 `revision`，在 `fix_history.txt` 关联失败证据并返回阶段 4。按[生成前检查](../references/plan9-replay-and-delivery.md#阶段-4-的检索与生成检查)完成 `inspect` 和 `plan` 后再改写、生成和归档。保留未受影响的检索及验证证据，按相同摘要复用。完成后追加前后版本、改动原因、实际优化点和资源应用变化，关联修复后同一反例的复验结果。生成失败且没有完整源码时，保留生成输入及错误日志。
- 采用、撤回或未采用时追加处置与依据。回退前保全要移除的候选证据，回退后记录实际撤除或恢复的文件与入口、保留实现的版本及其复验日志或未验证原因。即使该候选没有出现在最终源码差异，仍保留原始生成、失败、修复和复验记录供阶段 6 查询。

其他修复沿用下方格式。实际涉及 Native 改造、重新生成或集成变更时，同时续写既有 `source_changes.txt`，保留源文件/入口、JIT/SL 模式、NEON/按需 SVE 产物、生成命令、集成与分发变更和验证状态，供阶段 6 按条件汇总；仅识别或未执行的工作如实记录：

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

涉及 Native 生成链（JIT/SL）时，先按 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5 通过工具记录、构建结果及黑盒测试验证实际 Loader/静态调用路径与目标平台行为，不分析生成代码具体逻辑。当前 CPU 支持 SVE 时，后续同时保留并验证 NEON/SVE 两条路线；核对 NEON 保底及“对应 SVE 产物已生成且运行 CPU 支持全部所需特性才选择 SVE”的分发配置，并确认 x86 逻辑未改。将实际重新生成、集成和验证证据及未执行项写入 `fix_history.txt` / `source_changes.txt`；编译成功不能证明性能无劣化。下方 §7.1 验证普通 Plan9（含其纯 Go 对照/候选），不把工具生成的静态 Native 当作手写汇编；§7.2 的黑盒性能验证及 §7.3 通用收尾仍执行，Native 不适用普通 Plan9 的模板/WORD/反汇编流程。

### 7.1 Go 汇编专项验证（条件执行）

先读取 `$WORK_DIR/reports/source_changes.txt` 的阶段 4 改造记录及 `$WORK_DIR/reports/fix_history.txt` 的后续记录，并核对实际源码。涉及 Go 汇编迁移（含纯 Go 替代）时，执行阶段 4 记录的验证计划和下列检查；原子、向量、syscall 等专项依据或验证要求缺失时，返回 [阶段 4 源码适配](../source-migration-scan/SKILL.md) 的 4.2.2 补充技术核查与记录，不跳过适用验证。

- 使用项目锁定工具链按项目命令完成 linux/amd64 与 linux/arm64 构建，核对文件选择、声明/实现、旧版本构建标签；适用时执行目标平台 `go vet` 的 asmdecl 检查。交叉编译测试二进制不等于执行测试。
- 在鲲鹏目标机原生执行 arm64 单元/差分和边界用例，不新增 x86 运行用例；原子增加内存序审查与并发压力测试，向量增加尾部和 CPU 回退验证，syscall 增加错误/中断/结构体/runtime 边界验证。
- 普通 Plan9 核对阶段 4 的模板 ID/版本与前提、Go ABI/栈/寄存器、生成输入和命令；模板历史通过不代替当前项目验证。复杂算法、非叶子函数和有栈帧函数同样适用，增加相应调用、GC/栈增长等检查，不直接排除。
- 使用 WORD 的普通 Plan9 必须对应阶段 3 的有效授权，保留原指令、编码工具与版本、生成输入及编码核对结果；检查分支/重定位、CPU 分发和边界输入。缺少 WORD 授权时继续已授权的等价路线并记录该候选缺口，禁止手填猜测编码或升级 Go 绕过。此检查不用于 Sonic Native 生成物。
- 本次范围内普通 Plan 9 函数及其他已确认的性能关键路径按 §7.2 比较。`-race` 仅作补充，不能保证覆盖全部手写汇编访问。
- 按 §6 追加每个候选各版本的双架构构建、目标机运行、差分及专项结果。差分失败先保留反例和失败版本，再修复并复验。缺少目标机或未执行的测试标记“待验证”；无法解决时记录该候选的处置、未完成项及后续条件。

**Go 与汇编组合候选**按同一代次、同一结果树核对 Go 入口、包内声明、守卫与实际调用的汇编。用项目现有参考从实际入口做完整结果差分，分别断言快路径未进入、进入后零进展、已提交部分进展后交回和代表性热路径的行为。按契约覆盖空输入、输入截断、输入/输出边界及守卫临界值、回看距离、重叠复制、阶段切换及错误映射。续跑逐项核对输入消费、输出进度、缓冲位状态和后续块或下一次调用，确保完整操作只提交一次，未完成操作可由 Go 正确接手。 [有界快路径与 Go 状态机](../references/plan9-optimization-review.md#有界快路径与-go-状态机)

涉及私有 ABI 改造、指针生命周期或状态交接时，在项目实际 Go 的正常 GC 与抢占配置下运行相关并发压力用例，结合声明、栈图和写屏障审查。项目有对应并发读写用例时一并执行。关闭 GC 或异步抢占所得结果只供排障，准入和正式性能测量使用正常配置。记录运行配置和最小复现输入，根因未证实则保留待查。

#### 7.1.1 arm64 函数与可达分支 100% 覆盖

按[统一覆盖规则](../references/plan9-coverage.md)核对最终可调用的汇编函数、相关辅助调用链和 ISA 变体，结合实际二进制建立分支清单。组合候选的 Go 宿主通过功能、分派和续跑验证。阶段 2 [源码 CFG](../references/plan9-cfg.md#后续阶段读取) 可定位待测出口和输入线索，覆盖结论取最终实现的有效实机证据。优先复用项目测试，缺少断言或分支输入时在工作目录补齐测试用例并留证。禁止为提高覆盖率改动被测业务实现或强制分派到原契约不可达的路径。主控按指令和并发行为选择实机取证方式，复验同一二进制的自然执行及断言。逐分支核对同一线程和调用实例的后继，独占区间内停驻或调度锁诱发的命中只供诊断。调试会干扰时，可以采用同一最终二进制可唯一归因于该分支的原生结果。找到测试用例并运行通过仍需核实实际分支证据。函数调用过、Go 语句覆盖 100%、测试跳过或基准执行均不替代该证据。

将源码/二进制身份、用例/分支映射、有效命中/应覆盖数、受调试影响的记录、排除证明与未覆盖/未知项及 `reports/coverage/` 证据追加到 `fix_history.txt`，关联原候选代次。修复后重新核对受影响函数及调用链，不能将旧版本命中拼成新版 100%。取证困难按现有委托处理，仍有缺口时保持未完成并交阶段 6，不增加确认窗口。

### 7.2 鲲鹏 920B 性能比较与迭代

读阶段 4 的基线回执，按[基线规则](../references/kunpeng-920b-performance.md#目标与基线) 核对原版和候选起点的用途及负载可比性。缺少项目 benchmark 时，在 `WORK_DIR` 的隔离测试目录为被测版本补用例。

1. 通过单元、差分、边界和适用专项测试后，停止正在运行的 GDB 与覆盖取证负载，核对功能与性能所测候选及其实际入口一致。组合候选计入 Go 守卫、调用与进度提交、Go 续跑的开销。用锁定的 Go 准备测试二进制，在迁移服务器上前台原生运行 arm64。普通 Plan 9 在候选比较时按本次正确性证据开始测量，在选定交付组合后完成[覆盖与最终性能复验](../references/plan9-replay-and-delivery.md#交付验收)。核对覆盖和性能二进制各自的入口、Go 宿主及所选汇编实现，并提交与各自二进制、候选代次和原始证据绑定的[结构化摘要](../references/plan9-replay-and-delivery.md#覆盖与性能的结构化摘要)。每轮结束并保存有效样本后再继续，正式采样与同机编译、修复验证及压测分时执行。
   - **有可运行且可比的原版 arm64 基线**：用同一负载交错采集旧版和新版，每轮只运行一版。有可比样本时在前台运行 `benchstat`。
   - **无原版 arm64 基线**：项目级只运行新版 benchmark，保存绝对性能、实测条件和新版原始样本。已知原项目不支持 arm64 时跳过旧版性能构建。无基线时跳过基线采样、替代基线构造和迁移前后 `benchstat`。在验证记录和报告注明无基线原因，迁移前后对比为“不适用”。
2. 普通 Plan 9 核对阶段 4 的逐函数评估及全部登记候选；同代仅需补采样时继续阶段 5。新增或改写候选时，返回阶段 4 并复查受影响的优化。缺授权或资源的候选保留未完成状态，不从比较范围删除。正式比较每版至少 10 次独立采样，固定版本 benchstat、默认显著性水平 0.05。按统一选型规则比较最佳已验证 arm64 标量与向量候选，复验含分派的最终函数入口及适用的端到端场景。Native 按原流程基于当前 CPU 生成与分派，使用既有配置、日志和黑盒测试验证。
3. 归档 `$WORK_DIR/reports/performance/` 的原始样本及适用的 `benchstat` 比较。项目级记录取第 1 步的实际结果。普通 Plan 9 候选选型在 `fix_history.txt` 关联函数、适用的区域 ID、`candidate_id` 和所测 `revision`，记录标量对照、实际路径、耗时下降、统计结论、是否达到强制采用条件和最终选路依据。已测未采用的候选附实际对照与原因。模板及 WORD 细节关联 `source_changes.txt`。
4. 首版向量无收益时定位瓶颈，返回阶段 4 的工作副本作有依据的调整，再验证正确性与性能。连续两轮无稳定收益只能结束该调优方向，不能豁免其他未测的可行路线。既有 WORD 授权直接复用。范围或策略受限时依据阶段 3 已定的条件处置，保留尚未验证的可行候选，不标为不适用。缺少目标机、授权或资源时保留最佳已验证实现，继续独立验证，最终以阶段性报告列明未完成项。

普通 Plan 9 的可比负载出现回退或收益反转时，按[分负载定位性能回退](../references/kunpeng-920b-performance.md#分负载定位性能回退)先复现原受测路径。在独立的诊断运行中取证，将负载、观测、单因素对照及尚未确认的原因写入 `fix_history.txt`。修改候选时返回阶段 4 归档新代，正式计时沿用原入口并复跑受影响负载。

#### 7.2.1 同一 Go 业务入口的开关对照

普通 Plan 9 区域 SVE 候选使用同一 Go 业务入口，比较该候选二进制中可切换的两条路径。两条路径使用同一输入、初始状态、重置方法、计时边界和每次操作的工作量。计时前按 §7.1 的具名差分核对结果和续跑状态，并以实际入口用例证明两条分派。代表性命中场景须观察到 SVE。短输入等守卫回退可作为同组的其他场景。性能采样期间关闭取证和诊断计数。

对有界融合，差分还应验证整个批次只提交一次，以及零进展、部分提交后续跑和原始回退。用同一冻结树和测试二进制分别采集未融合到融合、融合非 SVE 到融合 SVE。两组共享同一个实际融合控制路径。测公开入口时以其完整业务操作为计时单位，区分候选内部对照与原版到最终版本的项目级比较。按[比较口径](../references/kunpeng-920b-performance.md#分别测量融合与-sve)核对变量及可归因范围。

将候选 ID、代次、结果树、源函数、区域和逻辑业务入口写入比较规格。用已有测试开关选择路径，缺少时在隔离验证副本中准备测试驱动。规格 JSON 使用以下字段。

- 顶层包含 `schema_version: 1`、`check_id`、`candidate_id`、`revision`、`result_tree`、`function_id`、`region_id`、适用的 `template_id`、`entry`、`switch_env` 和 `workloads`。输入文件在候选验证输入中封存。
- 每项负载包含唯一 `id`、`input: {path, sha256}`、`unit`、正整数 `work_per_op`、`conditions`、完整原始 `benchmark` 名称及 `selector`（Go `-test.bench` 正则）。`modes.baseline` 和 `modes.candidate` 各含 `value`（开关值）、`route`（实际路径，例如 `scalar`、`neon` 或 `sve`）和 `test`（具名激活用例）。记录输入、关键负载形态和计时设置。
- 采样器为激活用例和 benchmark 传入 `PLAN9_ENTRY_WORKLOAD` 和 `PLAN9_ENTRY_INPUT`。激活用例通过实际入口调用并断言路径与结果，以独立的标准输出行发出 `PLAN9_ENTRY ` 加 JSON 对象，包含 `entry`、`workload`、实读 `input_sha256`、`unit`、`work_per_op`、观察到的 `route` 和正整数 `calls`。采用 `fmt.Println` 等方式输出该行，使 `test2json` 能将其归属到具名用例。正式计时只执行 benchmark。

有界融合使用可选的 `comparison: {purpose, scope}`。两次对照分别填写 `purpose: fusion` 和 `purpose: sve_increment`。直接测整体变化时用 `combined`。业务热循环用 `scope: host`，完整公开操作用 `scope: public`。每个模式增加 `variant` 来标识实际实现，通过激活事件确认。两条标量路线可共用 `route`，由 `variant`、实际激活及工作量区分。发生融合的场景，激活事件的 `committed` 来自真实提交计数；守卫导致两条模式共用回退的场景保留同一实际变体。每组至少有一个负载观察到对应变化。

每个独立对照使用各自的 `check_id` 和输出目录。融合回执、SVE 回执和公开入口回执各按实际入口保留。对[有状态批次的回退归因](../references/kunpeng-920b-performance.md#有状态批次的三类成本)，同 ISA 的标量变体沿用 `purpose: fusion`，用不同 `variant` 区分，附唯一变更、实际路径、状态一致性及原对照桥接的证据。选型期间可对同一个已构建的二进制运行下方命令，用 `--checkout` 和实际文件路径代替验收驱动的上下文与占位符。最终树区域 SVE 检查仍要求观察到 SVE，融合和公开入口数据各保留自己的比较证据。

受管任务按[性能选型策略与默认入口](../references/plan9-replay-and-delivery.md#性能选型策略与默认入口)提交候选选型及最终默认态两类收据。选型用 `comparison.purpose: selection`，在实际候选和对照上执行已封存差分。最终树的 `public_default` 检查使用 `intent: default`，每个具名激活测试从公开入口证明实际分派及测试开关未设置。分别覆盖受益、关键和阈值附近的已登记负载。比较用的基线仍在同机交错采集，阶段 4 的样本保留作热点及历史证据。

在 `verify.json` 的性能驱动 `argv` 使用下列命令形态。锁定项目 Go 和独立的 benchstat 可执行文件身份。运行目录沿用验证项的源码副本和包设置。

```bash
python3 "$SKILL_DIR/scripts/plan9_entry_bench.py" prebuilt \
  --work-dir "$WORK_DIR" --go "$PROJECT_GO" --binary @BINARY@ --output @EVIDENCE_DIR@ \
  --spec "$ENTRY_SPEC" --package "$BENCH_PACKAGE" \
  --benchstat "$BENCHSTAT" --benchstat-sha256 "$BENCHSTAT_SHA256" --benchstat-version "$BENCHSTAT_VERSION"
```

将比较规格和实际负载摘要写入检查的 `inputs`，`summary` 填 `entry-benchmark.json`。在 `artifacts` 登记摘要、每个负载的两份 `<id>.<mode>.activation.jsonl`、各轮 `<id>.<mode>.<round>.log`（三位轮号）、两份 `<id>.<mode>.txt` 和 `<id>.benchstat.txt`。两种模式使用同一测试二进制前台交错采样，每种至少 10 轮。短测和内核直调可留作诊断。无原版 arm64 基线影响项目级对比，区域同入口对照仍执行。

### 7.3 通用收尾

编译成功后将下列实际结果交阶段 6 汇总。

- **amd64 兼容构建**：保留原实现与接口，汇总 amd64/arm64 文件选择和构建结果。本流程只新增 arm64 运行用例，不以未运行 x86 用例作为本次覆盖缺口；既有运行证据可如实引用，实际发现的兼容问题仍须处理。
- **产物架构确认**：确认编译产物为 aarch64 架构——`file bin/app` 应输出 `ELF 64-bit LSB executable, ARM aarch64`。

```bash
# 确认产物架构
file $PROJECT_ROOT/bin/<产物名>
# 期望输出：ELF 64-bit LSB executable, ARM aarch64
```

---

## 8. 快速检查清单

正常完成须满足 [普通 Plan 9 完成条件](../references/kunpeng-920b-performance.md#普通-plan-9-的完成条件)，并逐项核对下表。生效任务计划启用 `full_assembly` 时，按 `assembly_coverage` 核对源 `TEXT` 的汇编实现，未达到该要求时在阶段 6 报告缺口及保留路径。其他任务按完整入口及其实际实现验收。可行候选未测或适用验证未完成时同样生成阶段性报告。

- [ ] 已确定正确的编译命令（含 GOOS=linux GOARCH=arm64 或等效参数）
- [ ] 第 1 次编译已执行，每轮日志均有独立路径并已写入 `fix_history.txt`
- [ ] 若失败，已提取并分析关键错误信息
- [ ] 遇到代码仓权限问题时，已复用授权路径或记录缺口，并继续独立验证（未在服务器其他目录查找代码仓）
- [ ] 已查询速查表 / migration-cases 案例库匹配已知问题（两级查询）
- [ ] 首次生成前记录与实际生成结果已逐函数核对；三类资源的未命中和记录缺口均有说明
- [ ] `fix_history.txt` 已按候选及版本收录各轮构建、修复、差分和复验；未采用或撤回的版本及失败证据在最终源码差异为空时仍能追溯
- [ ] 实际发生 Native 变更时，已在既有记录中保留原 JIT/SL 模式、NEON/按需 SVE 改造、重新生成、集成与分发验证证据
- [ ] 最终编译成功（退出码 0，无 `error:` 行）
- [ ] 产物架构已确认为 aarch64（`file` 命令验证）
- [ ] 已记录 amd64 兼容构建结果及 arm64 原生运行验证；未执行的必要项明确标记待验证，不新增 x86 运行用例
- [ ] 项目 Go 版本、发行方与声明未变；只执行实际要求的版本范围
- [ ] 已记录普通 Plan9 模板/WORD 授权及验证证据，未越入 Native 生成链
- [ ] 适用时，Go 与汇编组合在同一代次通过入口差分、交接续跑及正常 GC 并发测试
- [ ] 最终范围内 arm64 汇编函数和全部适用变体功能通过，可达分支 100% 有效覆盖且无调试器复验通过；已核对分母完整性、无分支/不可达证明、未覆盖/未知项及实际取证日志
- [ ] 覆盖与性能测量分离，测试和驱动仅在工作目录；每个函数关联合法 benchmark 入口，测试代码和取证产物不进入 patch
- [ ] 每个范围内普通 Plan 9 函数已评估算法与向量化；登记的可行候选已验证并测量，或有具体不适用依据
- [ ] 满足强制采用条件的优化已接入；关键负载回退已处理，或按阶段 3 已记录的取舍处理真实冲突；最终入口已复验
- [ ] 编译、运行/专项检查、每轮采样及适用的 `benchstat` 均已按前台串行规则执行并记录实际结果
- [ ] 已完成新版性能测试、适用的性能比较、双架构构建及 arm64 运行/专项检查，未将交叉编译或标量收益等同于迁移完全验证；剩余缺口明确标记为未完成
- [ ] 已记录阶段 5 结束时间戳到 timeline.log
