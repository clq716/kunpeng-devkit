---
name: go-kunpeng-migration
description: Go 项目 x86→鲲鹏（aarch64）源码迁移主控 Skill。当用户需要将 Go 项目适配到鲲鹏平台，或实现 x86 与鲲鹏双架构兼容构建和运行时使用。支持 go mod、Bazel、Make、Blade 等构建系统，负责环境检测、依赖分析（含 CGO 依赖）、源码迁移扫描（Go 汇编/CGO/build tags/平台特定代码）、编译验证及问题迭代。不用于非 Go 项目或非鲲鹏平台迁移。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Go 项目 Kunpeng 迁移主控 Skill

## 核心原则

- **双架构兼容**：所有修改必须使项目**同时**支持 x86（amd64）和 鲲鹏架构（arm64）编译。通过 Go build tags（`//go:build arm64` / `//go:build amd64`）或构建系统约束（Bazel `select()` / Make `ifeq`）区隔，**不破坏原有 x86 能力**
- **最小侵入**：优先修改构建配置而非源码；纯 Go 代码原生跨平台，通常无需修改；源码修改必须有 build tags 保护
- **CGO 重点关注**：Go 代码本身跨平台，但 CGO（`import "C"`）调用的 C 库和 C 代码是迁移核心痛点——需确保 C 依赖有 ARM 版本、C 代码有架构隔离
- **Go Plan 9 汇编迁移**：存在手写 Plan 9 汇编时，以目标机性能优先为原则，按阶段 3 确认的范围在阶段 4 通过 CPG 与三库（原子库 / 算子库 / 算子优化库）生成 SVE/NEON 候选、在阶段 5 完成功能差分与同入口实测择优；三库未覆盖的内核保持纯 Go 或既有实现并登记 backlog，不在库外手写（详见[算子工作流](references/plan9-operator-workflow.md)）
- **特殊汇编来源分流**：Sonic Native 生成物统一归属阶段 4 `asm2arm_tool`；avo 生成源在阶段 3 确认路线（avo 再生成 / 算子匹配），各按对应参考处理，不与手写 Plan 9 混用
- **原始源码只读，补丁交付**：六个阶段及委托任务均不得修改 `SOURCE_ROOT` 的源码、配置或 Git 状态，所有修改、生成、编译、验证及临时产物均在 `WORK_DIR` 内完成；阶段 6 校验原始源码后交付补丁，详见[原始源码隔离与补丁交付](references/migration-workspace.md)
- **排除非源码目录**：扫描、统计与副本复制统一按 `scripts/migration_workspace.py` 的 `EXCLUDED_DIRS` 排除版本库元数据、IDE/AI 助手配置与依赖缓存（`vendor`/`testdata`/`.gitmodules`/`.github` 保留，详见[原始源码隔离与补丁交付](references/migration-workspace.md)）
- **子 agent 边界**：阶段 1、2 以子 agent 模式执行，子 agent **不直接向用户提问**，所有需用户决策的项按契约写入中间文件，由主编排在阶段 3 统一提问；阶段 3–6 由主编排直接执行（仅独立 C/C++ 限域委托或阶段 4 多内核候选准备按对应参考派发子 agent）
- **一次性信息收集**：所有需要用户提供的信息**在阶段 3 一次性问清楚**，不在后续流程中反复打断用户

---

## 整体流程

> **阶段 1（环境检测与准备，子 agent）** → **阶段 2（依赖分析，子 agent）** → **阶段 3（汇总子 agent 待确认项，等待用户回复）** → **阶段 4（源码迁移扫描与适配，严格串行）** → **阶段 5（编译验证循环）** → **阶段 6（迁移总结报告）**

> **关键约束**：
> - 阶段 2 完成后，进入阶段 3 暂停等待用户回复，**未获得用户明确确认前不进入阶段 4**
> - 阶段 4 内部**严格串行**：必须先完成 DevKit 扫描并拿到报告，再开始源码/构建修改，**不可并行**
> - 阶段 4 和 5 的所有修改均需有 **build tags 保护**，确保 x86 编译不受影响
> - Go 原生支持交叉编译（`GOOS=linux GOARCH=arm64`），编译验证可在 x86 上交叉编译或在 ARM 上原生编译

---

## 工作目录约定

**在开始任何操作前，先确定并创建统一工作目录**。工作目录放在 **workspace 根目录的同级**（不是项目子目录），不污染源码树。

```bash
SOURCE_ROOT=<原始项目绝对路径>
WORKSPACE_ROOT=<IDE工作区根目录绝对路径>
WORK_DIR="$(dirname "$WORKSPACE_ROOT")/$(basename "$WORKSPACE_ROOT")-arm-migration"
PROJECT_ROOT="$WORK_DIR/source"
```

创建目录前确认 `WORK_DIR` 与 `SOURCE_ROOT` 解析后的路径互不包含。阶段 1 前按[隔离工作区初始化步骤](references/migration-workspace.md#初始化与续跑)创建临时源码副本和本轮基线。下文的 `PROJECT_ROOT` 在六个阶段均指临时副本。

| 目录 | 用途 |
|------|------|
| `source/` | 本轮临时源码副本和独立 Git 基线 |
| `reports/` | DevKit 扫描报告、源文件基线、修改清单和交付补丁 |
| `downloads/` | 依赖源码包、Go 模块缓存、CGO 依赖的 ARM 预编译库下载 |
| `build/` | CGO 依赖 C 库临时编译安装目录、交叉编译工具链 |
| `logs/` | 每轮编译日志（`build_1.log`、`build_2.log`…） |
| `devkit/` | DevKit CLI 包解压安装目录（`devkit` 可执行文件所在） |

---

## 阶段时间戳记录

主编排在每个阶段的开始和结束时，向时间线日志追加记录，供阶段 6 生成时长统计：

```bash
# 阶段开始时
echo "PHASE_1_START|$(date '+%Y-%m-%d %H:%M:%S')" >> $WORK_DIR/reports/timeline.log

# 阶段结束时
echo "PHASE_1_END|$(date '+%Y-%m-%d %H:%M:%S')" >> $WORK_DIR/reports/timeline.log
```

阶段编号：1 / 2 / 3 / 4 / 5 / 6。若某阶段因人工介入未正常结束，记录 `PHASE_X_ABORT|<时间戳>`。

---

## 子 agent 待确认项输出契约

阶段 1、2 子 agent 把需用户决策的项按本契约写入中间文件（子 agent 边界与调起方式见「核心原则」与文末「调起约定与跨助手适配」）。

### 待确认项文件

| 阶段 | 中间文件路径 | 内容 |
|------|------------|------|
| 阶段 1 | `$WORK_DIR/reports/stage_1_pending_items.md` | 环境检测版本不一致项 |
| 阶段 2 | `$WORK_DIR/reports/stage_2_pending_items.md` | 依赖冲突项（含 CGO 依赖冲突） |
| 阶段 2 | `$WORK_DIR/reports/stage_2_switch_list.md` | 命中 `kunpeng_confirmed.md` 的待切换依赖（已知 Kunpeng 适配，无需提问，供阶段 3.4 切换） |

### 待确认项格式（YAML 风格代码块）

每条待确认项为一个 YAML 代码块，便于主编排解析。**问题措辞面向不熟悉底层迁移的用户**，`question` 需用通俗语言讲清三件事：这个工具/依赖是干什么的、项目哪部分用到了它、当前检测到了什么问题；`options` 逐项说明选择后的影响与工作量，并标注`（推荐）`：

```yaml
- id: env_go_version              # 全局唯一，env_ 前缀=阶段1，dep_ 前缀=阶段2
  category: 环境检测               # 环境检测 / 依赖分析
  question: "Go 是本项目的核心编译器。检测到项目声明需要 Go 1.xx，而当前鲲鹏环境已安装 Go 1.xx，版本偏低可能导致新语法编译失败。如何处理？"
  options:
    - id: install_required
      label: "安装项目指定版本 Go 1.xx（推荐）"
      description: "严格匹配项目要求，兼容性最稳妥"
    - id: use_installed
      label: "使用已安装版本 Go 1.xx"
      description: "无需安装即可继续，但若项目用到 1.xx 新特性会编译报错"
    - id: abort
      label: "中止"
      description: "终止迁移流程，不做任何修改"
  context: "项目 go.mod 中声明 go 1.xx；arm64 go version 输出 go1.xx"  # 可选，决策依据
  priority: P1                     # 可选，仅阶段2，P0/P1/P2/P3
```

### 输出规则

1. 无待确认项（含环境全部就绪）时文件标注"无待确认项"，由阶段 3 的 `confirm_proceed` 统一确认是否继续；用户回复由主编排写入 `$WORK_DIR/reports/user_decisions.txt`
2. **命中 `kunpeng_confirmed.md` 的依赖不生成待确认项**：改为写入待切换清单（stage_2_switch_list.md）

---

## 阶段 1：环境检测与准备（子 agent）

> 以子 agent 模式执行 [environment-prepare/SKILL.md](environment-prepare/SKILL.md)（`description: "阶段1-环境检测与准备"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_1_pending_items.md`（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：确认 Kunpeng 环境具备编译条件（Go 工具链、CGO 的 C 编译器、构建工具），输出环境检测报告到 `$WORK_DIR/reports/environment_check_report.md`，并输出待确认项清单到 `$WORK_DIR/reports/stage_1_pending_items.md`。

**阶段 1 完成后**：读取待确认项清单，直接进入阶段 2（待确认项在阶段 3 统一提问）。

**待确认项场景**（每个冲突项 = 一条待确认项，子 agent 写入中间文件而非直接提问）：

| 检测场景 | 问题示例 |
|---|---|
| 项目 go.mod 要求 Go X.Y，已装版本**均低于** X.Y（且无法通过 GOTOOLCHAIN 自动切换） | `"Go 是本项目的核心编译器。项目要求 Go X.Y，当前鲲鹏环境已安装版本均低于 X.Y，版本过低可能导致编译报错。如何处理？"` 选项：安装项目指定版本（推荐）/ 使用已安装版本 / 中止 |
| CGO 项目需要 C 交叉编译器但未安装 | `"本项目通过 CGO（Go 调用 C 代码的机制）调用 C 代码，在 x86 上交叉编译鲲鹏产物需要 C 交叉编译器（aarch64-linux-gnu-gcc），当前未检测到。如何处理？"` 选项：安装 C 交叉编译器（推荐）/ 改在鲲鹏机器原生编译 / 中止 |
| Bazel 项目要求 X.Y，Kunpeng 已装 X'.Y' | `"Bazel 是本项目的构建工具（所有模块编译都要经过它）。项目要求 X.Y，鲲鹏环境已安装 X'.Y'，版本不一致可能导致构建失败。如何处理？"` 选项：安装项目指定版本（推荐）/ 使用已安装版本 / 中止 |
| Blade 版本不支持 arm64 | `"Blade 是本项目的构建工具。当前版本过旧，不支持鲲鹏架构，不升级无法正常编译。是否确认升级？"` 选项：确认升级（推荐）/ 中止 |
| 磁盘可用空间低于阈值 | `"迁移过程需要临时磁盘空间存放源码副本与编译产物。当前项目代码 X MB，估算需 Y GB，所在分区可用 Z GB，空间不足会中途失败。如何处理？"` 选项：更改工作目录到空间充足的分区（推荐）/ 中止 |

---

## 阶段 2：依赖分析与 Kunpeng 静态兼容性评估（子 agent）

> 以子 agent 模式执行 [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md)（`description: "阶段2-依赖分析与ARM静态兼容性评估"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_2_pending_items.md`；命中 `kunpeng_confirmed.md` 的依赖写入 `$WORK_DIR/reports/stage_2_switch_list.md` 待切换清单（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：依据已有文件和只读元数据，静态评估项目外部依赖（Go 模块依赖 + CGO 的 C 依赖）的 Kunpeng 兼容性，输出依赖分析报告、待确认项清单与待切换清单；证据不足可保留"未知/待验证"，不以编译或运行成功作为阶段完成条件。

**阶段 2 执行边界**：派发子 agent 时须同步传入 [阶段 2 执行边界](dependency-analysis/SKILL.md#阶段-2-执行边界强制独立调用同样适用)——仅做静态分析与报告，不执行构建、编译、生成、测试或探针，不读取 `.s` 汇编文件内容；识别到 Sonic Native 或 avo 生成源时仅按边界登记位置与模式、不深入分析实现，待决策项写入 `stage_2_pending_items.md`。

**阶段 2 完成后**：读取待确认项清单与待切换清单，进入阶段 3（待确认项在阶段 3 统一提问，待切换清单在阶段 3.4 经用户确认后切换）。

**待确认项场景**（每个冲突项 = 一条待确认项，子 agent 写入中间文件而非直接提问）：

| 检测场景 | 问题示例 |
|---|---|
| CGO 依赖的私有 C 库无 Kunpeng 预编译包 | `"libXXX 是项目通过 CGO（Go 调用 C 代码的机制）依赖的私有 C 库，当前缺少鲲鹏版本预编译包，在鲲鹏上无法直接链接。如何处理？"` 选项：从源码编译（推荐）/ 提供已有鲲鹏包路径 / 禁用该模块（对应功能将不可用） |
| vendor 目录中存在 x86 预编译 .so/.a | `"vendor（项目本地打包的依赖目录）中的 xxx/libarch.so 为 x86_64 架构二进制，在鲲鹏上无法链接。如何处理？"` 选项：替换为鲲鹏版预编译库（推荐）/ 从源码编译 / 移除 |
| CGO 代码中使用 x86 AVX intrinsics | `"项目在 CGO 代码中使用了 x86 专属的 AVX 向量加速指令，鲲鹏 CPU 不支持这些指令。ARM 侧如何替代？"` 选项：使用 NEON 替代（推荐，通用兼容）/ 使用鲲鹏加速库 KSL / 禁用 SIMD 优化（改走纯标量，性能会下降） |
| 私有 Go 模块仓库不确定是否支持 arm64 | `"私有 Go 模块 @xxx/privatelib 无法自动验证是否支持鲲鹏编译。当前如何处理？"` 选项：确认可用并继续 / 我先核对，请等待 / 跳过 |
| 依赖版本冲突（项目需求 A.B，Kunpeng 环境只有 A'.B'） | `"项目声明依赖 XXX 版本 A.B，但鲲鹏环境当前已有版本为 A'.B'，版本差异可能导致编译失败。如何处理？"` 选项：使用已有版本 A'.B' 试编译 / 升级到 A.B（推荐）/ 中止 |

---

## 阶段 3：汇总子 agent 待确认项 + 等待用户确认

> **硬性约束**：本阶段**必须调用交互式提问工具阻塞等待用户真实回复**（工具映射与"不得用纯文本代替"规则见文末「调起约定与跨助手适配」）——纯文本无结构化选项、不阻塞、易被自答，会架空确认闸门。阶段 1、2 子 agent 已将待确认项写入中间文件，本阶段统一收集并提问；即使无疑问项也必须确认"是否继续"，**未获用户明确回复前不得进入阶段 4**。

### 3.1 汇总两份待确认项清单

读取阶段 1、2 两个子 agent 输出的待确认项中间文件：

```bash
cat $WORK_DIR/reports/stage_1_pending_items.md
cat $WORK_DIR/reports/stage_2_pending_items.md
```

合并去重后形成统一待确认清单。每条待确认项含 `id`、`category`（环境检测 / 依赖分析）、`question`、`options`。

**特殊源码形态同步与确认（仅阶段 2 识别到时执行）**：
- **Sonic Native 告知**：向用户简要说明已识别的 Native 生成模式（JIT 或静态 SL）及定制 LLVM/Clang 准备状态，告知阶段 2 未做运行环境整体验证，后续阶段 4 将使用 `asm2arm_tool` 按原模式生成并接入（目标 CPU 支持 SVE 时同时接入 NEON 与 SVE）；需要确认的准备项随本阶段一并提问。
- **Plan 9 跳过告知**：若阶段 2 登记了手写 Plan 9 汇编文件，向用户说明指令识别与算子分派将在阶段 4 CPG 提取后自动完成，三库未覆盖的内核将保持纯 Go 回退并登记 backlog，不再手写。阶段 3 的迁移范围确认即授权在确认范围内生成并验证候选（缺少 SVE 助记符时直接发 `WORD`，不再逐项询问）。
- **avo 路线选择**：若存在 avo 汇编生成源文件，先请用户确认能否生成 arm64 汇编，可生成时在“avo 生成路线（生成快、改动小，不进算子流程，后续可回阶段 4 二轮优化）”与“算子匹配路线（基于 amd64 汇编走 CPG 与模板重构，可充分适配 SVE）”间二选一；不可生成或不确定时默认走算子匹配路线。确认结果记入 `user_decisions.txt`。

**环境部署确认（`env_provision_missing` 时执行）**：阶段 1 已将 `/opt/kunpeng-migration/` 缺失的工具与依赖写入 `stage_1_pending_items.md` 并随本阶段统一提问。若用户选择 `install`，在进入 3.4 校验前执行下述命令并刷新 manifest 与环境报告中的工具路径；选择 `manual` 或 `skip` 时记录到 `user_decisions.txt`，阶段 4 按实际可用工具降级：

```bash
bash "$SKILL_DIR/scripts/env_provision.sh" \
    --project-root "$PROJECT_ROOT" \
    --install-root /opt/kunpeng-migration \
    --install
```

### 3.2 向用户提问（强制）

> 「向用户提问」= 调用交互式提问工具提交结构化 question（含 `id`/`prompt`/`options`）并阻塞，**不是在回复正文里打问句**（详见文末「调起约定与跨助手适配」）。所有提问措辞面向不熟悉底层迁移的用户：用白话说明问题背景和影响，不堆砌术语；必须出现专业术语时（如 CGO、AVX、SVE、Plan 9），用括号一句话解释它是什么、对用户意味着什么。

**每个独立决策点 = 一个 question 条目**。即使全部可自动推断，也要至少追加：

```
question id="confirm_proceed"
prompt="以上是环境检测与依赖分析摘要，是否确认开始 Kunpeng 迁移？"
options:
  - id="yes"   label="确认，开始迁移"
  - id="review" label="我需要先确认某些依赖，请等待"
  - id="abort"  label="中止"
```

> 若待确认项数量超过单次提问上限（多数助手的提问工具单次最多 4 个 question），分批提问，每批不超过 4 个。

### 3.3 等待用户回复（严格阻塞）

收到回复后：
- 将用户选择逐条记录到 `$WORK_DIR/reports/user_decisions.txt`
- 对"跳过"项记录降级方案；对"中止"立即终止流程

### 3.4 登记清单 + 确认切换 + 校验

> **必须读取文件 `dependency-analysis/references/kunpeng-confirmed-write.md` 获取完整执行步骤。**

本步骤在阶段 3 末尾一次性完成三件事：
1. **登记**：把用户确认的依赖 Kunpeng 适配信息按依赖库写入 `$WORK_DIR/kunpeng_confirmed.md`
2. **确认切换**：把待切换清单**逐项向用户确认**后，立即在 `PROJECT_ROOT` 副本中把构建配置分支/commit/URL/Go 版本约束切换为清单记录的 Kunpeng 版本
3. **校验**：切换后逐项核对分支是否真切到 Kunpeng 版

> **分支切换必须用户确认**：清单记录的 ARM 分支未必与当前项目实际一致，切错会导致编译错误极难排查、迁移成本陡增——未获用户逐项确认不得执行任何切换命令。切换在阶段 3 末尾完成，阶段 4 不再涉及分支切换。

**校验通过后**，阶段 3 结束，进入阶段 4。

---

## 阶段 4：源码迁移扫描与适配（严格串行）

> **必须立即读取文件 `source-migration-scan/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：在 `PROJECT_ROOT` 副本运行 DevKit 扫描发现源码 x86 专属问题，**扫描结束后**再根据报告结果完成构建系统配置适配与源码修改。

涉及独立 C/C++、Sonic Native 或 avo 生成源时，扫描完成后按 `source-migration-scan/SKILL.md` §4.2 对应参考分流处理。

> **硬性约束（严格串行，不可并行）**：
>
> 1. **4.1 DevKit 扫描**（门控步骤）：先完成 DevKit 扫描（`-s go`）并拿到报告，**期间不得修改源码或构建配置**；扫描结果将直接指导 4.2 的修改范围与优先级。
> 2. **4.2 构建配置 + 源码适配**：等待 4.1 扫描结束后，再根据报告执行配置适配与源码修改（依赖分支切换已在阶段 3 末尾完成，此处不再切换）。
>
> DevKit 不可用时不允许跳过扫描，按 `source-migration-scan/SKILL.md` 4.1.1 沿用阶段 3 决策或向用户提问（手动提供安装路径 / 自动下载安装 / 中止）。
>
> **DevKit 扫描报告是阶段 5 错误修复的最高优先级参考依据，路径 `$WORK_DIR/reports/devkit-*/`。**

**阶段 4 完成后**，进入阶段 5。

---

## 阶段 5：编译验证循环

> **必须立即读取文件 `sourcecode-build-verify/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：循环执行编译、测试与修复，直至验证通过或触发收敛保护（`ATTEMPT > 20` 或连续 3 次同错暂停提问），通过后进入阶段 6。

**Go 编译方式**（根据环境选择）：
- **ARM 原生编译**：在鲲鹏服务器上直接 `go build`（GOARCH=arm64 原生）
- **交叉编译**：在 x86 上 `GOOS=linux GOARCH=arm64 go build`（纯 Go 可直接交叉编译；CGO 需 C 交叉编译器）

**错误修复优先级（两级查询，详见 sourcecode-build-verify/SKILL.md 第 5 节）**：
- **第1级**：查 [build-error-quickfix.md](sourcecode-build-verify/references/build-error-quickfix.md) 速查表，命中则按「修复」列描述修复
- **第2级**：速查表未命中时，查 [migration-cases/](sourcecode-build-verify/references/migration-cases/) 案例库兜底

**专项验证（条件执行）**：涉及 Plan 9 汇编、Sonic Native 或 avo 生成物时，按 `sourcecode-build-verify/SKILL.md` 第 7 节执行双架构全量测试、负向标签（如 `noasmtest`）验证、功能差分与同入口基准择优（Plan 9 候选优先通过 `plan9_migrate.py run`）。因缺少目标机而未执行的验证须记录"待验证"并在总结中醒目披露。

---

## 阶段 6：迁移总结报告

> **必须立即读取文件 `migration-summary/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：汇总整个迁移过程，生成结构化总结报告，包含各阶段执行时长、修改文件清单及修改点描述、编译命令与编译产物路径、重要提示与建议；并生成 patch 文件（含源码 + 构建配置改动，排除 `.so`/`.a` 等二进制文件）供归档与跨环境应用。

**触发条件**：
- 阶段 5 编译成功且适用专项验证通过 → 正常生成完整总结报告
- 编译成功但目标机验证未执行 → 生成包含“待验证”状态、未执行项和后续要求的总结，不宣称迁移已完全验证；专项失败未解决不满足正常完成条件

**报告保存路径**：`$WORK_DIR/reports/migration_summary_report.md`
普通 Plan 9 算子优化明细单独保存到 `$WORK_DIR/reports/plan9_operator_optimization_report.md`，汇总本次算子规则和阶段 5 的同入口实测结果。

**变更交付**保存到 `$WORK_DIR/reports/migration.patch`。只导出临时副本相对本轮基线的迁移改动，记录原始源码校验通过后交付。

**报告生成后**：向用户醒目展示报告中的"必须执行"项和"建议关注"项。

---

## 子 Skill

本主 Skill 包含以下子模块，阶段 1、2 均为子 Skill（以子 agent 模式执行，含完整方法与输入/输出契约，由主编排拉起子 agent），阶段 4、5、6 为子 Skill（由主编排直接调用）：

| 子模块 | 入口文件 | 用途 |
|----------|----------|------|
| `environment-prepare` | [environment-prepare/SKILL.md](environment-prepare/SKILL.md) | 阶段 1 子 Skill：环境检测与编译环境准备（Go 工具链、CGO C 编译器、构建工具，含输入/输出契约、待确认项格式） |
| `dependency-analysis` | [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md) | 阶段 2 子 Skill：依赖分析与 Kunpeng 静态兼容性评估（go.mod 依赖、CGO C 依赖、Go 汇编、vendor 预编译二进制，含输入/输出契约、待确认项/待切换清单格式） |
| `source-migration-scan` | [source-migration-scan/SKILL.md](source-migration-scan/SKILL.md) | 阶段 4 子 Skill：源码迁移扫描与适配（DevKit `-s go` 扫描、Go 汇编迁移、CGO x86 代码适配、build tags 补全、平台特定代码处理；SIMD 汇编由算子流程统一覆盖，SVE 候选门禁与约束见其 references） |
| `sourcecode-build-verify` | [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md) | 阶段 5 子 Skill：编译验证与循环修复（go build 交叉编译/原生编译、build-error-quickfix 速查表、migration-cases 案例库） |
| `migration-summary` | [migration-summary/SKILL.md](migration-summary/SKILL.md) | 阶段 6 子 Skill：迁移总结报告生成与 patch 导出（含各阶段时长统计、修改文件清单、重要提示、patch 生成排除二进制） |

> 各子 Skill 目录下的引用文档（references / scripts / assets）由子 Skill 自行管理，详见对应 SKILL.md，主 Skill 不再逐一列举。

---

## 调起约定与跨助手适配

本 Skill 的阶段 1、2 以**子 agent** 模式执行（阶段 1 用 environment-prepare/SKILL.md、阶段 2 用 dependency-analysis/SKILL.md 的提示词模板）。为支持不同编程助手，调起方式与工具调用统一采用语义描述，具体 API 按运行环境映射。

### 子 agent 调起语义

主编排读取对应子 Skill 的 SKILL.md，把 `PROJECT_ROOT`（临时副本）、`WORK_DIR`、`SKILL_DIR` 和 `SOURCE_ROOT` 的只读约束传入后，**作为提示词拉起一个独立上下文的子 agent 执行**。子 agent 在自己的上下文里完成检测/分析，把报告与待确认项写入中间文件，最终向主编排返回摘要。

**子 agent 边界（重要）**：子 agent **不向用户提问**--所有需用户决策的项一律按「子 agent 待确认项输出契约」写入中间文件，由主编排在阶段 3 统一提问。这条边界是阶段 1、2 的核心约束：避免子 agent 在独立上下文里打断用户、也避免主编排漏收待确认项。正文各阶段不再重复此约束，统一以本节为准。

**长任务会话组织**：重迁移可按阶段拆分子会话，以 `$WORK_DIR/reports/` 为交接介质——阶段产物落盘、下一阶段从文件恢复，避免单会话上下文过度膨胀；主会话读取大型文档或日志时按区间与摘要读取，不整篇载入。

### 各助手映射（示例，可扩展）

| 编程助手 | 子 agent 调起方式 | 读取文件 | 写入文件 | 执行 shell 命令 | 向用户提问（必须用此工具，不得以纯文本代替） |
|---|---|---|---|---|---|
| Claude Code | Agent 工具（`subagent_type: general-purpose`） | Read | Write | Bash | `AskUserQuestion`（阻塞，headless 可用） |
| OpenCode | `task` 工具 | read | write | bash | question |
| CatPaw IDE | `task` 工具（`subagent_type` / `prompt` / `description`） | `read_file` | `write` | `run_terminal_cmd` | `AskQuestion` |

> 本 Skill 正文及 agent 模板中一律用「读取文件 / 写入文件 / 执行 shell 命令 / 向用户提问」等语义动词表述，运行时请按下表映射到你所用助手的对应工具。其中「向用户提问」是唯一可能被纯文本输出"假装"完成的动作——**必须落到上表工具，不得用回复正文代替**。
