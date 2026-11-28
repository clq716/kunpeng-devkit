---
name: environment-prepare
description: Go 鲲鹏迁移的环境准备子 Skill。作为 go-kunpeng-migration 阶段 1 被调用，或当用户需要检测鲲鹏目标环境的 Go 工具链、CGO 的 C 编译器（GCC）和构建工具（go mod/Bazel/Make/Blade）时使用。仅负责环境检测与准备，不负责源码兼容性改造和编译验证。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 功能描述

本阶段用于检测鲲鹏目标环境的 Go 工具链、CGO 的 C 编译器和构建工具，对不满足要求的项自动修复（安装/升级），准备编译环境，确保项目在鲲鹏上具备编译条件。

**执行方式**：
- 作为 go-kunpeng-migration 主 Skill 的阶段 1 子 Skill 调用，由主编排以子 agent 模式拉起执行（调用方式见主 SKILL 文末「调起约定与跨助手适配」）。当用户需要单独执行环境检测、检查 Go/构建工具版本兼容性、准备鲲鹏编译环境时也可直接调用本子 Skill。

**子 agent 边界**：
- 子 agent **不向用户提问**，检测到的版本不一致项按「子 agent 待确认项输出契约」写入 `$WORK_DIR/reports/stage_1_pending_items.md`，由主编排在阶段 3 统一提问。

**输入参数**：

路径沿用[主 Skill 的工作目录约定](../SKILL.md#工作目录约定)。`SOURCE_ROOT` 是只读原始源码，`WORK_DIR` 是外部工作目录，`PROJECT_ROOT="$WORK_DIR/source"` 是迁移副本，`SKILL_DIR` 是本子 Skill 的上一级目录。主编排传入这些路径。独立调用且尚无副本时，先按同一约定初始化工作目录和副本。

在工作目录中执行工具、下载和探测。项目文件检查使用迁移副本，编译能力探测使用工作目录中独立的小样例。

# 使用流程

## 0. 读取环境部署 Manifest（最高优先级）

> 在执行任何环境检测**之前**，先检查公共路径的 manifest 是否存在。
> Manifest 由 `env_provision.sh --install` 写入，记录每个工具的绝对路径和版本。

```bash
MANIFEST="/opt/kunpeng-migration/manifest.json"
if [[ -f "$MANIFEST" ]]; then
    echo "=== 环境部署 Manifest ==="
    cat "$MANIFEST"
else
    echo "Manifest 不存在（首次运行或未部署过）"
fi
```

**Manifest 存在时**：后续步骤**优先从 manifest 路径读取工具**（如 `go_cpg`、`devkit`、`encoder`），跳过系统搜索。Manifest 中已有的工具视为"已就绪"，不再重复检测版本。

**Manifest 中缺失的工具或 Manifest 不存在时**：

在阶段 1 先以**检查模式**运行 `env_provision.sh`（不带 `--install`），汇总当前环境缺失项：

```bash
bash "$SKILL_DIR/scripts/env_provision.sh" \
    --project-root "$PROJECT_ROOT" \
    --install-root /opt/kunpeng-migration
```

- 将脚本报告的缺失项（如 Go 1.27.3 CPG 提取器、DevKit CLI、benchstat、或项目含 Sonic Native 时所需构建的定制 LLVM19 与 `asm2arm_tool`）写入 `$WORK_DIR/reports/stage_1_pending_items.md`（`env_provision_missing`），**不在阶段 1 直接执行下载或耗时构建**，由主编排在阶段 3 经用户确认后执行 `--install`。

**写入待确认项的格式**（供阶段 3 统一提问）：

```yaml
- id: env_provision_missing
  category: 环境检测
  question: "迁移工具与环境依赖尚未在公共路径 /opt/kunpeng-migration/ 就绪（缺失：{缺失项列表}）。是否由 Skill 自动下载安装？（若项目含 Sonic Native，首次构建定制 LLVM 与转换工具约需 30-60 分钟）"
  options:
    - id: install
      label: "自动下载安装（推荐）"
      description: "自动补齐缺失的迁移工具并写入公共路径，后续同机项目可直接复用"
    - id: manual
      label: "我手动安装后重新运行预检"
      description: "暂停安装，由您自行就位工具路径后再继续"
    - id: skip
      label: "跳过缺失项继续（仅限非必需工具）"
      description: "继续流程，但依赖缺失工具的步骤将按降级或待验证处理"
```

**多项目复用**：manifest 和已安装工具在 `/opt/kunpeng-migration/` 下跨项目共享。同机器第二个项目的阶段 1 直接读取 manifest，已有工具全部跳过（秒级完成），只有项目特有依赖才触发下载。

## 1. 收集系统环境信息

> **Manifest 优先**：若 `/opt/kunpeng-migration/manifest.json` 已记录工具（`go`/`devkit`/`encoder`/`gcc`/`objdump`）路径与版本，直接使用并跳过对应重复探测。

在 **鲲鹏目标环境** 执行以下命令，收集基线信息（manifest 未覆盖的项目）：

```bash
# 获取 Go 版本
go version

# 获取 Go 环境信息（GOOS/GOARCH/GOROOT/GOPATH）
go env GOOS GOARCH GOROOT GOPATH GOMODCACHE

# 获取 gcc 版本（CGO 需要）
gcc --version

# 获取 glibc 版本
ldd --version

# 获取内核版本
uname -r

# 获取操作系统发行版信息
cat /etc/os-release

# 确认 CPU 架构
uname -m
```

记录鲲鹏目标环境的 Go 版本、GOARCH、gcc 版本、glibc 版本、内核版本和操作系统版本。确认 `uname -m` 输出为 `aarch64`（鲲鹏环境）。

```bash
# 探测 DevKit CLI：manifest 已有则直接使用，未有时才搜索
DEVKIT_MANIFEST=$(python3 -c "
import json
try:
    m=json.load(open('/opt/kunpeng-migration/manifest.json'))
    print(m.get('devkit',''))
except Exception: print('')" 2>/dev/null)
if [[ -n "$DEVKIT_MANIFEST" && -x "$DEVKIT_MANIFEST" ]]; then
    echo "DevKit（来自 manifest）: $DEVKIT_MANIFEST"
else
    which devkit 2>/dev/null || find /opt /usr/local -name "devkit" -maxdepth 8 -type f 2>/dev/null | head -3
fi
```

记录 DevKit CLI 是否可用及路径。**Manifest 中已有的工具视为已就绪，不重复生成待确认项**。仅缺失项按第 0 节或对应章节写入待确认项。

**离线预检（目标环境为弱网/离线时必须）**：本阶段确认的环境信息（Go 版本、DevKit 可用性、磁盘）与阶段 2 依赖分析报告共同构成 [离线依赖预检清单](../references/offline-dependencies.md) 的输入；需要在有网环境预下载的资产（Go 工具链 tarball、DevKit 包、benchstat、项目模块缓存）在该清单中逐项核对，缺失项写入待确认项（`env_` 前缀），不得在迁移执行中途临机联网下载。

### 1.1 检查磁盘可用空间

在 **鲲鹏目标环境** 检查项目根目录所在分区的可用磁盘空间。迁移过程涉及 Go 模块下载、CGO 依赖编译、构建工具下载、编译产物和编译日志写入，空间不足会导致中途失败。所需空间与项目代码规模相关，需先统计代码大小再动态估算阈值。

```bash
# 统计项目代码文件大小（排除 .git、构建产物、vendor 等），单位 MB
du -sm --exclude=.git --exclude=.svn --exclude=.hg --exclude=.idea --exclude=.vscode --exclude=.vs --exclude=.zcode --exclude=.opencode --exclude=.claude --exclude=.cursor --exclude=.codex --exclude=.continue --exclude=.codeium --exclude=.tabnine --exclude=.windsurf --exclude=.trae --exclude=.cline --exclude=.copilot --exclude=.roo --exclude=.augment --exclude=.agent --exclude=.gemini --exclude=.agents --exclude=.aider --exclude=node_modules --exclude=.venv --exclude=venv --exclude=__pycache__ --exclude=.cache --exclude=.gradle --exclude=.tox --exclude=.pytest_cache --exclude=.mypy_cache --exclude=.devcontainer --exclude=build --exclude=out --exclude=vendor $PROJECT_ROOT | awk '{print $1}'

# 检查项目根目录所在分区可用空间
df -h "$WORK_DIR"
```

**空间阈值估算规则**：

| 组成 | 估算 | 说明 |
|------|------|------|
| Go 模块缓存与编译产物 | 代码大小 × 2 | Go 编译产物和模块缓存 |
| CGO 依赖源码下载与编译 | 代码大小 × 2 | C 库源码签出与临时编译 |
| DevKit 扫描产物、编译日志等 | 代码大小 × 1 | 扫描报告、多轮编译日志 |
| **合计建议可用空间** | **代码大小 × 5**（最低 1 GB） | |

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

如果检测到多个构建系统，按以下默认顺序裁决主构建系统：

1. 存在 `.bazelversion`，或 `WORKSPACE`/`MODULE.bazel` 存在且 `BUILD`/`BUILD.bazel` 含 `go_` 规则 → **Bazel 为主**，`go.mod` 记为依赖清单
2. 否则存在 `go.mod` → go mod 为主
3. 否则存在含 `go build` 的 `Makefile`/`makefile`/`*.mk` → Make 为主
4. 否则 `BLADE_ROOT` 且含 `go_library`/`go_binary` 的 `BUILD` → Blade 为主

结论按"**主构建系统 + 封装层**"二元写入报告（表五）：主系统决定阶段 5 的编译分支；封装层（常见为 Makefile）须顺带提取构建目标名与关键参数（`-ldflags`/`-tags`/GOOS/GOARCH 设置）写入报告，供阶段 5 直接消费。`go.mod` 与 Bazel 强信号并存且无法从标志文件判定实际编译入口时，写待确认项询问用户"项目实际以哪个构建系统编译？"（选项：Bazel / go mod / 其他）。阶段 2 从本报告读取构建系统结论，不再重复检测。

## 3. 检查 Go 工具链版本和可用性

> **Manifest 优先**：manifest 已记录 `encoder`（llvm-mc/clang）和 `objdump` 路径时直接使用，跳过对应系统搜索。

```bash
# 从 manifest 读取编码器和 objdump 路径（若存在）
ENCODER_MANIFEST=$(python3 -c "
import json
try:
    m=json.load(open('/opt/kunpeng-migration/manifest.json'))
    print(m.get('encoder',''))
except Exception: print('')" 2>/dev/null)
OBJDUMP_MANIFEST=$(python3 -c "
import json
try:
    m=json.load(open('/opt/kunpeng-migration/manifest.json'))
    print(m.get('objdump',''))
except Exception: print('')" 2>/dev/null)

# Manifest 已有 → 直接使用；缺失 → 系统搜索
if [[ -n "$ENCODER_MANIFEST" && -x "$ENCODER_MANIFEST" ]]; then
    echo "编码器（来自 manifest）: $ENCODER_MANIFEST"
else
    llvm-mc --version 2>/dev/null || clang --version 2>/dev/null || echo "llvm-mc / clang 未安装"
fi
if [[ -n "$OBJDUMP_MANIFEST" && -x "$OBJDUMP_MANIFEST" ]]; then
    echo "objdump（来自 manifest）: $OBJDUMP_MANIFEST"
else
    objdump --version 2>/dev/null | head -1
fi
grep -oE '\bsve2?\b' /proc/cpuinfo | sort -u
```

在环境报告保留项目 Go 可执行路径、版本和有效汇编参数，记录可用的 LLVM MC 或 Clang 和反汇编工具路径。同时登记目标环境的 SVE/SVE2 特性证据和可用的实测主机。具体 SVE 形式由阶段 4 用项目汇编器探测。

### 3.1 确定项目所需的 Go 版本

在项目中搜索 Go 版本约束：

```bash
# 读取 go.mod 中的 go 指令（Go 最低版本要求）与 toolchain 指令（Go 1.21+，精确版本）
head -5 $PROJECT_ROOT/go.mod | grep "^go "
grep "^toolchain " $PROJECT_ROOT/go.mod 2>/dev/null

# 搜索 go.sum 中是否有版本约束信息
# 搜索 CI/CD 配置中的 Go 版本
grep -r "go-version\|golang:" --include="*.yml" --include="*.yaml" --include="Dockerfile" --include="Makefile" $PROJECT_ROOT 2>/dev/null
```

版本确定优先级：
1. `go.mod` 中 `toolchain` 指令指定的版本（Go 1.21+，精确版本，最高优先级）
2. `go.mod` 中 `go` 指令指定的版本（最低版本要求）
3. CI/CD 配置中使用的 Go 版本
4. `.go-version` 文件（如使用 goenv 等版本管理工具）
5. 如果以上均未找到，使用系统当前安装的 Go 版本

**版本匹配规则**：已安装版本 ≥ 所需版本即为"匹配"（语义化版本逐段比较：先次版本号后补丁号，1.21 > 1.19.10）。`toolchain` 指令要求精确版本，≥ 判不匹配。

**多版本共存规则**：目标环境存在多个已安装 Go 版本时（枚举 PATH 上的 `go` 与常见安装位置 `/usr/local/go`、`/opt/go-*`；非标准目录不探测），自动选 ≥ 所需版本的**最高者**作为迁移工具链，报告表二记录所选版本与路径，**不生成待确认项**。仅当不存在任何 ≥ 所需的版本时，按 §3.4 处理（GOTOOLCHAIN 自动切换优先；仍不可用时才生成待确认项）。

### 3.2 检查系统 Go 版本

在 **鲲鹏目标环境** 上：

```bash
go version
```

如果 Go 未安装，输出类似 `go: command not found`，需要安装。

### 3.3 确认交叉编译能力

Go 原生支持交叉编译。检查当前环境是否支持 arm64 编译：

```bash
# 在 x86 环境上检查 Go 编译器是否支持 arm64
PROBE_DIR="$(mktemp -d "$WORK_DIR/go-toolchain-probe.XXXXXX")" || exit 1
printf 'package probe\n' > "$PROBE_DIR/probe.go"
(
  cd -- "$PROBE_DIR" || exit 1
  GOTOOLCHAIN=local GOOS=linux GOARCH=arm64 go tool compile -o probe.o probe.go
)

# 在 ARM 环境上确认原生编译
go env GOARCH  # 应输出 arm64
```

> **CGO 注意**：纯 Go 代码可直接交叉编译（`GOOS=linux GOARCH=arm64 go build`）。但如果项目使用 CGO（`import "C"`），交叉编译需要 C 交叉编译器（如 `aarch64-linux-gnu-gcc`），且需设置 `CGO_ENABLED=1 CC=aarch64-linux-gnu-gcc`。在 ARM 环境原生编译则无需交叉编译器。

### 3.4 版本不一致时的处理（GOTOOLCHAIN 优先）

已安装版本低于所需版本时，按以下顺序处理：

1. 系统 Go ≥ 1.21 且网络/代理可达时，优先用 GOTOOLCHAIN 自动切换：

   ```bash
   GOTOOLCHAIN=go1.21.5 go version   # 自动下载并切换，输出 go1.21.5
   ```

   切换成功即在报告表四记录"已就绪"，安装方式填"GOTOOLCHAIN 自动切换（goX.Y.Z）"，**不生成待确认项**；表二"生效工具链"填实际版本，后续阶段的 Go 命令按报告带上 `GOTOOLCHAIN=<版本>` 前缀。
2. 系统 Go < 1.21（无该机制）、离线环境或自动切换失败时，回退写入待确认项（安装项目指定版本 / 使用已安装版本 / 中止），安装方式见 [build-tools-reference.md](references/build-tools-reference.md)。
3. §3.3 探针固定用 `GOTOOLCHAIN=local`，探测基础安装的实际能力，不受自动切换干扰。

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
go version  # 已在步骤 3 检查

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

### 6.2 检查系统 Bazel 版本并安装

如果 Bazel 未安装或版本不匹配，将其作为 `env_bazel_version` 待确认项写入 `$WORK_DIR/reports/stage_1_pending_items.md`，交由阶段 3 用户确认处置方案（安装指定版本 / 使用已安装版本 / 中止）。**阶段 1 子 agent 不直接执行 `sudo` 或覆盖系统路径的 Bazel 安装。**

阶段 3 用户确认安装匹配版本后，从 [build-tools-reference.md](references/build-tools-reference.md) 选取对应版本链接（优先内部定制版，其次官方链接）执行安装：

```bash
BAZEL_VERSION="<项目所需版本>"
DOWNLOAD_URL="<从 references/build-tools-reference.md 选取链接>"
BAZEL_DOWNLOAD="$WORK_DIR/downloads/bazel-${BAZEL_VERSION}"
wget "$DOWNLOAD_URL" -O "$BAZEL_DOWNLOAD"
chmod +x "$BAZEL_DOWNLOAD"
sudo mv "$BAZEL_DOWNLOAD" "/usr/local/bin/bazel-${BAZEL_VERSION}"
sudo ln -sf /usr/local/bin/bazel-${BAZEL_VERSION} /usr/local/bin/bazel
# 验证
bazel --version
```

## 7 处理 Blade 构建系统（特殊情况）

如果项目使用 Blade 作为构建系统，需要检查 Blade 版本是否支持鲲鹏架构。

```bash
# 搜索 blade zip 包
find $PROJECT_ROOT -name "blade*.zip" -o -name "blade-*.zip"

# 检查 blade 版本
blade --version 2>/dev/null
```

Blade 2.0 起支持鲲鹏和 Python3，Go 目标建议升级到 **3.0+**；若项目当前版本低于 2.0、跨度过大时，可先升级到 Blade 2.0 过渡，再按需升级到 3.0。需要升级时写入待确认项由阶段 3 确认，下载链接见 [build-tools-reference.md](references/build-tools-reference.md)。

## 8 生成环境检测与修复报告

完成以上所有检查和修复后，生成汇总报告。

**报告模板**

见 [environment-check-report-template.md](assets/environment-check-report-template.md)。

将此报告保存到工作目录中，文件名为 `$WORK_DIR/reports/environment_check_report.md`。

---

## 输出要求（硬性约束）

1. **必须**将环境检测报告写入文件 `$WORK_DIR/reports/environment_check_report.md`
2. **必须**将待确认项写入文件 `$WORK_DIR/reports/stage_1_pending_items.md`（格式见下方）
3. 即使无待确认项，也必须写入空清单并标注"无待确认项"
4. **严禁**向用户提问（你没有向用户提问的权限，需用户决策的项一律写入待确认项文件，由主编排在阶段 3 统一提问）
5. **严禁**修改项目源码或构建配置（你只做检测和报告）
6. 完成后，在你的最终回复中输出：
   - 环境检测结论（是否具备编译条件）
   - 识别到的构建系统类型
   - Go 版本及是否支持 arm64 交叉编译
   - 是否使用 CGO 及 C 编译器状态
   - 待确认项数量
   - 报告文件路径

## 待确认项格式

见 [pending-items-template.md](assets/pending-items-template.md)。

现在开始执行阶段 1 环境检测。
