---
name: cpp-kunpeng-migration
description: C/C++（可含 Fortran 混合源码）项目 x86→鲲鹏（aarch64）源码迁移主控 Skill。当用户需要将 C/C++ 项目适配到鲲鹏平台，或实现 x86 与鲲鹏双架构兼容构建和运行时使用。支持 Bazel、CMake、Make、Blade、SCons 等构建系统，负责环境检测、依赖分析、兼容性改造、编译验证及问题迭代。不用于与 C/C++/Fortran 源码迁移无关的项目或非鲲鹏平台迁移。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# C/C++ 项目 Kunpeng 迁移主控 Skill

## 核心原则

- **双架构兼容**：所有修改必须使项目**同时**支持 x86 和 鲲鹏架构 编译。通过 `#if defined(__aarch64__)` 宏或构建系统 `select()` 分支区隔，**不破坏原有 x86 能力**
- **最小侵入**：优先修改构建配置而非源码；源码修改必须有架构宏保护
- **源码副本隔离**：先把用户指定的源码目录完整拷贝到固定工作目录，所有迁移操作只在副本上进行，原始源码目录不做任何修改
- **子 agent 边界**：阶段 1、2 以子 agent 模式执行，子 agent **不直接向用户提问**，所有需用户决策的项以结构化"待确认项"写入中间文件，由主 agent 在阶段 3 统一提问
- **一次性信息收集**：迁移前已知的待确认项在阶段 3 汇总。亲和分析中新发现、尚需单独批准或补充契约的条目按阶段 4 的约定处理
- **子仓库优先**：存在私有仓库依赖时，优先推动子仓库完成 Kunpeng 适配后再编译主仓库
- **阶段状态恢复**：每个阶段开始时，必须重新读取 `$WORK_DIR/migration-state.json`，并根据当前 phase 的 `skill_md` 重新读取对应执行文档（阶段 3 指向本 SKILL.md，按阶段 3 章节执行）。若当前阶段规划与 migration-state.json 记录的状态不一致，一律以 migration-state.json 中的状态为准

---

## 整体流程

> 阶段 1（环境检测与准备，子 agent）→ 阶段 2（依赖分析，子 agent）→ 阶段 3（汇总待确认项，等待用户回复）→ 阶段 4 → 阶段 5 → 阶段 6

> **关键约束**：
> - 阶段 3 确认闸门：待确认项汇总后暂停等待用户回复，**未获得用户明确确认前不进入阶段 4**
> - 阶段 4 内部**严格串行**：必须先完成 DevKit 扫描并拿到报告，再开始源码/构建修改，**不可并行**
> - 阶段 4 和 5 的所有修改均需有**架构宏保护**，确保 x86 编译不受影响

---

## 工作目录约定

**在开始任何操作前，先确定任务目录并创建统一工作目录**。任务根目录固定为 `/opt/kunpeng-migration/source_migration/cpp-kunpeng-migration/tasks`，每次新建迁移都在这之下创建独立的 `taskId` 子目录；迁移全程只在任务目录内进行，原始源码目录不做任何修改。

```bash
TASKS_ROOT=/opt/kunpeng-migration/source_migration/cpp-kunpeng-migration/tasks
SOURCE_ROOT=<用户给定源码目录绝对路径>
TASK_ID="$(basename $SOURCE_ROOT)-$(date +%Y%m%d-%H%M%S)"   # 同名目录已存在时追加 -2、-3
WORK_DIR="$TASKS_ROOT/$TASK_ID"
mkdir -p $WORK_DIR/{source,reports,output,downloads,build,logs}
PROJECT_ROOT="$WORK_DIR/source/$(basename $SOURCE_ROOT)"   # 后续阶段统一在副本上执行
```

> `taskId` 规则：`<源码目录名>-<YYYYMMDD-HHMMSS>`；同一秒重复时追加 `-2`、`-3` 兜底，保证每个项目、每次迁移的目录都不同。`taskId` 同时写入 `migration-state.json` 的 `task_id` 字段，压缩恢复或中断重跑时以它为准。

| 目录 | 用途 |
|------|------|
| `source/` | 用户指定源码目录的完整副本，**真正的迁移目录**（`PROJECT_ROOT` 指向此处） |
| `reports/` | DevKit 扫描报告、依赖分析报告、修改清单 |
| `output/` | 最终展示产物：总结报告、迁移 patch |
| `downloads/` | 依赖源码包、Kunpeng 预编译库下载 |
| `build/` | 第三方库临时编译安装目录 |
| `logs/` | 每轮编译日志（`build_1.log`、`build_2.log`…） |

---

## 任务复用（启动时检查）

源码拷贝前，扫描 `$TASKS_ROOT/*/migration-state.json`：若存在 `source_root` 与本次源码目录相同、且仍有 phase 未 `completed` 的任务，询问用户「继续 taskId=`<id>`（保留已有进度）/ 新建任务」。选择继续时沿用该 `taskId` 与 `WORK_DIR`，跳过源码拷贝直接恢复阶段；选择新建时按上述规则生成新 `taskId`。

---

## 源码拷贝（启动时执行）

迁移流程启动时（工作目录创建后、阶段 1 开始前），主 agent 把用户指定的源码目录 `<源码目录绝对路径>`（地址不对时，用户可通过自定义输入给出正确的文件夹地址）完整复制到 `$WORK_DIR/source/<源码目录名>`，复制时须保留隐藏文件（含 `.git`）、符号链接与权限，复制完成后将 `PROJECT_ROOT` 指向该副本。原始源码目录保持原样、不做任何修改，即天然备份；未复制 `.git` 会导致阶段 4/6 的 `git diff` 无法统计改动。

---

## 迁移状态文件（migration-state.json）

迁移流程启动时（工作目录创建后、阶段 1 开始前），主 agent 创建 `$WORK_DIR/migration-state.json`，此后作为整个迁移流程的唯一状态载体（目标保存 + 阶段跟踪 + 时长统计来源 + 压缩恢复依据）。**创建时必须以 [assets/migration-state-template.json](assets/migration-state-template.json) 为模板**，status 取值：`pending` / `in_progress` / `completed` / `aborted`。

结构（JSON）：

- `task_id`：本次迁移任务目录名（创建时填入，任务复用与压缩恢复时以此定位 `WORK_DIR`）
- `source_root`：用户指定的原始源码目录绝对路径（用于识别同一项目的未完成任务）
- `work_dir`：工作目录绝对路径（创建时填入）
- `overall_goal_description`：一句话描述本次迁移任务，须注明要编译的主要产物作为目标，创建时从用户任务描述提炼
- `skill`：`main_skill_md`（主 SKILL 路径）
- `timeline[]`：全部 6 个阶段的起止时间记录，每项含 `id`（阶段编号 1-6）、`name`、`start_time`、`end_time`，时间字段统一在此结构体维护
- `phases[]`：跟踪全部 6 个阶段，每个 phase 含 `id`（与 `timeline[]` 阶段编号一致：1 / 2 / 3 / 4 / 5 / 6）、`name`、`goal`、`skill_md`（该阶段执行文档路径）、`status`、`detail`；仅 phase 5（编译验证循环）另含 `steps[]` 字段预留（承载编译循环内部子步骤，暂不启用），其余 phase 无此字段

时间记录：所有 `start_time` / `end_time` 格式均为 `YYYY-MM-DD HH:MM:SS`，未开始/未结束时为 `null`。阶段 1-6 各阶段开始/结束时，写入 `timeline[]` 对应项（`id` 即阶段编号）的起止时间。

更新规则：创建状态文件时，6 个 phase 的 `status` 均为 `pending`。每个阶段开始时，将对应 phase 置为 `in_progress` 并写入 `timeline[]` 的 `start_time`；正常完成时，将对应 phase 置为 `completed` 并写入 `end_time`。阶段 3 等待用户回复期间保持 `in_progress`。阶段 5 每次编译后更新 `detail`（累计次数、失败报错数）。若某 phase 因人工介入中止，`status` 记为 `aborted`。

**压缩检测闸门（每个 phase 开始前强制执行）**：主 agent 读取 migration-state.json 并核验两项——`phases[]` 含且仅含 `id` 1-6 的六个阶段，并与 `timeline[]` 及 SKILL.md 阶段定义一一对应；当前待执行 phase 与实际流程一致。任一不符即判定上下文已被压缩，**必须重新读取 SKILL.md 及当前阶段 `skill_md` 指向的执行文档后再继续，不得凭记忆执行**。核验通过后，将当前阶段名、步骤、累计进度打印到输出头部，再执行阶段操作。

---

## 子 agent 待确认项输出契约

阶段 1、2 子 agent 把需用户决策的项按本契约写入中间文件（子 agent 边界与调起方式见「核心原则」与文末「调起约定与跨助手适配」）。

### 待确认项文件

| 阶段 | 中间文件路径 | 内容 |
|------|------------|------|
| 阶段 1 | `$WORK_DIR/reports/stage_1_pending_items.md` | 环境检测版本不一致项 |
| 阶段 2 | `$WORK_DIR/reports/stage_2_pending_items.md` | 依赖冲突项 |
| 阶段 2 | `$WORK_DIR/reports/stage_2_switch_list.md` | 命中 `kunpeng_confirmed.md` 的待切换依赖（已知 Kunpeng 适配，无需提问，供阶段 3.4 切换） |

### 待确认项格式（YAML 风格代码块）

每条待确认项为一个 YAML 代码块，便于主 agent 解析。**问题措辞面向非专业用户**，question 必须回答三件事：这个库/工具是干什么的、项目是否真的在用（哪个模块用到）、检测到了什么情况；options 每项说明选择后的后果和工作量，并标注推荐项：

```yaml
- id: env_bazel_version            # 全局唯一，env_ 前缀=阶段1，dep_ 前缀=阶段2
  category: 环境检测                # 环境检测 / 依赖分析
  question: "Bazel 是本项目的构建工具（被整个项目使用，无法绕过）。检测到项目要求 4.0.0，鲲鹏环境已装 5.0.0，版本不一致可能导致构建失败。如何处理？"
  options:
    - id: install_required
      label: "安装项目指定版本 4.0.0（推荐）"
      description: "严格匹配项目要求，最稳妥；需要额外下载安装，耗时几分钟"
    - id: use_installed
      label: "使用已安装版本 5.0.0"
      description: "无需安装、立即开始；若项目用了旧版独有语法则构建会失败，失败后仍需回头装 4.0.0"
    - id: abort
      label: "中止"
      description: "终止迁移流程，不做任何修改"
  context: "决策依据：项目 .bazelversion 指定 4.0.0；arm64 bazel --version 输出 5.0.0。该工具是项目的构建入口，所有模块编译都经过它，不处理则无法进入编译阶段"
  priority: P1                      # 可选，仅阶段2，P0/P1/P2/P3
```

### 输出规则

1. 无待确认项时文件标注"无待确认项"（主 agent 据此跳过提问）；用户回复由主 agent 写入 `$WORK_DIR/reports/user_decisions.txt`
2. **命中 `kunpeng_confirmed.md` 的依赖不生成待确认项**：改为写入待切换清单（stage_2_switch_list.md）

---

## 阶段 1：环境检测与准备（子 agent）

> 以子 agent 模式执行 [environment-prepare.md](environment-prepare/environment-prepare.md)（`description: "阶段1-环境检测与准备"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_1_pending_items.md`（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：确认 Kunpeng 环境具备编译条件，输出环境检测报告到 `$WORK_DIR/reports/environment_check_report.md`，并输出待确认项清单到 `$WORK_DIR/reports/stage_1_pending_items.md`。

**阶段 1 执行边界**：主 agent 拉起子 agent 前执行「压缩检测闸门」，将 phase 1 置为 `in_progress`，并写入 `timeline[]` 阶段 1 的 `start_time`；**阶段 1 完成后**（子 agent 返回），将 phase 1 置为 `completed` 并写入 `end_time`，再读取待确认项清单，直接进入阶段 2（待确认项在阶段 3 统一提问）。

**待确认项场景**（每个冲突项 = 一条待确认项，子 agent 写入中间文件而非直接提问）：

| 检测场景 | 问题示例 |
|---|---|
| Bazel 项目要求 X.Y，Kunpeng 已装 X'.Y' | `"Bazel 是本项目的构建工具（整个项目编译都要经过它，无法绕过）。项目要求 X.Y，鲲鹏环境已装 X'.Y'，版本不一致可能导致构建失败。如何处理？"` 选项：安装项目指定版本（推荐） / 使用已安装版本 / 中止 |
| protoc 版本与项目 protobuf 版本不匹配 | `"protoc 是 protobuf 的代码生成工具（项目用 protobuf 传输数据，编译时必须用它）。鲲鹏上 protoc 为 X，与项目使用的 protobuf Y 不匹配，生成的代码可能不兼容。如何处理？"` 选项：为 ARM 重新编译匹配版 protoc（推荐） / 中止 |
| Blade 版本不支持 arm64 | `"Blade 是本项目的构建工具（整个项目编译都要经过它）。当前版本过旧、不支持 ARM 平台，不升级无法在鲲鹏上编译。是否确认升级？"` 选项：确认升级（推荐） / 中止 |
| 磁盘可用空间低于阈值 | `"迁移过程需要临时占用磁盘空间存放代码和编译产物。项目代码 X MB，估算共需 Y GB，当前可用仅 Z GB，空间不足会中途失败。如何处理？"` 选项：更改产物落盘地址到空间充足的分区（推荐） / 中止 |
| 所有工具版本均一致 | 追加一条"确认继续"总项即可 |

---

## 阶段 2：依赖分析与 Kunpeng 兼容性探测（子 agent）

> 以子 agent 模式执行 [dependency-analysis.md](dependency-analysis/dependency-analysis.md)（`description: "阶段2-依赖分析与ARM兼容性探测"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_2_pending_items.md`；命中 `kunpeng_confirmed.md` 的依赖写入 `$WORK_DIR/reports/stage_2_switch_list.md` 待切换清单（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：全面分析项目所有外部依赖，评估每个依赖的 Kunpeng 兼容性，输出依赖分析报告，并输出待确认项清单与待切换清单。

**阶段 2 执行边界**：主 agent 拉起子 agent 前执行「压缩检测闸门」，将 phase 2 置为 `in_progress`，并写入 `timeline[]` 阶段 2 的 `start_time`；**阶段 2 完成后**（子 agent 返回），将 phase 2 置为 `completed` 并写入 `end_time`，再读取待确认项清单与待切换清单，进入阶段 3（待确认项在阶段 3 统一提问，待切换清单在阶段 3.4 经用户确认后切换）。

**待确认项场景**（每个冲突项 = 一条待确认项，子 agent 写入中间文件而非直接提问）：

| 检测场景 | 问题示例 |
|---|---|
| 私有库无 Kunpeng 预编译包 | `"libXXX 是项目使用的内部通信库（被 xx 模块引用），当前只提供 x86 预编译包，在鲲鹏上无法直接使用。如何处理？"` 选项：从源码重新编译（推荐）/ 提供已有鲲鹏版本包路径 / 禁用该模块（相关功能将不可用） |
| 私有库有 ARM 分支但不确定是否可用 | `"依赖库 xxx 的仓库里已有 ARM 适配分支 arm64，但无法自动验证该分支是否完整可用。是否切换？"` 选项：切换（推荐，前提是该分支已适配完成）/ 暂不处理 / 中止 |
| 依赖版本冲突（项目需求 A.B， Kunpeng 环境只有 A'.B'） | `"项目声明需要 XXX A.B，鲲鹏环境只装了 A'.B'，版本不一致可能导致编译失败。如何处理？"` 选项：用已装的 A'.B' 先试编译 / 安装项目要求的 A.B / 中止 |
| x86 专属 AVX 指令在 ARM 是否保留 | `"AVX 加速指令在 ARM 如何替代？"` 选项：使用鲲鹏加速库 KSL / 使用 NEON 替代 AVX / 禁用 |
| x86 专属 Intel 数学库 MKL 在 ARM 是否保留 | `"Intel 数学库 MKL 在 ARM 如何替代？"` 选项：使用鲲鹏数学库 KML 替代 MKL / 使用 OpenBLAS 替代 MKL / 禁用 |
| 所有依赖均已确认 | 追加一条"确认开始迁移"总项 |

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

### 3.2 向用户提问（强制）

> 「向用户提问」= 调用交互式提问工具提交结构化 question（含 `id`/`prompt`/`options`）并阻塞，**不是在回复正文里打问句**（详见文末「调起约定与跨助手适配」）。所有提问措辞面向不熟悉迁移的用户：用白话说明问题背景和影响，不堆术语；必须出现术语时（如 GLIBCXX、AVX），用括号一句话解释它是什么、对用户意味着什么。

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
2. **确认切换**：把待切换清单**逐项向用户确认**后，立即把构建配置分支/commit/URL 切换为清单记录的 Kunpeng 版本
3. **校验**：切换后逐项核对分支是否真切到 Kunpeng 版（一句话提醒：切错会让后续编译错误极难排查）

> **分支切换必须用户确认**：清单记录的 ARM 分支未必与当前项目实际一致，切错会导致编译错误极难排查、迁移成本陡增——未获用户逐项确认不得执行任何切换命令。切换在阶段 3 末尾完成，阶段 4 不再涉及分支切换。

**阶段 3 执行边界**：进入本阶段时执行「压缩检测闸门」，将 phase 3 置为 `in_progress`，并写入 `timeline[]` 阶段 3 的 `start_time`；等待用户回复及执行确认、切换期间保持 `in_progress`。

**校验通过后**，核对 migration-state.json 的 `overall_goal_description` 与阶段 3 确认结果一致（用户确认改变了迁移目标时同步更新），随后将 phase 3 置为 `completed` 并写入 `timeline[]` 阶段 3 的 `end_time`，阶段 3 结束，进入阶段 4。

---

## 阶段 4：源码迁移扫描与适配（严格串行）

> 进入本阶段前，执行「压缩检测闸门」：读 migration-state.json、核验 phase 结构、打印状态头（当前阶段 4/6），并把 phase 4 置为 `in_progress`、写入 `timeline[]` 阶段 4 的 `start_time`。

> **必须立即读取 [source-migration-scan/source-migration-scan.md](source-migration-scan/source-migration-scan.md) 获取完整执行步骤。**

**本阶段目标**：完成 DevKit 扫描和亲和分析，再按报告及专项结论完成构建配置和源码适配。

> **硬性约束（严格串行，不可并行）**：
>
> 阶段 4 内部分为**三个不可并行的子步骤，按编号顺序执行**：
>
> 1. **4.1 DevKit 扫描与汇总（门控步骤）**。必须先完成 DevKit 扫描并生成报告和摘要。扫描与汇总期间不得修改源码或构建配置。
> 2. **4.1.6 亲和专项分析（只读）**。DevKit 报告生成后、4.2 开始前，调用 [亲和分析子 Skill](affinity-analysis/SKILL.md)，预判 ARM 构建路径、复核 x86 分支误报，并分析页大小硬编码、CacheLine 大小硬编码和 packed 结构体原子访问问题。此步骤不得修改源码或构建配置。若某项分析失败，记录原因并跳过该项后续改动，阶段 4 继续执行。
> 3. **4.2 构建配置与源码适配**。等待 DevKit 扫描和 4.1.6 分析结束后，先根据 DevKit 报告和有效的亲和分析结论完成常规适配，再在 4.2.8 执行亲和专项改造，复查并补齐 ARM 占位实现，处理符合条件的内存与数据对齐、errno 与返回值、无锁队列内存序和指针生命周期问题。
>
> **不可并行的原因**：DevKit 扫描结果对后续修改有**直接指导作用**——它会定位需要修改的源文件、指出问题类型（内联汇编 / intrinsics / 头文件 / 类型大小等）、给出修改建议。如果先修改再扫描，可能遗漏问题或做重复/冲突修改。因此**必须先等扫描结束、拿到报告，再开始源码和构建适配**。
>
> 阶段 4 开始前通过 `source-migration-scan/scripts/ai_migration_tool.sh` 定位并校验包含 `ai-migration` 可执行文件的 Kunpeng AI Migration Tool 工具包（依次查找 `/opt/kunpeng-migration/tools` 和 `$WORK_DIR`，均未找到时按 `source-migration-scan/assets/migration-tools.json` 中的 `download_url` 自动直链下载；下载或校验失败后向用户确认，用户提供的包将保存到 `/opt/kunpeng-migration/tools` 下，详见 `source-migration-scan.md` 4.1.1）。定位成功后将工具包目录记录为 `AI_MIGRATION_DIR`，源码扫描直接使用 `${AI_MIGRATION_DIR}/ai-migration porting src-mig`，报告汇总、摘要读取和 KSL 安装使用工具包提供的 `source-migration` 原子命令，无需额外下载扫描组件。
>
> 阶段 4 只做源码迁移扫描与适配——依赖分支切换已在阶段 3 末尾完成，此处不再切换。
>
> **DevKit 扫描报告是阶段 5 错误修复的最高优先级参考依据，路径 `$WORK_DIR/reports/devkit-*/`。**

**阶段 4 完成后**，把 phase 4 置为 `completed`、写入 `timeline[]` 阶段 4 的 `end_time`，进入阶段 5。
---

## 阶段 5：编译验证循环

> 进入本阶段前，执行「压缩检测闸门」：读 migration-state.json、核验 phase 结构、打印状态头（当前阶段 5/6 及编译进度），并把 phase 5 置为 `in_progress`、写入 `timeline[]` 阶段 5 的 `start_time`。phase 5 每次编译后更新 `detail`（累计编译次数、失败报错数）；`steps[]` 字段保留用于承载编译循环内部子步骤，具体子步骤划分暂不启用。

> **必须立即读取 [sourcecode-build-verify/sourcecode-build-verify.md](sourcecode-build-verify/sourcecode-build-verify.md) 获取完整执行步骤。**

**本阶段目标**：循环执行编译验证，直到编译成功或人工介入。

**错误修复优先级（两级查询，详见 sourcecode-build-verify.md 第 5 节）**：
- **第1级**：查 [build-error-quickfix.md](sourcecode-build-verify/references/build-error-quickfix.md) 速查表（扁平关键字表，扫描快），命中则按「修复」列描述修复
- **第2级**：速查表未命中时，查 [migration-cases/](sourcecode-build-verify/references/migration-cases/) 案例库（generic/version/project 路由索引 → 详细案例，结构化教案兜底），命中则按案例修复；**每次查询须在交互界面输出醒目标识**（格式见 sourcecode-build-verify.md 第 5 节）
- **阻塞性问题**：遇到代码仓权限、依赖库版本严重不符、编译环境严重不符等阻塞性问题时，停止自动修复并**必须向用户提问**，请用户选择处理方案（详见 sourcecode-build-verify.md 2.1 节）
- **报告目录不存在**：回到阶段 4 重新执行 DevKit 扫描，不得跳过

**阶段 5 编译成功并记录专项验证结果后**，把 phase 5 置为 `completed`、写入 `timeline[]` 阶段 5 的 `end_time`，进入阶段 6。亲和分析中的候选、验证缺项和失败继续带入总结。

---

## 阶段 6：迁移总结报告

> 进入本阶段前，执行「压缩检测闸门」：读 migration-state.json、核验 phase 结构、打印状态头（当前阶段 6/6），并把 phase 6 置为 `in_progress`、写入 `timeline[]` 阶段 6 的 `start_time`。

> **必须立即读取 [migration-summary/migration-summary.md](migration-summary/migration-summary.md) 获取完整执行步骤。**

**本阶段目标**：汇总整个迁移过程，生成结构化总结报告，各阶段执行时长**从 migration-state.json 的 `timeline[]` 各项 `start_time`/`end_time` 读取**，报告还包含修改文件清单及修改点描述、重要提示与建议；并生成 patch 文件（含源码 + 构建配置改动，排除 `.so`/`.a` 等二进制文件）供归档与跨环境应用。

**触发条件**：
- 阶段 5 编译成功 → 正常生成完整总结报告

**报告保存路径**：`$WORK_DIR/output/migration_summary_report.md`
**patch 保存路径**：`$WORK_DIR/output/migration.patch`（排除二进制文件）

**报告生成后**：把 phase 6 置为 `completed`、写入 `timeline[]` 阶段 6 的 `end_time`（全流程 closed），向用户醒目展示报告中的"建议关注"项。

---

## 子 Skill

本主 Skill 包含以下子模块，阶段 1、2 均为子 Skill（以子 agent 模式执行，含完整方法与输入/输出契约，由主 agent 拉起子 agent），阶段 4、5、6 为子 Skill（由主 agent 直接调用）：

| 子模块 | 入口文件 | 用途 |
|----------|----------|------|
| `environment-prepare` | [environment-prepare.md](environment-prepare/environment-prepare.md) | 阶段 1 子 Skill：环境检测与编译环境准备（含输入/输出契约、待确认项格式） |
| `dependency-analysis` | [dependency-analysis.md](dependency-analysis/dependency-analysis.md) | 阶段 2 子 Skill：依赖分析与 Kunpeng 兼容性探测（含输入/输出契约、待确认项/待切换清单格式） |
| `source-migration-scan` | [source-migration-scan.md](source-migration-scan/source-migration-scan.md) | 阶段 4 子 Skill：源码迁移扫描与适配（含输入/输出契约、AI Migration Tool 获取与扫描流程） |
| `affinity-analysis` | [SKILL.md](affinity-analysis/SKILL.md) | 由主 agent 在阶段 4 的 4.1.6、4.2.8 调用，阶段 5 验证并收敛，阶段 6 汇总 |
| `sourcecode-build-verify` | [sourcecode-build-verify.md](sourcecode-build-verify/sourcecode-build-verify.md) | 阶段 5 子 Skill：编译验证与循环修复（含 build-error-quickfix 速查表、migration-cases 案例库） |
| `migration-summary` | [migration-summary.md](migration-summary/migration-summary.md) | 阶段 6 子 Skill：迁移总结报告生成与 patch 导出（含各阶段时长统计、修改文件清单、重要提示、patch 生成排除二进制） |

> 各子 Skill 目录下的引用文档（references / scripts / assets）由子 Skill 自行管理，详见对应子 Skill 文档，主 Skill 不再逐一列举。

---

## 调起约定与跨助手适配

本 Skill 的阶段 1、2 以**子 agent** 模式执行（阶段 1 用 environment-prepare.md、阶段 2 用 dependency-analysis.md 的提示词模板）。为支持不同编程助手，调起方式与工具调用统一采用语义描述，具体 API 按运行环境映射。

### 子 agent 调起语义

主 agent 读取对应子 Skill 的入口文档，把已知的三个路径变量（`PROJECT_ROOT` / `WORK_DIR` / `SKILL_DIR`）传入后，**作为提示词拉起一个独立上下文的子 agent 执行**。子 agent 在自己的上下文里完成检测/分析，把报告与待确认项写入中间文件，最终向主 agent 返回摘要。

**子 agent 边界（重要）**：子 agent **不向用户提问**--所有需用户决策的项一律按「子 agent 待确认项输出契约」写入中间文件，由主 agent 在阶段 3 统一提问。这条边界是阶段 1、2 的核心约束：避免子 agent 在独立上下文里打断用户、也避免主 agent 漏收待确认项。正文各阶段不再重复此约束，统一以本节为准。

### 各助手映射（示例，可扩展）

| 编程助手 | 子 agent 调起方式 | 读取文件 | 写入文件 | 执行 shell 命令 | 向用户提问（必须用此工具，不得以纯文本代替） |
|---|---|---|---|---|---|
| Claude Code | Agent 工具（`subagent_type: general-purpose`） | Read | Write | Bash | `AskUserQuestion`（阻塞，headless 可用） |
| OpenCode | `task` 工具 | read | write | bash | question |
| CatPaw IDE | `task` 工具（`subagent_type` / `prompt` / `description`） | `read_file` | `write` | `run_terminal_cmd` | `AskQuestion` |

> 本 Skill 正文及 agent 模板中一律用「读取文件 / 写入文件 / 执行 shell 命令 / 向用户提问」等语义动词表述，运行时请按下表映射到你所用助手的对应工具。其中「向用户提问」是唯一可能被纯文本输出"假装"完成的动作——**必须落到上表工具，不得用回复正文代替**。

