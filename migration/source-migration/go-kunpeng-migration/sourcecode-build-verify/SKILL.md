---
name: sourcecode-build-verify
description: Go 鲲鹏迁移的编译验证子 Skill。作为 go-kunpeng-migration 阶段 5 被调用，或用户需要在鲲鹏（aarch64）环境编译 Go 项目、排查编译错误或查询鲲鹏迁移案例时使用。负责执行编译（原生编译或交叉编译）、提取关键错误，并依次查询 build-error-quickfix 速查表和 migration-cases 案例库完成修复与重试，在项目实际 Go 版本下完成双架构兼容、专项验证和鲲鹏 920B 性能优化闭环。不负责前置环境准备、静态依赖分析或替代阶段 4 的来源分流。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 编译验证与循环修复功能描述

本阶段循环编译、功能验证与性能比较。普通 Plan 9 迁移须满足 [候选覆盖与完成条件](../references/kunpeng-920b-performance.md#普通-plan-9-的完成条件)，不因“兼容”目标或标量已有收益而提前结束；其他部分按本次已确认目标验证。无法解决的限制返回主编排并标记未完成。编译成功只是进入运行和性能验证的条件。

**执行方式**：作为 go-kunpeng-migration 主 Skill 的阶段5 子 Skill 调用。

**前置条件**：阶段 4 完成，DevKit 扫描问题已处理，构建配置已适配。

**输入参数**：

主编排传入原始项目 `ORIGINAL_PROJECT_ROOT`、工作目录 `WORK_DIR`、新版工作副本 `PROJECT_ROOT` 和旧版快照 `BASELINE_ROOT`。本子 Skill 的 `SKILL_DIR` 为上一级 go-kunpeng-migration 目录。

在 `WORK_DIR` 内的 `PROJECT_ROOT` 完成编译、修复和产物生成。性能比较使用工作区内的旧版快照或经确认的对照。独立调用且需要生成产物或修复源码时，按 [迁移源码副本与交付](../references/migration-workspace.md) 准备工作副本。关键路径缺失时，由主编排按现有流程补齐。

---

# 使用流程

## 1. 确定编译命令

在第一次编译前，先查阅项目的 README、`Makefile`、`build.sh` 等构建脚本确定正确的编译命令和编译目标，不要盲目猜测。脚本中选择 SDK、容器镜像或依赖整理的步骤也须遵守项目版本锁定，不因包装脚本存在而忽略。

### 项目版本与决策约束

先读取阶段 1 的 `PROJECT_GO`、完整版本/发行方及阶段 3 决策。所有编译、`go tool asm`、`vet`、测试和依赖整理使用该实际工具链，并设置 `GOTOOLCHAIN=local` 防止自动切换；构建系统内注册的 Go SDK 也必须一致。核对运行前后的 `go`/`toolchain` 声明和实际 `go version`，不能为 SVE、Loader 或模板升级/降级项目 Go。版本细节按需读取 [Go 版本与能力边界](../references/go-version-capabilities.md)。

只验证项目实际使用版本；用户/项目明确声明额外版本时才扩展，不强制 Go 1.20–1.26 全版本矩阵。旧 Go 1.16 的代码、构建标签和测试命令应采用该版本支持的形式，例如不能强行使用新版本 fuzz 子命令；可用普通随机/差分测试完成对应验证。

已有阶段 3 授权命中时直接执行并留痕；新 WORD 范围、依赖切换、工具安装或其他策略选择汇总为增量待确认项，返回主编排的阶段 3，暂停依赖该决策的工作，其余独立验证继续。本阶段不直接向用户提问，不把“允许迁移”解释成允许 WORD 或变更 Go。

### 普通 Plan 9 规则与组合候选

读取阶段 4 的 `corpus_ids`、块 ID、参数绑定、条件依据和模型补写记录，按 [映射语料接入说明](../source-migration-scan/references/plan9-corpus-integration.md) 定位对应条件。用项目实际工具链验证组合后的完整函数、所有出口及 amd64 构建隔离，补充跨块 flags、寄存器别名、访存边界和调用/runtime 检查。LZ77 等有状态函数还需核对返回偏移、token、表与直方图以及分块续跑。精确差分应选择使用相同算法的对照，允许算法差异的参考用于压缩解压往返和性能比较。

在 `$WORK_DIR/reports/fix_history.txt` 按同一文件及函数或代码块追加普通 Plan 9 每轮修复或调优的改动前后、原因、实际优化点、采用或撤销状态及验证证据，字段沿用阶段 4。同时登记验证中新发现的语料或模板命中及应用后的模型改进，并关联对应 ID。未运行的检查或未测量的收益分别标注“待验证”或“待测”。

所有验证代码、驱动、缓存和原始产物放在项目外工作目录。语料分类、片段可汇编和历史模板证据分别记录，完整函数通过相应运行验证后再更新本次验证状态。涉及逻辑重写返回阶段 4，新增 WORD 等决策返回阶段 3。Native 继续执行专用生成链及黑盒验证。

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

```
ATTEMPT = 1

while true:

    ┌─────────────────────────────────────────┐
    │  执行编译，输出重定向到日志              │
    └─────────────────────────────────────────┘

    LOG_FILE = $WORK_DIR/logs/build_${ATTEMPT}.log
    执行 $COMPILE_CMD 并 tee 到 $LOG_FILE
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
        → 跳到 2.1 节，汇总缺口返回主编排阶段 3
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

    记录修复操作到 $WORK_DIR/reports/fix_history.txt

    ATTEMPT += 1
```

---

## 2.1. 代码仓权限问题处理（返回阶段 3）

> **硬性约束**：遇到代码仓无权限访问时，**严禁在服务器其他目录查找相关代码仓**，登记缺失信息，由主编排阶段 3 统一获取用户提供的代码仓路径或其他决策。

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

### 2.1.2. 增量待确认项

检测到权限问题后停止该项自动修复，将仓库、错误证据和以下选项交主编排阶段 3；本阶段不直接调用提问工具。已有明确路径和授权时先复用，不重复询问：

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

```bash
ATTEMPT=1  # 每次循环递增

LOG_FILE="$WORK_DIR/logs/build_${ATTEMPT}.log"
mkdir -p $WORK_DIR/logs

echo "=== 第 ${ATTEMPT} 次编译 [$(date)] ===" | tee -a $WORK_DIR/reports/fix_history.txt

cd $PROJECT_ROOT

# 执行编译（go mod 原生编译示例）
GOTOOLCHAIN=local CGO_ENABLED=1 GOOS=linux GOARCH=arm64 "$PROJECT_GO" build -o bin/app ./cmd/app \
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

涉及 Native 生成链（JIT/SL）时，先按 [Native 迁移参考](../source-migration-scan/references/native-loader-migration.md) §5 通过工具记录、构建结果及黑盒测试验证实际 Loader/静态调用路径与目标平台行为，不分析生成代码具体逻辑。当前 CPU 支持 SVE 时，后续同时保留并验证 NEON/SVE 两条路线；核对 NEON 保底及“对应 SVE 产物已生成且运行 CPU 支持全部所需特性才选择 SVE”的分发配置，并确认 x86 逻辑未改。将实际重新生成、集成和验证证据及未执行项写入 `fix_history.txt` / `source_changes.txt`；编译成功不能证明性能无劣化。下方 §7.1 验证普通 Plan9（含其纯 Go 对照/候选），不把工具生成的静态 Native 当作手写汇编；§7.2 的黑盒性能比较及 §7.3 通用收尾仍执行，Native 不适用普通 Plan9 的模板/WORD/反汇编流程。

### 7.1 Go 汇编专项验证（条件执行）

先读取 `$WORK_DIR/reports/source_changes.txt` 的阶段 4 改造记录及 `$WORK_DIR/reports/fix_history.txt` 的后续记录，并核对实际源码。涉及 Go 汇编迁移（含纯 Go 替代）时，执行阶段 4 记录的验证计划和下列检查；原子、向量、syscall 等专项依据或验证要求缺失时，返回 [阶段 4 源码适配](../source-migration-scan/SKILL.md) 的 4.2.2 补充技术核查与记录，不跳过适用验证。

- 使用项目锁定工具链按项目命令完成 linux/amd64 与 linux/arm64 构建，核对文件选择、声明/实现、旧版本构建标签；适用时执行目标平台 `go vet` 的 asmdecl 检查。交叉编译测试二进制不等于执行测试。
- 在可用的鲲鹏目标机执行单元/差分、边界输入与 amd64 回归测试；原子增加内存序审查与并发压力测试，向量增加尾部和 CPU 回退验证，syscall 增加错误/中断/结构体/runtime 边界验证。
- 普通 Plan9 核对阶段 4 的模板 ID/版本与前提、Go ABI/栈/寄存器、生成输入和命令；模板历史通过不代替当前项目验证。复杂算法、非叶子函数和有栈帧函数同样适用，增加相应调用、GC/栈增长等检查，不直接排除。
- 使用 WORD 的普通 Plan9 必须对应阶段 3 的有效授权，保留原指令、编码工具与版本、生成输入及编码核对结果；检查分支/重定位、CPU 分发和边界输入。新发现的未授权 WORD 需求先返回阶段 3，不手填猜测编码、不升级 Go 绕过。此检查不用于 Sonic Native 生成物。
- 本次范围内普通 Plan 9 函数及其他已确认的性能关键路径按 §7.2 比较。`-race` 仅作补充，不能保证覆盖全部手写汇编访问。
- 分别记录双架构构建、目标机运行、专项验证、性能结果与日志到 `$WORK_DIR/reports/fix_history.txt`，供阶段 6 总结。缺少目标机或未执行的测试标记“待验证”，不得用“交叉编译通过”宣称迁移已完全验证；测试失败则修复后重新构建/验证，无法解决时记录人工介入。

### 7.2 鲲鹏 920B 性能比较与迭代

按 [920B 性能优化参考](../references/kunpeng-920b-performance.md) 核实阶段 3 登记的基线及对照来源。缺少可比项目用例时，在 `WORK_DIR` 的隔离测试目录准备同一用例。

1. 候选通过单元、差分、边界和适用专项测试后，再用锁定的 Go 准备测试二进制。在本次迁移服务器原生运行 arm64，用同一负载串行、交错采集基线及候选。正式采样与同机编译、修复验证及压测分时执行。
2. 普通 Plan 9 核对阶段 4 的逐函数评估及全部登记候选；可行但尚未实现/测量的候选返回阶段 4 继续，不从比较范围删除。正式比较每版至少 10 次独立采样，固定版本 benchstat、默认显著性水平 0.05。按统一选型规则比较最佳已验证 arm64 标量与向量候选，复验含分派的最终函数入口及适用的端到端场景。Native 按原流程基于当前 CPU 生成与分派，使用既有配置、日志和黑盒测试验证。
3. 归档 `$WORK_DIR/reports/performance/` 的原始样本与 `benchstat` 分析，在 `fix_history.txt` 按同一函数及候选续写状态、实际选路、前后数值、耗时下降、统计结论、是否满足强制采用条件及采用/未采用依据。向量化增益与迁移总收益分别记录；没有原版 arm64 时可比较本次标量与向量，不能冒充原版收益。无法建立可信迁移前对照时只报新版绝对值及已有可信候选对照，并更新阶段 3 告知。模板及 WORD 细节关联 `source_changes.txt`。
4. 首版向量无收益时定位瓶颈，返回阶段 4 的工作副本作有依据的调整，再验证正确性与性能。连续两轮无稳定收益只能结束该调优方向，不能豁免其他未测的可行路线。既有 WORD 授权直接复用，新范围或真实取舍返回阶段 3。缺少目标机、授权或资源时保留最佳已验证实现和未完成项，只能阶段性报告。

### 7.3 通用收尾

编译成功后还需向用户提示：

- **x86 双架构验证**：汇总已执行的 amd64 构建与运行回归，未执行的目标机测试标“待验证”并说明条件；不在已完成后重复要求用户验证。x86 路径和性能关键基线保持，实际发现回归须处理。
- **产物架构确认**：确认编译产物为 aarch64 架构——`file bin/app` 应输出 `ELF 64-bit LSB executable, ARM aarch64`。

```bash
# 确认产物架构
file $PROJECT_ROOT/bin/<产物名>
# 期望输出：ELF 64-bit LSB executable, ARM aarch64
```

---

## 8. 快速检查清单

正常完成须满足 [普通 Plan 9 完成条件](../references/kunpeng-920b-performance.md#普通-plan-9-的完成条件)，并逐项核对下表。仅记录缺口不代表通过；可行候选未测或适用验证未完成时交阶段 6 生成阶段性报告。

- [ ] 已确定正确的编译命令（含 GOOS=linux GOARCH=arm64 或等效参数）
- [ ] 第 1 次编译已执行，日志已保存到 `$WORK_DIR/logs/build_1.log`
- [ ] 若失败，已提取并分析关键错误信息
- [ ] 遇到代码仓权限问题时，已复用授权路径或返回阶段 3 获取决策（未在服务器其他目录查找代码仓）
- [ ] 已查询速查表 / migration-cases 案例库匹配已知问题（两级查询）
- [ ] 每次修复均已记录到 `fix_history.txt`
- [ ] 实际发生 Native 变更时，已在既有记录中保留原 JIT/SL 模式、NEON/按需 SVE 改造、重新生成、集成与分发验证证据
- [ ] 最终编译成功（退出码 0，无 `error:` 行）
- [ ] 产物架构已确认为 aarch64（`file` 命令验证）
- [ ] 已记录 x86 构建/运行验证结果，未执行项明确标记待验证
- [ ] 项目 Go 版本、发行方与声明未变；只执行实际要求的版本范围
- [ ] 已记录普通 Plan9 模板/WORD 授权及验证证据，未越入 Native 生成链
- [ ] 每个范围内普通 Plan 9 函数已评估算法与向量化；登记的可行候选已验证并测量，或有具体不适用依据
- [ ] 满足强制采用条件的优化已接入；关键负载回退已处理或真实冲突已由阶段 3 明确决策；最终入口已复验
- [ ] 已完成适用性能比较/迭代及双架构运行/专项检查，未将交叉编译或标量收益等同于迁移完全验证；剩余缺口明确标记为未完成
- [ ] 已记录阶段 5 结束时间戳到 timeline.log
