---
name: rpm-consistency-analysis
description: 这是 openEuler 软件包跨版本兼容性验证技能，提供 openEuler 仓库 RPM 软件包在目标版本系统上正确安装与功能可用的验证能力，并生成含安装情况与功能测试情况的 Markdown 表格报告。在用户提及 RPM 包兼容性验证、跨版本包测试、源版本包在目标系统可用性测试、生成包兼容性测试报告等场景下触发。适用于需要验证 openEuler 跨版本包兼容性、批量验证仓库包、对比不同版本系统兼容性的场景。
license: MulanPSL-2.0
compatibility: 依赖 Python 3 标准库运行编排脚本；验证目标需为 openEuler 系统并装有 dnf/curl/python3；支持 SSH 直连远端服务器（remote，默认）或本机 QEMU 虚拟机（local_vm）两种验证方式
metadata:
  author: Kunpeng DevKit
---

# openEuler 软件包跨版本兼容性验证

验证源 OS 仓库（或本地 RPM 目录）的 RPM 包能否在目标 OS 上正确安装并通过功能测试，输出 Markdown 表格报告：下载 RPM → 抽取元数据 → 安装 → 逐用例功能测试 → 成功安装的包保留（不卸载），全程自动执行并落盘报告。

## 核心原则

- **验证目标隔离**：所有安装与测试只在验证目标（远端服务器或本机 VM）上执行，不在用户本机安装任何 RPM，不修改用户本机环境
- **系统保护**：内建跳过规则，源码包、调试包与核心系统类库包本身不验证，避免降级/冲突破坏验证目标；规则定义在 `scripts/test_registry.py`，流程中不得为「凑通过」修改
- **子 agent 边界**：阶段 1、2 以子 agent 模式执行，子 agent **不直接向用户提问**，所有需用户决策的项以结构化「待确认项」写入中间文件，由主 agent 在阶段 3 统一提问
- **一次性信息收集**：所有需要用户提供的信息（连接信息、源仓库、验证范围等）**在阶段 3 一次性问清楚**，不在后续流程中反复打断用户；仅阻塞性问题（阶段 5）例外
- **功能用例必做**：带可执行文件的包在安装测试前**必须**由主 agent 设计功能用例并登记 `SPECIFIC`；通用用例只检查「已安装、文件在、命令能找到」，不能作为功能可用的结论依据
- **成功安装不卸载**：验证通过的包保留在验证目标上，以便下游包的精确版本依赖直接满足
- **配置单一来源**：验证环境配置只来自 `assets/vm_config.yaml`，`OE_VM_*` 环境变量临时覆盖且优先级更高；脚本统一通过 `OE_WORK_DIR` / `OE_REPORTS_DIR` 指向任务目录
- **阶段状态恢复**：每个阶段开始时，必须重新读取 `$WORK_DIR/migration-state.json`，并根据当前 phase 的 `skill_md` 重新读取对应执行文档（阶段 3 指向本 SKILL.md，按阶段 3 章节执行）。若当前阶段规划与 migration-state.json 记录的状态不一致，一律以 migration-state.json 中的状态为准

---

## 整体流程

> 阶段 1（环境检测与准备，子 agent）→ 阶段 2（包清单获取与依赖分析，子 agent）→ 阶段 3（汇总待确认项，等待用户回复）→ 阶段 4（RPM 安装与功能测试）→ 阶段 5（失败分析与用例补充循环）→ 阶段 6（验证总结报告）

> **关键约束**：
> - 阶段 3 确认闸门：待确认项汇总后暂停等待用户回复，**未获得用户明确确认前不进入阶段 4**
> - 阶段 1、2 **只检测、只分析**：不在验证目标上安装/卸载软件、不删除文件、不改写配置（`remote` 模式 SSH 探测一律加 `OE_VM_KEY_AUTH=false`）
> - 阶段 4 内部**先设计后执行**：必须先完成功能用例设计（rpm-install-test.md 第 2 节）并产出 `$WORK_DIR/reports/test_case_design.md`，才可运行 `verify.py`
> - 阶段 5 **只补充功能用例并重跑**，不为让用例通过而修改验证目标系统或跳过规则；阻塞性问题必须向用户提问
> - 阶段 4-6 的脚本调用统一先执行 `export OE_WORK_DIR=$WORK_DIR OE_REPORTS_DIR=$REPORTS_DIR`（见「报告目录约定」）

---

## 工作目录约定

**在开始任何操作前，先确定任务目录并创建统一工作目录**。任务根目录固定为 `/opt/kunpeng-migration/migration_verification/rpm-consistency-analysis/tasks`，每次验证都在这之下创建独立的 `taskId` 子目录；验证全程只在任务目录内进行。

```bash
TASKS_ROOT=/opt/kunpeng-migration/migration_verification/rpm-consistency-analysis/tasks
PACKAGE_SOURCE=<源 RPM 仓库 URL 或本地 RPM 目录绝对路径>
# 仓库模式：TASK_ID="<源版本>-to-<目标版本>-<YYYYMMDD-HHMMSS>"（如 openEuler-22.03-LTS-SP4-to-24.03-LTS-20261130-153000）
# 本地目录模式：TASK_ID="<目录名>-<YYYYMMDD-HHMMSS>"（如 rpms-20261130-153000）
TASK_ID="<包来源标识>-$(date +%Y%m%d-%H%M%S)"   # 同名目录已存在时追加 -2、-3
WORK_DIR="$TASKS_ROOT/$TASK_ID"
mkdir -p $WORK_DIR/{reports,downloads,logs}
```

> `taskId` 规则：`<包来源标识>-<YYYYMMDD-HHMMSS>`。仓库模式的包来源标识取 `python3 scripts/vm_config.py` 输出 `source.name` / `target.name`（空格与点替换为 `-`）组成 `<源版本>-to-<目标版本>`；本地目录模式取目录名。同一秒重复时追加 `-2`、`-3` 兜底。`taskId` 同时写入 `migration-state.json` 的 `task_id` 字段，压缩恢复或中断重跑时以它为准。

| 目录 | 用途 |
|------|------|
| `reports/` | 环境检测报告、包计划报告、待确认项清单、用户决策、失败分析、批次报告目录 `batch_<N>/`，以及**最终展示产物** `verification_summary_report.md`、`report_summary.md` |
| `downloads/` | 预留：本地抓取的包清单/元数据备份 |
| `logs/` | 验证目标探测日志、编排器输出日志 |

## 报告目录约定

批次报告目录 `REPORTS_DIR=$WORK_DIR/reports/batch_<N>`（默认 `batch_1`；需要新批次时递增，替代脚本自带的 `--new-run`）。所有脚本调用前统一：

```bash
export OE_WORK_DIR="$WORK_DIR" OE_REPORTS_DIR="$REPORTS_DIR"
```

`vm_config.resolve_reports_dir()` 在 `OE_REPORTS_DIR` 为绝对路径时直接使用、不读写会话标记文件；`packages.py fetch` 的 `packages.json`、`packages.py catalog` 的 `catalog.json`、`verify.py` 三个子命令的 `report_<包名>.md` / `results_<包名>.json` 全部落在 `$REPORTS_DIR`；`gen_summary.py --out "$WORK_DIR/reports/report_summary.md"` 生成的汇总报告落在 `$WORK_DIR/reports/`，其中指向逐包报告的链接为相对路径 `batch_<N>/report_<包名>.md`。独立运行脚本（不经本流程）时仍使用工作目录下的时间戳目录 `reports_YYYYMMDD_HHMM/`（此时汇总报告与逐包报告同目录）。

## 任务复用（启动时检查）

创建工作目录前，扫描 `$TASKS_ROOT/*/migration-state.json`：若存在 `package_source` 与本次包来源相同、且仍有 phase 未 `completed` 的任务，询问用户「继续 taskId=`<id>`（保留已有进度）/ 新建任务」。选择继续时沿用该 `taskId` 与 `WORK_DIR`（`REPORTS_DIR` 从 phase 2 的 `detail.reports_dir` 读取），从第一个未 `completed` 的阶段恢复；选择新建时按上述规则生成新 `taskId`。

---

## 验证状态文件（migration-state.json）

流程启动时（工作目录创建后、阶段 1 开始前），主 agent 创建 `$WORK_DIR/migration-state.json`，此后作为整个验证流程的唯一状态载体（目标保存 + 阶段跟踪 + 时长统计来源 + 压缩恢复依据）。**创建时必须以 [assets/migration-state-template.json](assets/migration-state-template.json) 为模板**，status 取值：`pending` / `in_progress` / `completed` / `aborted`。

结构（JSON）：

- `task_id`：本次验证任务目录名（创建时填入，任务复用与压缩恢复时以此定位 `WORK_DIR`）
- `package_source`：源 RPM 仓库 URL 或本地 RPM 目录绝对路径（用于识别同一来源的未完成任务）
- `work_dir`：工作目录绝对路径（创建时填入）
- `overall_goal_description`：一句话描述本次验证任务，须注明源版本、目标版本与验证范围，创建时从用户任务描述提炼
- `skill`：`main_skill_md`（主 SKILL 路径）
- `timeline[]`：全部 6 个阶段的起止时间记录，每项含 `id`（阶段编号 1-6）、`name`、`start_time`、`end_time`，时间字段统一在此结构体维护
- `phases[]`：跟踪全部 6 个阶段，每个 phase 含 `id`（与 `timeline[]` 阶段编号一致：1 / 2 / 3 / 4 / 5 / 6）、`name`、`goal`、`skill_md`（该阶段执行文档路径）、`status`、`detail`；仅 phase 5（失败分析与用例补充循环）另含 `steps[]` 字段预留（承载循环内部子步骤，暂不启用），其余 phase 无此字段

时间记录：所有 `start_time` / `end_time` 格式均为 `YYYY-MM-DD HH:MM:SS`，未开始/未结束时为 `null`。阶段 1-6 各阶段开始/结束时，写入 `timeline[]` 对应项（`id` 即阶段编号）的起止时间。

更新规则：创建状态文件时，6 个 phase 的 `status` 均为 `pending`。每个阶段开始时，将对应 phase 置为 `in_progress` 并写入 `timeline[]` 的 `start_time`；正常完成时，将对应 phase 置为 `completed` 并写入 `end_time`。阶段 3 等待用户回复期间保持 `in_progress`。阶段 2 完成时把 `REPORTS_DIR` 记入 phase 2 的 `detail.reports_dir`；阶段 4 完成时更新 `detail`（计划包数、已出报告数、通过/失败数、跳过数）；阶段 5 每轮分析后更新 `detail`（累计轮次、补充用例数、仍未通过数）。若某 phase 因人工介入中止，`status` 记为 `aborted`。

**压缩检测闸门（每个 phase 开始前强制执行）**：主 agent 读取 migration-state.json 并核验两项——`phases[]` 含且仅含 `id` 1-6 的六个阶段，并与 `timeline[]` 及 SKILL.md 阶段定义一一对应；当前待执行 phase 与实际流程一致。任一不符即判定上下文已被压缩，**必须重新读取 SKILL.md 及当前阶段 `skill_md` 指向的执行文档后再继续，不得凭记忆执行**。核验通过后，将当前阶段名、步骤、累计进度打印到输出头部，再执行阶段操作。

---

## 子 agent 待确认项输出契约

阶段 1、2 子 agent 把需用户决策的项按本契约写入中间文件（子 agent 边界与调起方式见「核心原则」与文末「调起约定与跨助手适配」）。

| 阶段 | 中间文件路径 | 内容 |
|------|------------|------|
| 阶段 1 | `$WORK_DIR/reports/stage_1_pending_items.md` | 环境检测冲突项（连接、架构、工具、磁盘、公钥写入等） |
| 阶段 2 | `$WORK_DIR/reports/stage_2_pending_items.md` | 包清单与依赖分析冲突项（范围、`verify.py` 子命令、跳过、核心类库依赖等） |

### 待确认项格式（YAML 风格代码块）

每条待确认项为一个 YAML 代码块，便于主 agent 解析。**问题措辞面向非专业用户**，question 必须回答三件事：检测到了什么、对验证有什么影响、需要用户决定什么；options 每项说明选择后的后果，并标注推荐项：

```yaml
- id: env_ssh_unreachable            # 全局唯一，env_ 前缀=阶段1，pkg_ 前缀=阶段2
  category: 环境检测                # 环境检测 / 包清单与依赖分析
  question: "无法通过 SSH 连接到验证目标 10.0.0.8:22（RPM 包要安装到这台机器上做测试）。如何处理？"
  options:
    - id: fixed
      label: "我已修正连接信息，重新检测（推荐）"
      description: "重新执行阶段 1 检测"
    - id: abort
      label: "中止"
      description: "终止验证流程"
  context: "决策依据：ssh 10.0.0.8:22 连接超时（30s）；当前 ssh.host=10.0.0.8 ssh.port=22"
  priority: P1                      # 可选，仅阶段2，P0/P1/P2/P3
```

### 输出规则

1. 无待确认项时文件标注「无待确认项」（主 agent 据此跳过提问）；用户回复由主 agent 写入 `$WORK_DIR/reports/user_decisions.txt`
2. 各阶段的待确认项场景表与填写示例见对应子 Skill 文档

---

## 阶段 1：环境检测与准备（子 agent）

> 以子 agent 模式执行 [environment-prepare.md](environment-prepare/environment-prepare.md)（`description: "阶段1-环境检测与准备"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_1_pending_items.md`（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：确认本机工具、验证目标（SSH / OS / 架构 / dnf·curl·python3 / 磁盘）与 RPM 来源（仓库可达且架构一致，或本地目录含 `*.rpm`）具备验证条件，输出环境检测报告到 `$WORK_DIR/reports/environment_check_report.md`，并输出待确认项清单。

**阶段 1 执行边界**：主 agent 拉起子 agent 前执行「压缩检测闸门」，将 phase 1 置为 `in_progress`，并写入 `timeline[]` 阶段 1 的 `start_time`；**阶段 1 完成后**（子 agent 返回），将 phase 1 置为 `completed` 并写入 `end_time`，再读取待确认项清单，直接进入阶段 2（待确认项在阶段 3 统一提问）。

**待确认项场景**（详见 environment-prepare.md）：验证目标 SSH 连不上 / 目标机缺少 dnf·curl·python3 / 目标机非 openEuler 或架构与源仓库不一致 / 源仓库不可达 / 本地目录未配置或无 `*.rpm` / `key_auth=true` 首次运行需写入公钥 / local_vm 模式无 QEMU 或启动失败 / 磁盘可用空间低于阈值。

---

## 阶段 2：包清单获取与依赖分析（子 agent）

> 以子 agent 模式执行 [package-plan.md](package-plan/package-plan.md)（`description: "阶段2-包清单获取与依赖分析"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_2_pending_items.md`（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：获取包清单（仓库模式 `packages.py fetch` → `packages.json`，`packages.py catalog` → `catalog.json`；本地目录模式枚举 `*.rpm`），应用跳过规则，识别依赖核心系统类库低版本的包，形成验证计划；输出包计划报告到 `$WORK_DIR/reports/package_plan_report.md`，并输出待确认项清单。

**阶段 2 执行边界**：主 agent 拉起子 agent 前执行「压缩检测闸门」，将 phase 2 置为 `in_progress`，并写入 `timeline[]` 阶段 2 的 `start_time`；**阶段 2 完成后**（子 agent 返回），把 `REPORTS_DIR` 记入 phase 2 的 `detail`，将 phase 2 置为 `completed` 并写入 `end_time`，再读取待确认项清单，进入阶段 3（待确认项在阶段 3 统一提问）。

**待确认项场景**（详见 package-plan.md）：待测包数量较多需分批 / 仓库同一包多版本需选 `verify.py` 子命令 / 跳过清单命中用户点名的包 / 存在依赖核心类库低版本的包 / `catalog.json` 构建失败。

---

## 阶段 3：汇总子 agent 待确认项 + 等待用户确认

> **硬性约束**：本阶段**必须调用交互式提问工具阻塞等待用户真实回复**（工具映射与「不得用纯文本代替」规则见文末「调起约定与跨助手适配」）——纯文本无结构化选项、不阻塞、易被自答，会架空确认闸门。阶段 1、2 子 agent 已将待确认项写入中间文件，本阶段统一收集并提问；即使无疑问项也必须确认「是否继续」，**未获用户明确回复前不得进入阶段 4**。

### 3.1 汇总两份待确认项清单

```bash
cat $WORK_DIR/reports/stage_1_pending_items.md
cat $WORK_DIR/reports/stage_2_pending_items.md
```

合并去重后形成统一待确认清单。每条待确认项含 `id`、`category`（环境检测 / 包清单与依赖分析）、`question`、`options`。同时整理一段摘要：验证方式与目标、包来源、待测包数 / 跳过数 / 核心类库依赖提示数、拟用 `verify.py` 子命令与范围。

### 3.2 向用户提问（强制）

> 「向用户提问」= 调用交互式提问工具提交结构化 question（含 `id`/`prompt`/`options`）并阻塞，**不是在回复正文里打问句**。所有提问措辞面向不熟悉 RPM 的用户：用白话说明问题背景和影响，不堆术语；必须出现术语时（如 `dnf`、`GLIBCXX`、`debuginfo`），用括号一句话解释它是什么、对用户意味着什么。

**每个独立决策点 = 一个 question 条目**。即使全部可自动推断，也要至少追加：

```
question id="confirm_proceed"
prompt="以上是环境检测与包清单分析摘要，是否确认开始 RPM 兼容性验证？"
options:
  - id="yes"    label="确认，开始验证"
  - id="review" label="我需要先确认某些包/配置，请等待"
  - id="abort"  label="中止"
```

阶段 3 还**必须**追加一条「功能用例审核方式」（阶段 4 功能用例设计的审核闸门，见 rpm-install-test.md 第 2 节）：

```
question id="test_case_review"
prompt="安装测试前会为每个带命令的软件包设计功能测试用例（例如实际运行命令并检查输出）。设计好的用例是否需要你先审核再执行？"
options:
  - id="review"       label="执行前审核（推荐）"
  - id="run_directly" label="不用审核，直接执行"
```

> 若待确认项数量超过单次提问上限（多数助手的提问工具单次最多 4 个 question），分批提问，每批不超过 4 个。

### 3.3 等待用户回复（严格阻塞）

收到回复后：
- 将用户选择逐条记录到 `$WORK_DIR/reports/user_decisions.txt`
- 对「跳过」项记录被排除的包与原因；对「中止」立即终止流程（所有未开始 phase 记为 `aborted`）

### 3.4 登记确认结果

把需要在阶段 4 应用的变更（连接信息 / 认证方式 / 源仓库 / 本批 `--range` / 指定包 / 排除包）写入 `$WORK_DIR/reports/user_decisions.txt`，供阶段 4 第 1 节按表应用；连接信息与来源的变更通过 `OE_VM_*` / `source.mirror_base` 体现，并提示用户可用 `python3 scripts/vm_config.py` 核对生效配置。

**阶段 3 执行边界**：进入本阶段时执行「压缩检测闸门」，将 phase 3 置为 `in_progress`，并写入 `timeline[]` 阶段 3 的 `start_time`；等待用户回复期间保持 `in_progress`。

**用户确认后**，核对 migration-state.json 的 `overall_goal_description` 与阶段 3 确认结果一致（用户确认改变了验证范围时同步更新），随后将 phase 3 置为 `completed` 并写入 `timeline[]` 阶段 3 的 `end_time`，阶段 3 结束，进入阶段 4。

---

## 阶段 4：RPM 安装与功能测试

> 进入本阶段前，执行「压缩检测闸门」：读 migration-state.json、核验 phase 结构、打印状态头（当前阶段 4/6），并把 phase 4 置为 `in_progress`、写入 `timeline[]` 阶段 4 的 `start_time`。

> **必须立即读取 [rpm-install-test/rpm-install-test.md](rpm-install-test/rpm-install-test.md) 获取完整执行步骤。**

**本阶段目标**：先为计划内每个带可执行文件的包设计功能用例并登记 `SPECIFIC`（产出 `$WORK_DIR/reports/test_case_design.md`），再按包来源与用户确认结果选择 `verify.py` 子命令（`all` / `files` / `local`），在验证目标上安装 RPM 并逐用例执行功能测试，落盘逐包 `report_<包名>.md` 与 `results_<包名>.json`。

**执行要点**：
- **先设计、后执行**：功能用例设计（rpm-install-test.md 第 2 节）是本阶段的必做前置步骤，未完成不得运行 `verify.py`。计划内每个包须为「已设计」或「保留通用用例（附原因）」二者之一
- **审核闸门**：功能用例的审核方式按阶段 3 用户的选择执行——「执行前审核」时，把设计清单展示给用户并用交互式提问工具阻塞等待确认；「直接执行」时不暂停。该选择记录在 `$WORK_DIR/reports/user_decisions.txt`
- 脚本调用前统一 `export OE_WORK_DIR=$WORK_DIR OE_REPORTS_DIR=$REPORTS_DIR`
- `verify.py` 的三个子命令均支持 `remote` 与 `local_vm`，连接配置完全一致；编排器已完成即跳过（断点续传），`--force` 强制重做
- 已登记 `SPECIFIC` 的包只执行其中的用例；未登记的包（仅库/文档等无可执行文件，或无法确认安全用法）由编排器自动生成通用用例（用例约定见 [references/test-case-conventions.md](references/test-case-conventions.md)）
- 跳过规则与核心类库依赖处理（跳过验证 / 仅提示并预装目标 OS 系统库）见 [references/core-lib-skip-rules.md](references/core-lib-skip-rules.md)

**阶段 4 完成后**，更新 phase 4 的 `detail`，把 phase 4 置为 `completed`、写入 `timeline[]` 阶段 4 的 `end_time`，进入阶段 5。

---

## 阶段 5：失败分析与用例补充循环

> 进入本阶段前，执行「压缩检测闸门」：读 migration-state.json、核验 phase 结构、打印状态头（当前阶段 5/6 及未通过包数），并把 phase 5 置为 `in_progress`、写入 `timeline[]` 阶段 5 的 `start_time`。phase 5 每轮分析后更新 `detail`（累计轮次、补充用例数、仍未通过数）；`steps[]` 字段保留用于承载循环内部子步骤，暂不启用。

> **必须立即读取 [failure-analysis/failure-analysis.md](failure-analysis/failure-analysis.md) 获取完整执行步骤。**

**本阶段目标**：分析 `install_failed` / `test_failed` / `partial` / `timeout` / `no_tests` / `disk_full` / `corrupt` 等未通过包，区分「用例设计不足」与「真实兼容性问题」，为前者补充功能用例（登记 `SPECIFIC`；阶段 4 中「保留通用用例」的包此时可利用已安装命令的真实 `--help` 输出补充设计）并 `--force` 重跑，直到全部处理完毕或转人工介入。

**失败处理优先级（两级查询，详见 failure-analysis.md 第 2 节）**：
- **第 1 级**：查 failure-analysis.md 内的「失败原因速查表」（扁平关键字表，扫描快），命中则按「处置」列执行
- **第 2 级**：速查表未命中时，查 [references/package-verify-guide.md](references/package-verify-guide.md)（用例命令配方、LLM 辅助设计用例、安装与结果判定注意事项）与 [references/test-case-conventions.md](references/test-case-conventions.md)
- **阻塞性问题**：验证目标磁盘满 / 失联、大批包同根因 `install_failed`、需改动跳过规则或验证目标系统时，停止自动处理并**必须向用户提问**
- **数据文件缺失**（`packages.json` / `catalog.json`）：回到阶段 2 重新获取，不得跳过

**阶段 5 处理完毕后**，把 phase 5 置为 `completed`、写入 `timeline[]` 阶段 5 的 `end_time`，进入阶段 6（用户选择中止时 phase 5 记为 `aborted`，仍进入阶段 6 出报告）。

---

## 阶段 6：验证总结报告

> 进入本阶段前，执行「压缩检测闸门」：读 migration-state.json、核验 phase 结构、打印状态头（当前阶段 6/6），并把 phase 6 置为 `in_progress`、写入 `timeline[]` 阶段 6 的 `start_time`。

> **必须立即读取 [verification-summary/verification-summary.md](verification-summary/verification-summary.md) 获取完整执行步骤。**

**本阶段目标**：汇总整个验证过程，运行 `gen_summary.py` 生成 `report_summary.md`（环境信息 / 总体结论 / 全量汇总表 / 安装失败清单 / 跳过验证清单），生成结构化总结报告；各阶段执行时长**从 migration-state.json 的 `timeline[]` 各项 `start_time`/`end_time` 读取**。

**触发条件**：
- 阶段 5 处理完毕（含仍有未通过包——未通过是合法的验证结论）→ 生成完整总结报告
- 用户中止 → 生成报告并标注未完成阶段

**报告保存路径**：两份最终展示产物均保存在 `$WORK_DIR/reports/` 下——`verification_summary_report.md`（总结报告）与 `report_summary.md`（`gen_summary.py --out` 生成的汇总报告）。两份报告内指向逐包验证报告的链接**必须**为相对路径 `batch_<N>/report_<包名>.md`，且目标文件存在。

**报告生成后**：把 phase 6 置为 `completed`、写入 `timeline[]` 阶段 6 的 `end_time`（全流程 closed），按 verification-summary.md「输出要求」的固定格式向用户输出最终回复。

---

## 子 Skill

本主 Skill 包含以下子模块，阶段 1、2 为子 Skill（以子 agent 模式执行，含完整方法与输入/输出契约，由主 agent 拉起子 agent），阶段 4、5、6 为子 Skill（由主 agent 直接调用）：

| 子模块 | 入口文件 | 用途 |
|----------|----------|------|
| `environment-prepare` | [environment-prepare.md](environment-prepare/environment-prepare.md) | 阶段 1 子 Skill：本机工具、验证目标、RPM 来源、磁盘检测（含验证方式/认证方式说明、待确认项格式与场景） |
| `package-plan` | [package-plan.md](package-plan/package-plan.md) | 阶段 2 子 Skill：包清单获取、元数据目录、跳过规则、核心类库依赖提示、验证计划（含 `--range` 说明、`verify.py` 子命令对比） |
| `rpm-install-test` | [rpm-install-test.md](rpm-install-test/rpm-install-test.md) | 阶段 4 子 Skill：功能用例设计（必做前置）、`verify.py` 三个子命令用法、每包验证流程、报告完整性核对、示例 |
| `failure-analysis` | [failure-analysis.md](failure-analysis/failure-analysis.md) | 阶段 5 子 Skill：失败原因速查表、两级查询、用例补充重跑循环、阻塞性问题提问 |
| `verification-summary` | [verification-summary.md](verification-summary/verification-summary.md) | 阶段 6 子 Skill：汇总报告与总结报告生成、各阶段时长统计、最终回复格式 |

> 各子 Skill 引用的文档（references / scripts / assets）由子 Skill 自行管理，详见对应子 Skill 文档。

## 目录结构

```
rpm-consistency-analysis/
├── SKILL.md                 # 本文件（编排器：流程、状态、契约）
├── prompt.md                # Prompt 模板（常见场景，复制即用）
├── assets/
│   ├── vm_config.yaml       # 验证环境配置（SSH/QEMU/镜像源/源OS/目标OS）← 唯一配置来源
│   └── migration-state-template.json  # 状态文件模板
├── environment-prepare/ package-plan/ rpm-install-test/ failure-analysis/ verification-summary/   # 阶段 1/2/4/5/6 子 Skill
├── references/
│   ├── test-case-conventions.md  # 测试用例编写约定（新增/修改用例时按需阅读）
│   ├── core-lib-skip-rules.md    # 核心系统类库跳过与依赖处理规则（按需阅读）
│   └── package-verify-guide.md   # 详细参考：本机 VM 管理、用例命令配方、排错
└── scripts/
    ├── vm_config.py         # 配置加载器（标准库 YAML 子集解析 + 环境变量覆盖）+ 报告目录解析
    ├── vm.py                # SSH/SCP 执行器（pty 处理密码；key_auth=true 密钥认证，=false 密码直连）+ 本机 VM 生命周期管理（start/stop/status/wait-ssh，仅 local_vm）
    ├── remote_runner.py     # 运行于验证目标：下载→安装→测试→保留，输出 JSON
    ├── verify.py            # 验证编排器，三个子命令：all 按包名去重+分组（report_<包名>.md）/ files 逐RPM文件（report_<file_stem>.md）/ local 上传本地*.rpm到验证目标（report_<file_stem>.md）
    ├── packages.py          # 两个子命令：fetch 抓取仓库RPM列表（输出 packages.json）/ catalog 构建RPM元数据目录（输出 catalog.json）
    ├── gen_summary.py       # 汇总报告生成
    └── test_registry.py     # 测试用例注册表 + 跳过规则 + 分组
```

## 配置速查

- 跨架构/其它版本：修改 `assets/vm_config.yaml` 的 `source`/`target` 段与 `mirror_base`（需与验证目标架构一致）。
- 切换验证方式：改 `mode: remote` ↔ `local_vm`（或环境变量 `OE_VM_MODE`）。
- 切换 SSH 认证方式：改 `ssh.key_auth: true` ↔ `false`（或环境变量 `OE_VM_KEY_AUTH`；`false` 仅 remote 模式可用）。
- 换虚拟机/改端口/换镜像：直接改 `assets/vm_config.yaml`（`ssh` 段与 `vm` 段），无需改代码。
- 查看生效配置：`python3 scripts/vm_config.py`（JSON，含 mode）；`OE_VM_*` 环境变量优先级高于 yaml。
- Prompt 模板见 [prompt.md](prompt.md)（远端服务器验证、本机 VM、全量批量、本地 RPM 目录验证等），复制并替换 `<...>` 占位符即可使用。
- 详细设计见 [references/package-verify-guide.md](references/package-verify-guide.md)。

---

## 调起约定与跨助手适配

本 Skill 的阶段 1、2 以**子 agent** 模式执行（阶段 1 用 environment-prepare.md、阶段 2 用 package-plan.md 作为提示词模板）。为支持不同编程助手，调起方式与工具调用统一采用语义描述，具体 API 按运行环境映射。

### 子 agent 调起语义

主 agent 读取对应子 Skill 的入口文档，把已知的路径/来源变量（`PACKAGE_SOURCE` / `WORK_DIR` / `SKILL_DIR`，阶段 2 另传 `REPORTS_DIR`）传入后，**作为提示词拉起一个独立上下文的子 agent 执行**。子 agent 在自己的上下文里完成检测/分析，把报告与待确认项写入中间文件，最终向主 agent 返回摘要。

**子 agent 边界（重要）**：子 agent **不向用户提问**——所有需用户决策的项一律按「子 agent 待确认项输出契约」写入中间文件，由主 agent 在阶段 3 统一提问。这条边界是阶段 1、2 的核心约束：避免子 agent 在独立上下文里打断用户、也避免主 agent 漏收待确认项。正文各阶段不再重复此约束，统一以本节为准。

### 各助手映射（示例，可扩展）

| 编程助手 | 子 agent 调起方式 | 读取文件 | 写入文件 | 执行 shell 命令 | 向用户提问（必须用此工具，不得以纯文本代替） |
|---|---|---|---|---|---|
| Claude Code | Agent 工具（`subagent_type: general-purpose`） | Read | Write | Bash | `AskUserQuestion`（阻塞，headless 可用） |
| OpenCode | `task` 工具 | read | write | bash | question |
| CatPaw IDE | `task` 工具（`subagent_type` / `prompt` / `description`） | `read_file` | `write` | `run_terminal_cmd` | `AskQuestion` |

> 本 Skill 正文及 agent 模板中一律用「读取文件 / 写入文件 / 执行 shell 命令 / 向用户提问」等语义动词表述，运行时请按下表映射到你所用助手的对应工具。其中「向用户提问」是唯一可能被纯文本输出"假装"完成的动作——**必须落到上表工具，不得用回复正文代替**。
