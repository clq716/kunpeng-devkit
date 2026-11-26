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
- **普通 Go Plan 9 汇编迁移以目标机性能优化为第一优先级**。存在此类源码时，按迁移范围逐入口评估向量化，已有可编译实现也作为基线参与同入口实测比较。规则：
  - 三库（原子库/算子库/算子优化库）覆盖且能等价实现、符合目标 SVE 特性的区域：生成 SVE 候选、接入真实入口、做功能验证与同入口实测，性能最优者交付。
  - 三库未覆盖的内核：该入口保持现状（纯 Go 或既有实现），登记算子匹配报告与算子库 backlog；库补充后回阶段 4 二轮。
  - 候选仅来自三库（原子替换/优化库模板渲染）；助记符用项目 Go 所支持的形式，缺失实际形式时使用经独立编码核验的 `WORD`。
  - 语义等价、ABI、访存边界、CPU 特性分派与回退是候选的实现与验收条件。存在 Plan 9 汇编的项目按性能敏感项目对待，流程自动选择性能最优交付形态；纯 Go 作为回退基线与择优对照。CGO 的 SIMD 决策独立于此，仍由用户确认。
- **原始源码只读，补丁交付**。六个阶段及委托任务均不得修改 `SOURCE_ROOT` 的源码、配置或 Git 状态。修改、生成、编译和验证在 `WORK_DIR` 内的独立副本完成。阶段 6 校验原始源码后交付补丁，详见[原始源码隔离与补丁交付](references/migration-workspace.md)。
- **SKILL_DIR 修改须显式授权**：阶段 4/5 期间如需修改 SKILL_DIR 内的管线脚本（如 pipeline bug 修复），必须在 fix_history 登记修改文件、原因、授权来源；未经登记的 SKILL_DIR 变更视为违规。
- **内容通用（原则一）**：Skill 内的逻辑对任意待迁移项目通用。领域知识（压缩/哈希等算子族）可以入库；具体项目的包路径、目录布局、基准名、服务器地址只作为证据出处注明，进入执行路径即为违规。
- **Skill 不含自测（原则二）**：Skill 内只保留面向待迁移项目的生产逻辑与验证门禁；针对 Skill 自身的任何验证、测试、性能测试内容一律置于 Skill 之外。
- **资产默认正确（原则三）**：脚本与资产按正确直接应用，流程中不做资产级提前验证与过度测试；正确性由阶段 5 对最终产物的正常测试裁决。测试失败时：记录生成该产物的脚本逻辑与资产（配方路线看 compose-result 的 lineage，组件路线看 candidate.json 的模板摘要），登记后手工更正最终结果。
- **参考表述高效（原则四）**：约束语义指向明确、一步到位；规则变更直接改写原句，避免层叠补丁式追加与"否定之否定"句式。
- **扫描、统计与范围确认排除非源码目录**。版本库元数据（`.git/.svn/.hg`）、AI 智能体/编程助手目录（`.zcode/.opencode/.claude/.cursor` 等）、IDE 状态（`.idea/.vscode`）与依赖工具缓存（`node_modules/__pycache__` 等）**不复制进副本、不读取、不扫描、不统计、不入迁移范围**；磁盘估算、依赖盘点、DevKit 扫描、CPG 出图、范围确认一律按排除清单执行。清单唯一权威为 `scripts/migration_workspace.py` 的 `EXCLUDED_DIRS`（副本复制与基线摘要由其强制），完整约束见[原始源码隔离与补丁交付](references/migration-workspace.md)。`vendor`/`testdata`/`.gitmodules`/`.github` 属项目内容不在排除之列；排除目录内发现疑似业务源码时登记待确认项，不得静默丢弃。
- **子 agent 边界**：阶段 1、2 以子 agent 模式执行，子 agent **不直接向用户提问**，所有需用户决策的项以结构化"待确认项"写入中间文件，由主编排在阶段 3 统一提问
- **一次性信息收集**：所有需要用户提供的信息**在阶段 3 一次性问清楚**，不在后续流程中反复打断用户
- **子仓库优先**：存在私有模块依赖时，优先推动子仓库完成 Kunpeng 适配后再编译主仓库
- **普通 Plan 9 的算子迁移**按[代码属性图与规则工作流](references/plan9-operator-workflow.md)执行。阶段 2 仅登记汇编文件清单（名称、大小、有无 arm64 对应物），阶段 3 确认迁移范围，阶段 4 在 DevKit 扫描后以 CPG 精确登记入口并生成和接入候选，阶段 5 验证全部迁移入口并实测算子候选，阶段 6 记录选型及未完成项。
- **avo 生成源分流（与所有生成器产物统一）**：项目内存在以 Go 程序生成 Plan9 汇编的生成器源文件（avo 形态）时，按 [avo 生成链迁移参考](source-migration-scan/references/avo-generation.md) 处理——**生成器产物的分类由生成链决定，不由 `.s` 后缀决定**。阶段 3 先由用户确认这些源文件能否生成 arm64，再选择路线（avo 再生成 / 算子匹配）：选 avo 的内核其生成与再生成只能经该生成器、不手改产物、不进 CPG/算子流程；选算子的按原流程。其余手写 Plan9 内核不受该选择影响，仍按全局性能原则走算子路线。
- **Go Plan9 参考由阶段 4 按需加载**：汇编迁移参考归属 [源码迁移扫描与适配](source-migration-scan/SKILL.md)，由其 4.2.2 在选择方案或改写前读取；主控启动和阶段 2 不加载全文，阶段 5 使用阶段 4 的改造记录与验证计划，需要补充技术核查时返回 4.2.2。
- **SIMD Plan 9 由算子路线统一覆盖**：阶段 2 仅登记汇编文件的名称、大小和有无 arm64 对应物（**不读汇编内容**）；阶段 4 CPG 提取检出 SIMD 指令（SSE2 及以上）时自动触发算子路线——性能优先全局约束，不经用户确认；4.2.2 的算子流程统一处理（含 SIMD 前置 P0 门禁、内核分派矩阵、SVE/NEON 双候选约束，见 [plan9-operator-workflow](references/plan9-operator-workflow.md)）；其性能择优闭环在阶段 5 Go 汇编专项验证中执行。Go 汇编的 SVE 决策与 CGO 的 `SIMD_STRATEGY` 决策相互独立，不影响 4.2.3 常规流程。
- **内核路线决策矩阵预置（禁止逐项提问）**：具体内核选 NEON/SVE/等价映射/保持 Go 的决策，由源码迁移扫描的算子流程「SIMD 前置门禁（P0）与内核分派」节按**检测属性**预置（串行位流依赖→NEON、硬件哈希指令→逐指令映射、变长批量吞吐→SVE、已有 arm64 资产→SVE 转换）；阶段 3 仅做**一次性总体确认**（主攻瓶颈 + 分派表），不再逐内核问用户。交付必须附端到端 benchstat，禁止只拿微基准交付（历史实测教训：全部微基准择优采纳，端到端仅 +0.8%）。
- **阶段 4 候选准备可并行**：多内核迁移时，主编排在源档选择与配方判定完成后，可按入口×配方组拉起并行子 agent 执行候选生成/WORD/对拍（任务卡下发统一推导的语义参数，子 agent 不写 PROJECT_ROOT）；集成接线保持串行（硬约束 10）。分派协议与边界见工作流「阶段 4 并行分派」。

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

每条待确认项为一个 YAML 代码块，便于主编排解析：

```yaml
- id: env_go_version              # 全局唯一，env_ 前缀=阶段1，dep_ 前缀=阶段2
  category: 环境检测               # 环境检测 / 依赖分析
  question: "项目需要 Go 1.21，ARM 已安装 Go 1.19，如何处理？"
  options:
    - id: install_required
      label: "安装项目指定版本 Go 1.21"
    - id: use_installed
      label: "使用已安装版本 Go 1.19"
    - id: abort
      label: "中止"
  context: "项目 go.mod 中声明 go 1.21；arm64 go version 输出 go1.19"  # 可选，决策依据
  priority: P1                     # 可选，仅阶段2，P0/P1/P2/P3
```

### 输出规则

1. 无待确认项时文件标注"无待确认项"（主编排据此跳过提问）；**环境全部就绪同样写"无待确认项"——"是否继续"由阶段 3 的 `confirm_proceed` 总确认覆盖，不重复确认**。用户回复由主编排写入 `$WORK_DIR/reports/user_decisions.txt`
2. **命中 `kunpeng_confirmed.md` 的依赖不生成待确认项**：改为写入待切换清单（stage_2_switch_list.md）

---

## 阶段 1：环境检测与准备（子 agent）

> 以子 agent 模式执行 [environment-prepare/SKILL.md](environment-prepare/SKILL.md)（`description: "阶段1-环境检测与准备"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_1_pending_items.md`（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：确认 Kunpeng 环境具备编译条件（Go 工具链、CGO 的 C 编译器、构建工具），输出环境检测报告到 `$WORK_DIR/reports/environment_check_report.md`，并输出待确认项清单到 `$WORK_DIR/reports/stage_1_pending_items.md`。

**阶段 1 完成后**：读取待确认项清单，直接进入阶段 2（待确认项在阶段 3 统一提问）。

**待确认项场景**（每个冲突项 = 一条待确认项，子 agent 写入中间文件而非直接提问）：

| 检测场景 | 问题示例 |
|---|---|
| 项目 go.mod 要求 Go X.Y，已装版本**均低于** X.Y（多版本共存自动取最高，≥ 即匹配不询问；GOTOOLCHAIN 自动切换也不询问） | `"项目需要 Go X.Y，ARM 已安装版本均低于 X.Y，如何处理？"` 选项：安装项目指定版本 / 使用已安装版本 / 中止 |
| CGO 项目需要 C 交叉编译器但未安装 | `"项目使用 CGO，ARM 需 gcc/aarch64-linux-gnu-gcc，未检测到，如何处理？"` 选项：安装 C 编译器 / 中止 |
| Bazel 项目要求 X.Y，Kunpeng 已装 X'.Y' | `"Bazel 项目需要 X.Y，ARM 已安装 X'.Y'，如何处理？"` 选项：安装项目指定版本 / 使用已安装版本 / 中止 |
| Blade 版本不支持 arm64 | `"Blade 版本过旧不支持 arm64，需要升级，是否确认？"` 选项：确认升级 / 中止 |
| 磁盘可用空间低于阈值 | `"项目代码 X MB，估算所需空间 Y GB，当前可用 Z GB，如何处理？"` 选项：更改产物落盘地址到空间充足的分区 / 中止 |

---

## 阶段 2：依赖分析与 Kunpeng 静态兼容性评估（子 agent）

> 以子 agent 模式执行 [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md)（`description: "阶段2-依赖分析与ARM静态兼容性评估"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_2_pending_items.md`；命中 `kunpeng_confirmed.md` 的依赖写入 `$WORK_DIR/reports/stage_2_switch_list.md` 待切换清单（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：依据已有文件和只读元数据，静态评估项目外部依赖（Go 模块依赖 + CGO 的 C 依赖）的 Kunpeng 兼容性，输出依赖分析报告、待确认项清单与待切换清单；证据不足可保留“未知/待验证”，不以编译或运行成功作为阶段完成条件。

**阶段 2 执行边界**：必须将 [依赖分析的执行边界](dependency-analysis/SKILL.md#阶段-2-执行边界强制独立调用同样适用) 一并传入子 agent：仅静态分析和报告，不执行任何临时构建、编译、链接、代码生成、测试或运行探针，不通过脚本、其他 Skill 或子 agent 间接执行；在 `/tmp`、工作目录或源码副本中操作也不例外。缺证据时记录后续阶段待办，不提前调用阶段 4/5 子流程补齐结论。主编排收到报告后检查未验证项与越界披露，再进入阶段 3。

核对实际选用的模块、vendor 和 replace 路径；独立 C/C++ 按原流程记录。对 Sonic Native 仅记录是否存在，通过目录结构和文件名判断 JIT/SL 模式，不读取任何代码，用于后续 `asm2arm_tool` 参数选择。存在 Sonic Native 时，本阶段，仅检查 LLVM 是否需要下载、已有 LLVM/Clang 的版本与定制工具链来源等准备条件；不读取和验证任何native代码内容。结果写入依赖分析报告，需用户决策的准备项写入待确认清单，阶段 3 统一告知。

**Native 识别后的出口**：一旦确认存在 Sonic Native，直接记录“转换/生成归属：阶段 4 `asm2arm_tool`；阶段 2 已停止实现分析”，将其实现与生成物排除出后续通用内容扫描。仅从已有生成配置和非生成绑定声明确定模式；不足则填“未知”，交阶段 3/4 处理，不追查 Native/Loader 实现或转换可行性。

**avo 识别后的出口**：发现 Plan9 汇编生成器源文件（avo 形态：以 Go 程序生成 `.s`/stub 的生成器，如 `_generate/` 目录、`//go:build ignore` 生成器文件，go.mod 中的生成器依赖仅作示例性佐证、不作判定前提）时，仅登记生成器位置与其产物对应的内核文件；**能否生成 arm64 不在本阶段判定**，交由用户在阶段 3 确认。不读取生成器实现、不试编译、不跑探针，识别后停止该项深入分析。

**阶段 2 完成后**：读取待确认项清单与待切换清单，进入阶段 3（待确认项在阶段 3 统一提问，待切换清单在阶段 3.4 经用户确认后切换）。

**待确认项场景**（每个冲突项 = 一条待确认项，子 agent 写入中间文件而非直接提问）：

| 检测场景 | 问题示例 |
|---|---|
| CGO 依赖的私有 C 库无 Kunpeng 预编译包 | `"libXXX（CGO 依赖）无 Kunpeng 版本，如何处理？"` 选项：从源码编译 / 提供已有包路径 / 禁用 CGO 该模块 |
| vendor 目录中存在 x86 预编译 .so/.a | `"vendor/xxx/libarch.so 为 x86_64 架构，如何处理？"` 选项：替换为 arm64 版本 / 从源码编译 / 移除 |
| CGO 代码中使用 x86 AVX intrinsics | `"CGO 代码中使用 AVX intrinsics，ARM 如何替代？"` 选项：使用 NEON 替代 / 使用鲲鹏加速库 KSL / 禁用 SIMD 优化 |
| 私有 Go 模块仓库不确定是否支持 arm64 | `"@xxx/privatelib 是否支持 arm64 编译？"` 选项：可用 / 不确定请等待 / 跳过 |
| 依赖版本冲突（项目需求 A.B，Kunpeng 环境只有 A'.B'） | `"XXX 项目需求版本 A.B，Kunpeng 环境已有 A'.B'，如何处理？"` 选项：使用 A'.B' / 升级 / 中止 |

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

**Sonic Native 告知（存在时必须）**：读取阶段 2 依赖分析报告，在提问前向用户说明已识别的 JIT/SL 路径、LLVM 是否需要下载及 Clang 版本/工具链准备情况，并明确“阶段 2 未对 Sonic Native 运行环境进行整体验证，后续由 `asm2arm_tool` 按原模式生成并进行构建和运行验证；当前 CPU 支持 SVE 时，将同时生成并接入 NEON、SVE 两条路线”。需用户决策的准备项合并到本阶段既有提问中。

**Plan 9 跳过告知（存在时必须）**：阶段 2 依赖分析报告对三库未覆盖的入口登记了预警（状态机内核——算子流程回炉判据桶 4；NEON 无对应物——gather/scatter、逐 lane 变长移位）时，提问前向用户明示——**这些内核将跳过性能优化（保持纯 Go 官方回退）**，登记于算子匹配报告与算子库 backlog，待库补充后二轮启用；不再手写。该告知为信息同步，不新增提问项。

**avo 路线选择（存在 avo 生成源时必须）**：先请用户确认”这些 avo 源文件能否用于生成 arm64 汇编？”。可生成时向用户出示两条路线——① **avo 生成路线**：用 avo 源文件重新生成 arm64 汇编，交付快、工作量小；这些内核不进入算子优化流程，性能以 avo 产物为准（直译形态），后续可回阶段 4 二轮走算子优化；② **算子匹配路线**：基于 amd64 汇编产物，经 CPG 匹配 + recipe/骨架移植生成 arm64 逻辑，耗时更长、工作量更大，但可按 SVE 等特性重构内核，性能上限更高。不可生成或不确定时默认走算子匹配路线。确认与选择均记录到 `user_decisions.txt`，不承诺任何验证结果。

**环境部署确认（manifest 缺失或存在缺失项时必须）**：阶段 1 写入 `env_provision_missing` 待确认项（manifest 不存在或缺失工具）时，本阶段向用户出示缺失项清单并确认处置方式：

```
question id=”env_provision_missing”
prompt=”以下依赖未安装在 /opt/kunpeng-migration/：{缺失项列表}。是否由 Skill 自动下载并安装？”
options:
  - id=”install” label=”自动下载安装（推荐）”
  - id=”manual”  label=”我手动安装后重新运行预检”
  - id=”skip”    label=”跳过缺失项继续”
```

用户选择 `install` 后，在阶段 3.4 校验前执行：

```bash
bash “$SKILL_DIR/scripts/env_provision.sh” \
    --project-root “$PROJECT_ROOT” \
    --install-root /opt/kunpeng-migration \
    --install
```

部署完成后重新读取 manifest，阶段 1 报告更新为最新工具路径。用户选择 `manual` 或 `skip` 时记录到 `user_decisions.txt`，缺失工具对应的阶段 4 操作在执行时按实际可用性降级。

### 3.2 向用户提问（强制）

> 「向用户提问」= 调用交互式提问工具提交结构化 question（含 `id`/`prompt`/`options`）并阻塞，**不是在回复正文里打问句**（详见文末「调起约定与跨助手适配」）。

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
3. **校验**：切换后逐项核对分支是否真切到 Kunpeng 版（一句话提醒：切错会让后续编译错误极难排查）

> **分支切换必须用户确认**：清单记录的 ARM 分支未必与当前项目实际一致，切错会导致编译错误极难排查、迁移成本陡增——未获用户逐项确认不得执行任何切换命令。切换在阶段 3 末尾完成，阶段 4 不再涉及分支切换。

普通 Plan 9 随已确认的迁移范围交接真实入口、可用基线和 SVE 实测环境。阶段 3 的范围确认同时授权该范围内按全局规则生成并验证候选。缺少 SVE 助记符时直接发 `WORD`，无需单独确认。

**校验通过后**，阶段 3 结束，进入阶段 4。

---

## 阶段 4：源码迁移扫描与适配（严格串行）

> **必须立即读取文件 `source-migration-scan/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：在 `PROJECT_ROOT` 副本运行 DevKit 扫描发现源码 x86 专属问题，**扫描结束后**再根据报告结果完成构建系统配置适配与源码修改。

涉及独立 C/C++ 或 Native 生成物时，扫描后按 [Native 迁移参考](source-migration-scan/references/native-loader-migration.md) §2～§4 完成限域委托；仅涉及 Native 生成链时，遵循源头代码风格并保持原 JIT/SL 模式，仅通过 `asm2arm_tool` 生成 Native 产物，不分析生成代码具体逻辑。保留 NEON 路线；当前 CPU 支持 SVE 时添加工具的 SVE 参数，额外生成并接入 SVE 路线，将实际重新生成和集成证据写入既有 `fix_history.txt` / `source_changes.txt`。其余 CGO、手写 Plan9 及构建适配继续使用原流程。

avo 来源内核按阶段 3 的路线选择分流：选 avo 生成的按 [avo 生成链迁移参考](source-migration-scan/references/avo-generation.md) §4 再生成并集成，其文件不进 CPG/算子匹配；选算子匹配的维持原流程。同一路径只走一条，不双重处理。

> **硬性约束（严格串行，不可并行）**：
>
> 阶段 4 内部分为**两个不可并行的子步骤**：
>
> 1. **4.1 DevKit 扫描**（门控步骤）：必须先完成 DevKit 扫描（`-s go`）并生成报告，**在此期间不得进行任何源码或构建配置修改**
> 2. **4.2 构建配置 + 源码适配**：**必须等待 4.1 扫描结束后**，根据扫描报告的指导再开始修改。扫描报告会明确指出哪些文件存在 x86 专属问题及修改建议，直接指导 4.2 的修改范围和优先级
>
> **不可并行的原因**：DevKit 扫描结果对后续修改有**直接指导作用**——它会定位需要修改的源文件、指出问题类型（Go 汇编 x86 指令 / CGO intrinsics / build tags 缺失 / 平台特定 API 等）、给出修改建议。如果先修改再扫描，可能遗漏问题或做重复/冲突修改。因此**必须先等扫描结束、拿到报告，再开始源码和构建适配**。
>
> `which devkit` 返回空时不允许跳过扫描，必须向用户提问让其决策：手动提供安装路径 / 由 Skill 自动下载安装 / 中止（详见 source-migration-scan/SKILL.md 4.1.1）。
>
> 阶段 4 只做源码迁移扫描与适配——依赖分支切换已在阶段 3 末尾完成，此处不再切换。
>
> **DevKit 扫描报告是阶段 5 错误修复的最高优先级参考依据，路径 `$WORK_DIR/reports/devkit-*/`。**

**阶段 4 完成后**，进入阶段 5。

---

## 阶段 5：编译验证循环

> **必须立即读取文件 `sourcecode-build-verify/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：循环执行编译、测试与修复，**直到全部通过**（无次数上限），然后进入阶段 6。

**执行方式（z08 简化）**：
1. 双架构编译（arm64 + amd64）
2. 跑项目全量测试（有 noasmtest 则双配置）
3. 基准测试（3 轮自适应，方向明确即停）
4. 有失败 → 修复 → 回到 1（**循环直到正确**）

**子 agent 政策（z08 绝对化）**：阶段 3-6 **禁止创建任何子 agent**——主编排自己处理全部工作（含 LZ77 等复杂内核的分段处理）。阶段 1、2 保持子 agent（不变）。

**管线入口**：Plan 9 候选验证优先 `plan9_migrate.py run`（orchestrator 报错时降级手动+登记原因）。编译修复循环按 `sourcecode-build-verify/SKILL.md` 执行。

**Go 编译方式**（根据环境选择）：
- **ARM 原生编译**：在鲲鹏服务器上直接 `go build`（GOARCH=arm64 原生）
- **交叉编译**：在 x86 上 `GOOS=linux GOARCH=arm64 go build`（纯 Go 可直接交叉编译；CGO 需 C 交叉编译器）

**错误修复优先级（两级查询，详见 sourcecode-build-verify/SKILL.md 5.2/5.5 节）**：
- **第1级**：查 [build-error-quickfix.md](sourcecode-build-verify/references/build-error-quickfix.md) 速查表，命中则按「修复」列描述修复
- **第2级**：速查表未命中时，查 [migration-cases/](sourcecode-build-verify/references/migration-cases/) 案例库兜底

**全部通过后**进入阶段 6。因缺少目标机而未执行的验证须记录”待验证”并在总结中醒目披露。

---

## 阶段 6：迁移总结报告

> **必须立即读取文件 `migration-summary/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：汇总整个迁移过程，生成结构化总结报告，包含各阶段执行时长、修改文件清单及修改点描述、编译命令与编译产物路径、重要提示与建议；并生成 patch 文件（含源码 + 构建配置改动，排除 `.so`/`.a` 等二进制文件）供归档与跨环境应用。

**触发条件**：
- 阶段 5 编译成功且适用专项验证通过 → 正常生成完整总结报告
- 编译成功但目标机验证未执行 → 生成包含“待验证”状态、未执行项和后续要求的总结，不宣称迁移已完全验证；专项失败未解决不满足正常完成条件

仅当本次实际发生 Native 源码改造、重新生成或集成变更时，按阶段 6 子 Skill 的条件报告要求汇总对应证据；只有识别记录或无需修改时不伪造 Native 改造结果。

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

**阶段 2 派发限定**：任务目标必须写明“仅执行阶段 2 静态依赖分析，遵守该子 Skill 的执行边界；未知项写报告，完成即返回”。不得给阶段 2 子 agent 派发“确保编译通过”“验证工具链可用”或“修复直到成功”等阶段 4/5 目标。后续参考中的命令即使已被读取，也不构成本阶段的执行授权。

**子 agent 边界（重要）**：子 agent **不向用户提问**--所有需用户决策的项一律按「子 agent 待确认项输出契约」写入中间文件，由主编排在阶段 3 统一提问。这条边界是阶段 1、2 的核心约束：避免子 agent 在独立上下文里打断用户、也避免主编排漏收待确认项。正文各阶段不再重复此约束，统一以本节为准。

**长任务会话组织（实测教训）**：重迁移按阶段拆分子会话，以 `$WORK_DIR/reports/` 为唯一交接介质——阶段产物落盘、下一阶段从文件恢复，避免单会话上下文无限膨胀触发限流（实测：子 agent 单次消耗可达百万级 token）；主会话读数千行级大文件用区间与摘要读取，不整篇载入。

### 各助手映射（示例，可扩展）

| 编程助手 | 子 agent 调起方式 | 读取文件 | 写入文件 | 执行 shell 命令 | 向用户提问（必须用此工具，不得以纯文本代替） |
|---|---|---|---|---|---|
| Claude Code | Agent 工具（`subagent_type: general-purpose`） | Read | Write | Bash | `AskUserQuestion`（阻塞，headless 可用） |
| OpenCode | `task` 工具 | read | write | bash | question |
| CatPaw IDE | `task` 工具（`subagent_type` / `prompt` / `description`） | `read_file` | `write` | `run_terminal_cmd` | `AskQuestion` |

> 本 Skill 正文及 agent 模板中一律用「读取文件 / 写入文件 / 执行 shell 命令 / 向用户提问」等语义动词表述，运行时请按下表映射到你所用助手的对应工具。其中「向用户提问」是唯一可能被纯文本输出"假装"完成的动作——**必须落到上表工具，不得用回复正文代替**。
