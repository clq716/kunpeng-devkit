---
name: sourcecode-build-verify
description: Go 鲲鹏迁移的编译验证子 Skill。作为 go-kunpeng-migration 阶段 5 被调用，或用户需要在鲲鹏（aarch64）环境编译 Go 项目、排查编译错误或查询鲲鹏迁移案例时使用。负责执行编译（原生编译或交叉编译）、提取关键错误，并依次查询 build-error-quickfix 速查表和 migration-cases 案例库完成修复与重试，在项目实际 Go 版本下完成双架构兼容、专项验证和鲲鹏 920B 性能优化闭环。不负责前置环境准备、静态依赖分析或替代阶段 4 的来源分流。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 编译验证与循环修复功能描述

本阶段循环编译、功能验证与性能测量。普通 Plan 9 迁移须满足 [候选覆盖与完成条件](../references/kunpeng-920b-performance.md#普通-plan-9-的完成条件)，不因“兼容”目标或标量已有收益而提前结束；其他部分按本次已确认目标验证。编译成功只是进入运行和性能验证的条件。无法解决的限制记入修复历史，验证其余可独立完成的部分，再交阶段 6 汇总实际结果。

**执行方式**：作为 go-kunpeng-migration 主 Skill 的阶段 5 子 Skill 调用。主编排在前台串行执行各项检查，记录退出状态与证据。按[结果复用与复测](../references/plan9-replay-and-delivery.md#结果复用与复测)安排本轮需实际运行的构建、具名用例及专项（含 Native 黑盒）、实机覆盖与无调试器复验、benchmark 和适用的 `benchstat`。远程验证通过保持连接的前台 SSH 命令执行。不得用 shell `&`、`nohup`、`ssh -f`、分离会话或后台子任务运行这些步骤。

长命令如分段返回输出或返回仍在运行的会话，继续在同一会话读取输出直至退出。连接中断或命令超时时，先核实当前进程已结束再重试。用前台 `tee` 保留输出和日志时，记录实际验证命令的退出码。

**前置条件**：读取阶段 4 的扫描及改造状态。扫描报告缺失时先回阶段 4 恢复。DevKit 扫描门控仍未满足时，只执行可独立完成且不需要源码或构建配置修改的验证；其余标为未执行并交阶段 6。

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

按源文件、函数、`candidate_id` 与 `revision` 查阅对应 `source_changes.txt`、`fix_history.txt` 和候选归档。沿用阶段 4 的最小差分、固定输入及[资源记录](../source-migration-scan/references/plan9-corpus-integration.md#阶段-4--5--6-的记录)，只核对本轮涉及的项。缺少事前记录时在日志标明实际情况。

按[候选比较](../references/plan9-replay-and-delivery.md#候选比较)运行受影响的构建、具名差分、边界和分派，修复后先复跑原反例。涉及公共声明、依赖、构建标签或分派时扩大到受影响调用链和构建配置。修改汇编、Go 宿主或生成输入按 [§6](#6-记录修复历史) 处理新代次；同一产物的复验留在本阶段。

**已发现的 SVE 路径逐项执行。** 从阶段 4 的[向量候选对账](../references/plan9-replay-and-delivery.md#向量候选对账)追踪实际生成和运行证据。仍缺生成步骤且条件可解决时，结束本次验证后回阶段 4 执行，再继续验证。对可构建候选在目标机执行具名差分、边界和回退，验证真实入口有非零 SVE 命中。正确性通过后执行[同入口对照](../references/plan9-replay-and-delivery.md#同入口对照收据)。试测发现新路径或可拆开的子区域时回阶段 4 生成。未解决的差分、分派、资源和实测缺口附实际记录，按[完成条件](../references/kunpeng-920b-performance.md#普通-plan-9-的完成条件)继续补做或阶段性交付。

每轮修复从失败输入和直接调用者开始。实际涉及共享分派、公共接口、依赖或构建标签时，再扩大到对应包和配置。仅归档测试资料或修改报告时先核验原回执。按同一包和构建条件归并用例，让已经必跑的包测试提供逐用例断言。有冻结性能策略的最终组合在功能通过后先跑正式无跟踪测量，拒收时保存样本并回到选型；保留组合再按[缺失分支](../references/plan9-coverage.md#按缺边续跑)安排覆盖。

选型后由[交付验收](../references/plan9-replay-and-delivery.md#交付验收)统一准备和验证最终树。本节的通用编译示例和 §7 的专项说明用于选择参数和用例，所需检查由交付验收及其回执覆盖。候选隔离副本和最终验收前台串行，证据保存在项目外工作目录。

### 构建入口示例

沿用阶段 1 识别或阶段 3 确认的项目构建目标。下表用于选择 §3 的实际命令或填入交付验收规格。工具或包装脚本须使用已锁定的项目 Go。

| 项目入口 | ARM64 构建选择 |
| --- | --- |
| Go modules | `GOOS=linux GOARCH=arm64 GOTOOLCHAIN=local "$PROJECT_GO" build`，传入实际包或应用目标。按项目设定 `CGO_ENABLED`；含 CGO 的交叉构建使用对应的 `CC`、`CXX`。 |
| Bazel | 沿用 `build.sh` 或 `bazel --output_base="$WORK_DIR/build/bazel-candidate" build` 及项目 ARM64 配置和目标。 |
| Make | 沿用 Makefile 已确认的 ARM64 目标和工具链参数。 |
| Blade | 沿用项目目标及支持 ARM64 的已准备工具。 |

---

## 2. 循环编译修复主流程

1. 按本轮实际影响范围依 [§3](#3-执行编译命令详细) 前台执行构建，等待退出并按 [§6](#6-记录修复历史) 保存退出码和日志。成功时进入适用的运行检查或最终验收。
2. 失败时按 [§4](#4-提取关键错误信息) 定位首个有效错误。仓库访问问题走 [§2.1](#21-代码仓权限问题处理)，其他问题按 [§5](#5-错误修复查询两级) 区分来源并查询修复。独立 C/C++ 沿原委托修复，Native 通过专用链重新生成。
3. 使用非交互客户端和已有凭据，按统一委托选择并记录可执行的修复。修复后针对本次受影响的目标复验；无新依据时记录剩余缺口，继续独立目标并交阶段 6。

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

候选的最小构建和独立编译使用项目实际命令。以下形态从隔离候选或验证副本运行，`BUILD_COMMAND` 是 §1 选定的 Bash 参数数组；需要设置环境变量时由数组开头的 `env` 传递。日志和产物写入 `WORK_DIR`。

```bash
cd -- "${PROJECT_ROOT:?}" || exit 1
mkdir -p "$WORK_DIR/logs" || exit 1
LOG_FILE=$(mktemp "$WORK_DIR/logs/build.XXXXXXXX.log") || exit 1

if "${BUILD_COMMAND[@]}" >"$LOG_FILE" 2>&1; then
  BUILD_EXIT_CODE=0
else
  BUILD_EXIT_CODE=$?
fi
printf 'build exit=%s log=%s\n' "$BUILD_EXIT_CODE" "$LOG_FILE"
```

完整输出保存在日志。成功时引用路径和退出码，失败时按 §4 提取首个错误及必要上下文。构建工具可能误报成功时核对其错误摘要。最终受管理交付的构建由[验收规格](../references/plan9-replay-and-delivery.md#交付验收)统一执行。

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

按阶段 4 固定的测试执行当前用途的适用检查。候选只运行受影响范围，交付树由[交付验收](../references/plan9-replay-and-delivery.md#交付验收)统一核对。涉及普通 Plan 9 时，核对包的 Go 声明、ABI、栈、寄存器、构建隔离及实际调用。使用 WORD 时核对原指令、编码器及版本、生成参数和链接后指令字。在阶段三委托范围内由专项指定 WORD 的候选，以委托记录、精确范围及本候选的编码选择为依据，核对用户已有的禁止或范围限制。复核专项 C / C′ 独立产物时保留原始编码记录。交付公共 `regional_sve` 候选时，另核对同一组 SVE 指令的公共生成清单、与独立产物的逐条指令字对照及真实入口的分派和差分结果。普通 `auto` 转入 WORD 的候选仍按常规授权和实际探针结果验收。[专项指定 WORD](../simd-sve-migration/SKILL.md#专项指定-word)

- 在鲲鹏目标机原生执行具名差分、分派与边界断言。原子操作增加内存序审查和并发压力，向量检查尾部和 CPU 回退，syscall 检查错误、中断及 runtime 边界。交叉编译只提供构建证据；`-race` 作补充。
- Go 与汇编协作时，从实际 Go 入口验证守卫未进入、零进展交回、部分提交后续跑和代表性热路径。按[有状态边界差分](../references/plan9-test-templates.md#有状态边界差分)核对消费、输出及后续状态，完整操作只提交一次。精确状态以相同算法为对照。
- 私有 ABI、指针生命周期或状态交接改变时，在锁定 Go 的正常 GC 及抢占配置下执行适用并发测试，检查栈图和写屏障。关闭 GC 或抢占所得证据用于排障。

#### 7.1.1 arm64 函数与可达分支 100% 覆盖

选定交付树后，按[统一覆盖规则](../references/plan9-coverage.md)对最终 arm64 二进制的适用函数、辅助调用链及 ISA 变体取得实机可达分支 100% 覆盖，并执行无调试器复验。阶段 2 的 CFG 可用于定位用例；覆盖结论使用实际最终二进制的证据。每个具名输入一次跟踪多个需要的分支，断点两侧证据齐全就停用；复验从通过且仍匹配本次二进制的原始证据继续。追踪、原生复验及排除依据按[覆盖摘要](../references/plan9-replay-and-delivery.md#覆盖与性能的结构化摘要)保全，未覆盖或未知项关联代次并报为缺口。

### 7.2 鲲鹏 920B 性能比较与迭代

- 按项目命令完成 linux/amd64 与 linux/arm64 构建，适用时执行目标平台 `go vet` 的 asmdecl 检查；交叉编译测试二进制不等于执行测试。
- 在可用的鲲鹏目标机执行单元/差分、边界输入与 amd64 回归测试；原子增加内存序审查与并发压力测试，向量增加尾部和 CPU 回退验证，syscall 增加错误/中断/结构体/runtime 边界验证。
- 性能关键路径在目标鲲鹏 CPU 上执行基准测试。`-race` 仅作补充，不能保证覆盖全部手写汇编访问。
- **SVE 路线专项（条件执行）**：阶段 4 委托了 [simd-sve-migration](../simd-sve-migration/SKILL.md) 的汇编项，编译通过后须按其 Skill 3 在目标 920B 本尊上执行候选真机评估择优（含 P0-2 抢占压测、perf 打分、NEON 性能对照），选定产物替换源码树中的候选版本并将结果写回 `fix_history.txt`。缺少 920B 目标机时整项标记"待验证"，不得以其他 SVE 开发机的择优结果替代交付。
- 分别记录双架构构建、目标机运行、专项验证、性能结果与日志到 `$WORK_DIR/reports/fix_history.txt`，供阶段 6 总结。缺少目标机或未执行的测试标记“待验证”，不得用“交叉编译通过”宣称迁移已完全验证；测试失败则修复后重新构建/验证，无法解决时记录人工介入。

正式采样时停止调试、覆盖和其他干扰负载；组合候选的守卫、调用、提交与续跑包含在实际入口耗时。锁定工具链、试验条件和标准采样要求按[同入口对照收据](../references/plan9-replay-and-delivery.md#同入口对照收据)执行。先核对可复用的有效回执，再补缺失负载；性能选型证据与最终公开默认态证据分别按其用途验收。按 [§6](#6-记录修复历史) 关联候选、负载、原始样本和实际处置。

出现回退或收益反转时，按[分负载定位性能回退](../references/kunpeng-920b-performance.md#分负载定位性能回退)复现原受测路径，另行诊断。基于已取得的证据修改候选并复跑受影响负载。连续两轮无稳定收益只能结束相应调优方向；尚未验证的可行路线或缺少条件的检查按实际状态汇总。

#### 7.2.1 同一 Go 业务入口的开关对照

区域 SVE、融合增量及最终公开默认态，统一使用[规格、命令和证据说明](../references/plan9-replay-and-delivery.md#同入口对照收据)。同一冻结树和测试二进制可服务多个比较；SVE 工作量从目标路径的非空向量操作取证。阶段 5 恢复时先核对当前条件和已通过的正式样本，按[结果复用与复测](../references/plan9-replay-and-delivery.md#结果复用与复测)继续未通过项。每个比较独立证明实际分派和工作量，保留具名激活测试及原始样本。融合与 SVE 增量用共享的实际融合控制路径比较，整个批次的提交和 Go 续跑按 §7.1 核对。

### 7.3 通用收尾

从构建与验证回执提取实际 GOOS/GOARCH、工具链、文件选取、产物和各检查状态。独立构建产物以 `file` 核对目标架构。交付测试提交 arm64 原生运行证据与 amd64 兼容构建证据。项目或用户要求额外运行用例时按适用范围执行。

---

## 8. 快速检查清单

- [ ] 归档锁定的工具链、验证范围、每次失败及复验；Native 改动保留原模式和专用生成及黑盒验证证据。
- [ ] 交付树的双架构构建、asmdecl、差分、分派、回退、适用覆盖与公开默认态性能均按[交付验收](../references/plan9-replay-and-delivery.md#交付验收)核对。全量汇编任务另核对 `assembly_coverage`。
- [ ] 按[普通 Plan 9 完成条件](../references/kunpeng-920b-performance.md#普通-plan-9-的完成条件)核对候选处置和实测选型。实际缺口留给阶段性报告；把阶段 5 结束时间写入 `timeline.log`。
