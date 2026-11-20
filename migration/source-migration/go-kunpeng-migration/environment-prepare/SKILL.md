---
name: environment-prepare
description: Go 鲲鹏迁移的环境准备子 Skill。作为 go-kunpeng-migration 阶段 1 被调用，或当用户需要检测鲲鹏目标环境的 Go 工具链、CGO 的 C 编译器（GCC）和构建工具（go mod/Bazel/Make/Blade）时使用。仅负责环境检测与准备，不负责源码兼容性改造和编译验证。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 功能描述

本阶段用于检测鲲鹏目标环境的 Go 工具链、CGO 的 C 编译器和构建工具，记录当前执行机、项目工具链及准备缺口，供阶段 3 统一确认；本阶段不安装或升级项目工具链、不编译项目。普通 Plan 9 的静态 CFG 提取器按下文在工作目录独立准备。保留模块版本声明，按下方选择规则复用本机 Go，包含 Go 1.16 等旧项目。

**执行方式**：
- 作为 go-kunpeng-migration 主 Skill 的阶段 1 子 Skill 调用，由主编排以子 agent 模式拉起执行（调用方式见主 SKILL 文末「调起约定与跨助手适配」）。当用户需要单独执行环境检测、检查 Go/构建工具版本兼容性、准备鲲鹏编译环境时也可直接调用本子 Skill。

**子 agent 边界**：
- 子 agent **不向用户提问**，实际需要用户决定的下载等缺口按「子 agent 待确认项输出契约」写入 `$WORK_DIR/reports/stage_1_pending_items.md`，由主编排通过阶段 3.1 的提问入口筛选。

**输入参数**：

本子 Skill 接收以下三个路径变量作为输入：

- `<项目绝对路径>` -> `PROJECT_ROOT`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（go-kunpeng-migration skill 目录）

- `SKILL_DIR`：本 skill 自知（go-kunpeng-migration 目录 = 本子 skill 目录的上一层）。
- `PROJECT_ROOT`、`WORK_DIR`：主编排调用时由主编排传入；独立调用时优先从用户提示词取；关键参数缺失时记录待确认项，交主编排阶段 3 统一处理，不自行猜测路径。

# 使用流程

## 1. 收集系统环境信息

在本次实际执行迁移和验证的机器上收集基线信息。根据可见 CPU 型号等可信证据判断是否为鲲鹏，保留原始型号字符串，例如 `Kunpeng 920 7280Z`。“920B”是优化目标的命名约定，硬件识别只判定是否为鲲鹏，无需匹配该字样或核对具体 SKU。虚拟机等环境未暴露足够的身份信息时，鲲鹏身份记“未知”。

涉及 OpenCode 的普通 Plan 9 迁移，主会话先按[运行上下文和阶段签收](../references/plan9-parallel-migration.md#运行上下文和阶段签收)在目标机采集模型与实际指令集。环境报告引用同一记录，列出 ASIMD、SVE、候选所需扩展与未知项，并记录机名、内核、NUMA 及可用 CPU。其他路线继续依据目标机环境记录。

```bash
# 获取实际 Go 路径和版本；避免新工具链自动下载/切换
command -v go
GOTOOLCHAIN=local go version

# 获取 Go 环境信息（GOOS/GOARCH/GOROOT/GOPATH）
GOTOOLCHAIN=local go env GOOS GOARCH GOROOT GOPATH GOMODCACHE

# 获取 gcc 版本（CGO 需要）
gcc --version

# 获取 glibc 版本
ldd --version

# 获取内核版本
uname -r

# 获取操作系统发行版信息
cat /etc/os-release

# 确认当前执行机及 CPU 特性；工具不存在时记录缺口
uname -m
lscpu
cat /proc/cpuinfo
```

上述 PATH 中的 Go 是环境线索，项目构建使用步骤 3 选定的绝对路径。记录上述输出与来源，并区分发行方/定制补丁、Go 版本号和真实可执行文件路径；发行方无法从版本字符串确认时记录“未知”，不假定为官方发行版。`aarch64` 只证明架构。阶段 4/5 按实际运行环境核实所需特性和适用的 SVE 向量长度。Linux arm64 运行时分派可复用项目的 [HWCAP 特性检测](https://docs.kernel.org/arch/arm64/elf_hwcaps.html)。Native 路线以目标机的实测能力和项目实际生成规则安排 ISA 变体。交叉构建时分别记录运行生成器的构建机和运行产物的目标机。阶段 4 对已发现的 SVE 候选实际尝试生成；目标机证据或生成手段缺失时，登记对应缺口并保留候选。

### 1.1 检查磁盘可用空间

在本次迁移环境检查 `WORK_DIR` 所在分区的空间，估算源码副本、依赖、构建和性能验证产物的占用。

```bash
# 统计项目代码文件大小（排除 .git、构建产物、vendor 等），单位 MB
du -sm --exclude=.git --exclude=build --exclude=out --exclude=vendor "$PROJECT_ROOT" | awk '{print $1}'

# 检查工作目录所在分区可用空间
df -h "$WORK_DIR"
```

**空间阈值估算规则**：

| 组成 | 估算 | 说明 |
|------|------|------|
| Go 模块缓存与编译产物 | 代码大小 × 2 | Go 编译产物和模块缓存 |
| CGO 依赖源码下载与编译 | 代码大小 × 2 | C 库源码签出与临时编译 |
| DevKit 扫描产物、编译日志等 | 代码大小 × 1 | 扫描报告、多轮编译日志 |
| 源码与测量副本 | 计划保留的输入大小 × 同时保留的副本数量 | 包含 vendor、必要构建输入和可写依赖副本 |
| **合计建议可用空间** | **代码大小 × 5 + 副本空间**（最低 1 GB） | |

**判定规则**：

- 可用空间**低于估算阈值**时，作为待确认项写入 `$WORK_DIR/reports/stage_1_pending_items.md`，由主编排在阶段 3 统一向用户提问
- 待确认项需注明：代码大小、估算所需空间、当前可用空间、不足差额，供用户判断是更改产物落盘地址还是中止
- **严禁**自行删除项目或系统文件释放空间，也**不向用户提问**，一律写入待确认项文件

## 2. 识别构建系统

扫描项目根目录，识别项目使用的构建系统。查找以下标志文件：

| 标志文件 | 构建系统 |
|----------|----------|
| `go.mod` | go mod（Go 原生） |
| `WORKSPACE`、`BUILD`、`BUILD.bazel` 且含 `go_` 规则 | Bazel（rules_go） |
| `Makefile`、`makefile`、`*.mk` 且含 `go build` | Make（封装 go build） |
| `BLADE_ROOT`、`BUILD` 且含 `go_library`/`go_binary` | Blade |

如果检测到多个构建系统，根据根目录级别的文件判断主构建系统。**Go 项目默认以 `go.mod` 为主要标志**。

## 3. 检查 Go 工具链版本和可用性

### 3.1 按模块声明选择本机 Go

在实际构建模块或工作区根目录运行只读选择器。选择器跟随有效的 `GOWORK`，默认向上查找 `go.work` 并核对全部 `use` 成员。构建命令显式切换工作区时，用 `--go-work /绝对路径/go.work` 或 `--go-work off` 复现。选择器也检查项目或工作目录上级共享的 `toolchains`、`sdk`、`sdks` 以及常见 Go 版本管理器的安装目录。非标准路径可通过项目、环境模块或已有安装记录发现；发现其他 SDK 时，用可重复的 `--candidate /绝对路径/bin/go` 或 `--sdk-dir /工具链目录` 一并检查。

```bash
mkdir -p "$WORK_DIR/reports"
go_selection=$(mktemp "$WORK_DIR/reports/.project-go.XXXXXX")
WORK_DIR="$WORK_DIR" python3 "$SKILL_DIR/environment-prepare/scripts/select_project_go.py" \
    --project-root "$PROJECT_ROOT" > "$go_selection" && mv "$go_selection" "$WORK_DIR/reports/project-go.json"
```

`selected` 时将返回的 `project_go` 绝对路径锁定为 `PROJECT_GO`，把 `requested`、`version`、`reason` 和原声明写入环境报告。阶段 3 按锁文件单独复核工具链身份和项目声明；新增可选 SDK 不触发重选。原锁失效时保留原记录，先核对并恢复；确需重新锁定时沿用本次授权并重新取得关联证据。阶段 2、4、5 直接使用该路径和 `GOTOOLCHAIN=local`。相应版本缺失时已选定的较高兼容版本也直接生效。记录发行方或定制构建要求、后续实际构建待验证项。选择规则见 [Go 版本与能力边界](../references/go-version-capabilities.md#锁定实际项目工具链)。

### 3.2 确认下载的条件

只有本机对应版本和较高兼容版本均不可用，选择器返回 `download_required` 时，才将 **是否下载项目 Go 工具链** 列为阶段 3 的确认项，附原版本声明、检查过的 SDK 及缺口。用户同意后在工作目录独立安装可读该配置的 SDK 并重新运行选择器。`check_configuration` 或输入格式错误时，将原始版本、配置路径和诊断保留为构建配置缺口。若只缺生成器、SVE 助记符或某个依赖，按各自的适配规则处理。

### 3.3 确认构建方式

只静态核对现有构建目标、平台约束和 CGO 工具链是否齐备，不以 `go build` 探测。原生编译、交叉编译以及无法确认的能力分别记录，实际编译放阶段 5。纯 Go 交叉编译使用 `GOOS=linux GOARCH=arm64`；CGO 交叉编译还需匹配的 C 编译器、sysroot 和 arm64 依赖库。

## 4. 检查 CGO 的 C 编译器（按需）

如果项目使用 CGO（检测到 `import "C"` 或 `#cgo` 指令），需要检查 C 编译器：

```bash
# 检测项目是否使用 CGO
grep -rn 'import "C"' --include="*.go" $PROJECT_ROOT | head -5
grep -rn '#cgo' --include="*.go" $PROJECT_ROOT | head -5

# 检查 C 编译器
gcc --version

# 如果需要交叉编译（在 x86 上编译 arm64），检查交叉编译器
aarch64-linux-gnu-gcc --version 2>/dev/null || echo "未安装 aarch64 交叉编译器"
```

**CGO 编译器需求矩阵**：

| 编译环境 | 编译方式 | C 编译器要求 |
|----------|----------|-------------|
| ARM 原生 | `go build`（GOARCH=arm64） | gcc（ARM 原生） |
| x86 交叉 | `GOARCH=arm64 go build`（CGO_ENABLED=1） | aarch64-linux-gnu-gcc（交叉编译器） |
| x86 交叉（纯 Go） | `GOARCH=arm64 go build`（CGO_ENABLED=0） | 无需 C 编译器 |

如果 CGO 项目缺少 C 编译器，作为待确认项写入 `$WORK_DIR/reports/stage_1_pending_items.md`。

## 5. 检查构建工具版本和可用性

在 **鲲鹏目标环境** 检查构建工具版本：

```bash
# go mod（Go 原生）
# 项目 Go 版本复用步骤 3 的实际查询结果

# Bazel
bazel --version 2>/dev/null

# Make
make --version 2>/dev/null

# Blade
blade --version 2>/dev/null
```

## 6 处理 Bazel 构建系统（特殊情况）

如果项目使用 Bazel 作为构建系统，需要检测项目依赖的 Bazel 版本与系统安装的版本是否一致，不一致时需要安装匹配版本。

### 6.1 确定项目所需的 Bazel 版本

在项目中搜索 Bazel 版本约束：

```bash
# 搜索 .bazelversion 文件
cat $PROJECT_ROOT/.bazelversion 2>/dev/null

# 搜索 WORKSPACE/MODULE.bazel 中的版本约束
grep -r "bazel_version\|minimum_bazel\|BAZEL_VERSION" $PROJECT_ROOT/WORKSPACE $PROJECT_ROOT/MODULE.bazel $PROJECT_ROOT/.bazelversion 2>/dev/null

# 搜索 .bazelrc 中的版本相关配置
grep -r "bazel_version" $PROJECT_ROOT/.bazelrc 2>/dev/null
```

### 6.2 检查系统 Bazel 版本并登记准备项

Bazel 未安装或版本不匹配时，记录项目要求、已有版本和候选来源，交阶段 3 统一确认；确认后才按 [工具准备参考](references/build-tools-reference.md) 准备。同步核对 rules_go 的 Go 工具链选择，不能因更新 Bazel/rules_go 隐式替换项目 Go。

## 7 处理 Blade 构建系统（特殊情况）

如果项目使用 Blade 作为构建系统，需要检查 Blade 版本是否支持鲲鹏架构。

```bash
# 搜索 blade zip 包
find $PROJECT_ROOT -name "blade*.zip" -o -name "blade-*.zip"

# 检查 blade 版本
blade --version 2>/dev/null
```

依据项目使用的 Blade 版本和构建规则核对 arm64 支持；存在缺口时记录兼容版本/配置候选及对项目 Go 选择的影响，交阶段 3 确认，不在本阶段升级。下载信息按需读取 [工具准备参考](references/build-tools-reference.md)。

## 8 生成环境检测与准备报告

### 普通 Plan 9 静态分析工具

存在可能适用的普通 Go 汇编时，在执行阶段 2 的主机按 [CFG 工具准备](../references/plan9-cfg.md#阶段-1准备独立提取器) 准备独立提取器，记录可执行路径或失败原因。缺口不阻断阶段 2，项目构建仍使用原工具链。

### DevKit 扫描工具线索

为阶段 3 收集 DevKit 准备信息。检查项目已配置路径、`PATH` 或常用安装目录中的候选，记录可执行路径与已有版本信息，必要时只读执行 `--version`。缺失或路径不可用时写入阶段 1 待确认项，供主控在阶段 3 确定提供有效路径、允许工作目录内下载或缺失时按阶段性结果收尾。本阶段不下载安装或运行扫描。

完成上述检查和适用的 CFG 工具准备后生成汇总报告；安装、能力探针、编译或性能测试未执行时明确标注，不当作已验证。

**报告模板**

见 [environment-check-report-template.md](assets/environment-check-report-template.md)。

将此报告保存到工作目录中，文件名为 `$WORK_DIR/reports/environment_check_report.md`。

---

## 输出要求（硬性约束）

1. **必须**将环境检测报告写入文件 `$WORK_DIR/reports/environment_check_report.md`
2. **必须**将待确认项写入文件 `$WORK_DIR/reports/stage_1_pending_items.md`（格式见下方）
3. 即使无待确认项，也必须写入空清单并标注"无待确认项"
4. **严禁**向用户提问（你没有向用户提问的权限，需用户决策的项一律写入待确认项文件，由主编排通过阶段 3.1 的提问入口筛选）
5. **严禁**修改项目源码或构建配置（你只做检测和报告）
6. 完成后，在你的最终回复中输出：
   - 环境检测结论（是否具备编译条件）
   - 普通 Plan 9 CFG 提取器路径或准备缺口（适用时）
   - 识别到的构建系统类型
   - 项目 Go 完整版本/发行方/路径及锁定依据；构建方式与待验证项
   - 目标运行机型号、SVE 等 CPU 特性的原始证据及未知项；交叉构建时单列构建机
   - 是否使用 CGO 及 C 编译器状态
   - 待确认项数量
   - 报告文件路径

## 待确认项格式

见 [pending-items-template.md](assets/pending-items-template.md)。

现在开始执行阶段 1 环境检测。
