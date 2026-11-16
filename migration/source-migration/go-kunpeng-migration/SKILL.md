---
name: go-kunpeng-migration
description: 将 Go 项目从 x86 迁移到鲲鹏，或优化已支持 arm64 的项目在鲲鹏处理器上的性能，同时保留 amd64 兼容及项目原有 Go 版本。编排环境检测、静态依赖分析、集中确认、DevKit 扫描、Plan 9 或 Native 独立迁移、运行与性能验证。适用于 go mod、Bazel、Make、Blade 及含 CGO 的项目；不用于非 Go 项目或非鲲鹏平台。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Go 项目 Kunpeng 迁移主控 Skill

## 核心原则

- **双架构兼容**：所有修改必须使项目**同时**支持 x86（amd64）和 鲲鹏架构（arm64）编译。通过 Go build tags（`//go:build arm64` / `//go:build amd64`）或构建系统约束（Bazel `select()` / Make `ifeq`）区隔，**不破坏原有 x86 能力**
- **性能优先、范围明确**：本次范围内的普通 Plan 9 函数必须进行算法与向量化评估，实际生成并测量可行的向量候选；“兼容迁移”、标量已有收益或 WORD 维护成本不能免除这些要求。统一遵循 [候选覆盖与选型](references/kunpeng-920b-performance.md#普通-plan-9-的候选覆盖与选型)；正确性、amd64 兼容和项目 Go 版本仍是硬约束。已有 arm64 和纯 Go 热点可按用户目标进入优化范围；纯 Go 回退仍须符合路线顺序和阶段 3 决策。
- **项目版本不变**：锁定项目原有 Go 版本、发行方和构建配置；不升级/降级 go.mod、toolchain、CI、Docker 或构建系统中的 Go 要求。默认验证实际项目版本，不强制 Go 1.20–1.26 七版本矩阵，允许 Go 1.16 等旧项目。按需读取 [版本能力参考](references/go-version-capabilities.md)。
- **CGO 重点关注**：Go 代码本身跨平台，但 CGO（`import "C"`）调用的 C 库和 C 代码是迁移核心痛点——需确保 C 依赖有 ARM 版本、C 代码有架构隔离
- **两条汇编路线独立**：普通 Plan 9 先检索 [模板库](references/plan9-template-library.md)，未命中时按需查询 [条件化映射语料](source-migration-scan/references/plan9-corpus-integration.md) 并组合语义代码块。模型负责完整控制流、调用、栈和数据依赖分析，外部调用、非叶函数和复杂栈帧均在迁移范围内。Native 只由 `asm2arm_tool` 生成和重新生成，生成物不得进入普通模板或 WORD 工具。
- **迁移工作目录隔离**：原项目作为读取来源。旧版快照、新版副本、验证临时文件和产物均在项目外的 `WORK_DIR` 下。所有迁移改动应用到新版副本。
- **子 agent 边界**：阶段 1、2 以子 agent 模式执行，子 agent **不直接向用户提问**，所有需用户决策的项以结构化"待确认项"写入中间文件，由主编排在阶段 3 统一提问
- **集中决策**：可预见事项在阶段 3 一次汇总，使用有范围的条件授权；阶段 4/5 命中授权直接继续，新增决策仅暂停相关路径并返回阶段 3 增量确认，不重新确认已有选择。所有其他阶段的告知/提问要求均归入这一机制。
- **子仓库优先**：存在私有模块依赖时，优先推动子仓库完成 Kunpeng 适配后再编译主仓库
- **Go Plan9 参考由阶段 4 按需加载**：汇编迁移参考归属 [源码迁移扫描与适配](source-migration-scan/SKILL.md)，由其 4.2.2 在选择方案或改写前读取；主控启动和阶段 2 不加载全文，阶段 5 使用阶段 4 的改造记录与验证计划，需要补充技术核查时返回 4.2.2。

---

## 整体流程

> **阶段 1（环境检测与准备，子 agent）** → **阶段 2（依赖分析，子 agent）** → **阶段 3（汇总子 agent 待确认项，等待用户回复）** → **阶段 4（源码迁移扫描与适配，严格串行）** → **阶段 5（编译验证循环）** → **阶段 6（迁移总结报告）**

> **关键约束**：
> - 阶段 2 完成后，进入阶段 3 暂停等待用户回复，**未获得用户明确确认前不进入阶段 4**
> - 阶段 4 内部**严格串行**：必须先完成 DevKit 扫描并拿到报告，再开始源码/构建修改，**不可并行**
> - 阶段 4 和 5 的架构特定实现使用项目版本支持的 **build tags / 文件后缀 / 构建约束**；共享改动验证两架构行为
> - Go 原生支持交叉编译（`GOOS=linux GOARCH=arm64`），编译验证可在 x86 上交叉编译或在 ARM 上原生编译

---

## 工作目录约定

**在开始任何操作前，先确定并创建统一工作目录**。工作目录默认取 **workspace 根目录的同级**。先核对解析后的工作目录与原项目路径互不包含，再创建目录。

```bash
ORIGINAL_PROJECT_ROOT=<项目绝对路径>
WORKSPACE_ROOT=<IDE工作区根目录绝对路径>
WORK_DIR="$(dirname "$WORKSPACE_ROOT")/$(basename "$WORKSPACE_ROOT")-arm-migration"
mkdir -p "$WORK_DIR"/{reports,downloads,build,logs,devkit}
```

阶段 1/2 把原项目作为子 Skill 的只读输入。阶段 3 确认后，先按 [迁移源码副本与交付](references/migration-workspace.md) 建立 `BASELINE_ROOT`、`PROJECT_ROOT` 和 `MIGRATION_BASE_REV`，再切换依赖。此后 `PROJECT_ROOT` 始终指向工作目录内的新版副本。

| 目录 | 用途 |
|------|------|
| `sources/` | 本次任务的旧版快照与新版副本 |
| `reports/` | DevKit 扫描报告、依赖分析报告、修改清单和性能证据 |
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
  category: 环境检测               # 环境检测 / 依赖分析 / 性能策略 / WORD授权
  question: "项目需要 Go 1.21，ARM 已安装 Go 1.19，如何处理？"
  options:
    - id: install_required
      label: "安装项目指定版本 Go 1.21"
    - id: provide_toolchain
      label: "提供项目原有 Go 工具链路径"
    - id: abort
      label: "中止"
  context: "项目 go.mod 中声明 go 1.21；arm64 go version 输出 go1.19"  # 可选，决策依据
  priority: P1                     # 可选，仅阶段2，P0/P1/P2/P3
```

### 输出规则

1. 无待确认项时文件标注"无待确认项"，首次阶段 3 仍执行既有迁移确认；用户回复由主编排写入 `$WORK_DIR/reports/user_decisions.txt`，不得由子 agent 自行填同意。
2. **命中 `kunpeng_confirmed.md` 的依赖不生成待确认项**：改为写入待切换清单（stage_2_switch_list.md）

---

## 阶段 1：环境检测与准备（子 agent）

> 以子 agent 模式执行 [environment-prepare/SKILL.md](environment-prepare/SKILL.md)（`description: "阶段1-环境检测与准备"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_1_pending_items.md`（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：按[硬件识别规则](environment-prepare/SKILL.md#1-收集系统环境信息)判断目标机是否为鲲鹏，分别记录 ASIMD、SVE 等指令集能力，并确认环境具备编译条件（Go 工具链、CGO 的 C 编译器、构建工具），输出环境检测报告到 `$WORK_DIR/reports/environment_check_report.md`，并输出待确认项清单到 `$WORK_DIR/reports/stage_1_pending_items.md`。

**阶段 1 完成后**：读取待确认项清单，直接进入阶段 2（待确认项在阶段 3 统一提问）。

**待确认项场景**（每个冲突项 = 一条待确认项，子 agent 写入中间文件而非直接提问）：

| 检测场景 | 问题示例 |
|---|---|
| 项目 go.mod 要求 Go X.Y，Kunpeng 已装 X'.Y' | `"项目需要 Go X.Y，ARM 已安装 X'.Y'，如何处理？"` 选项：准备项目原有版本 / 提供原工具链路径 / 中止 |
| CGO 项目需要 C 交叉编译器但未安装 | `"项目使用 CGO，ARM 需 gcc/aarch64-linux-gnu-gcc，未检测到，如何处理？"` 选项：安装 C 编译器 / 中止 |
| Bazel 项目要求 X.Y，Kunpeng 已装 X'.Y' | `"Bazel 项目需要 X.Y，ARM 已安装 X'.Y'，如何处理？"` 选项：准备项目原有版本 / 提供原工具链路径 / 中止 |
| Blade 版本不支持 arm64 | `"Blade 版本过旧不支持 arm64，需要升级，是否确认？"` 选项：确认升级 / 中止 |
| 磁盘可用空间低于阈值 | `"项目代码 X MB，估算所需空间 Y GB，当前可用 Z GB，如何处理？"` 选项：更改产物落盘地址到空间充足的分区 / 中止 |
| 所有工具版本均一致 | 追加一条"确认继续"总项即可 |

---

## 阶段 2：依赖分析与 Kunpeng 静态兼容性评估（子 agent）

> 以子 agent 模式执行 [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md)（`description: "阶段2-依赖分析与ARM静态兼容性评估"`）；调起方式、路径变量传入、子 agent 边界统一见文末「调起约定与跨助手适配」。冲突项写入 `$WORK_DIR/reports/stage_2_pending_items.md`；命中 `kunpeng_confirmed.md` 的依赖写入 `$WORK_DIR/reports/stage_2_switch_list.md` 待切换清单（格式见「子 agent 待确认项输出契约」），**不在本阶段提问**。

**本阶段目标**：依据已有文件和只读元数据，静态评估项目外部依赖（Go 模块依赖 + CGO 的 C 依赖）的 Kunpeng 兼容性，输出依赖分析报告、待确认项清单与待切换清单；证据不足可保留“未知/待验证”，不以编译或运行成功作为阶段完成条件。

**阶段 2 执行边界**：必须将 [依赖分析的执行边界](dependency-analysis/SKILL.md#阶段-2-执行边界强制独立调用同样适用) 一并传入子 agent：仅静态分析和报告，不执行任何临时构建、编译、链接、代码生成、测试或运行探针，不通过脚本、其他 Skill 或子 agent 间接执行；在 `/tmp`、工作目录或源码副本中操作也不例外。缺证据时记录后续阶段待办，不提前调用阶段 4/5 子流程补齐结论。主编排收到报告后检查未验证项与越界披露，再进入阶段 3。

核对实际选用的模块、vendor 和 replace 路径；独立 C/C++ 按原流程记录。对 Sonic Native 仅记录是否存在，通过目录结构和文件名判断 JIT/SL 模式，不读取任何代码，用于后续 `asm2arm_tool` 参数选择。存在 Sonic Native 时，本阶段，仅检查 LLVM 是否需要下载、已有 LLVM/Clang 的版本与定制工具链来源等准备条件；不读取和验证任何native代码内容。结果写入依赖分析报告，需用户决策的准备项写入待确认清单，阶段 3 统一告知。

**Native 识别后的出口**：一旦确认存在 Sonic Native，直接记录“转换/生成归属：阶段 4 `asm2arm_tool`；阶段 2 已停止实现分析”，将其实现与生成物排除出后续通用内容扫描。仅从已有生成配置和非生成绑定声明确定模式；不足则填“未知”，交阶段 3/4 处理，不追查 Native/Loader 实现或转换可行性。

按 [基线识别要求](dependency-analysis/SKILL.md#性能基线静态登记) 从原项目静态登记性能对照及 benchmark 线索，供阶段 3 告知。

**阶段 2 完成后**：读取待确认项清单与待切换清单，进入阶段 3（待确认项在阶段 3 统一提问，待切换清单在阶段 3.4 经用户确认后切换）。

**待确认项场景**（每个冲突项 = 一条待确认项，子 agent 写入中间文件而非直接提问）：

| 检测场景 | 问题示例 |
|---|---|
| CGO 依赖的私有 C 库无 Kunpeng 预编译包 | `"libXXX（CGO 依赖）无 Kunpeng 版本，如何处理？"` 选项：从源码编译 / 提供已有包路径 / 禁用 CGO 该模块 |
| vendor 目录中存在 x86 预编译 .so/.a | `"vendor/xxx/libarch.so 为 x86_64 架构，如何处理？"` 选项：替换为 arm64 版本 / 从源码编译 / 移除 |
| Go 汇编文件仅有 amd64 实现 | `"foo_amd64.s 仅有 amd64 实现，缺少 arm64 版本，如何处理？"` 选项：性能优先 arm64 汇编（SVE／NEON／其他） / 查看候选方案 / 暂缓；仅前述路线不能满足时另确认纯 Go 回退 |
| CGO 代码中使用 x86 AVX intrinsics | `"CGO 代码中使用 AVX intrinsics，ARM 如何替代？"` 选项：使用 NEON 替代 / 使用鲲鹏加速库 KSL / 禁用 SIMD 优化 |
| 私有 Go 模块仓库不确定是否支持 arm64 | `"@xxx/privatelib 是否支持 arm64 编译？"` 选项：可用 / 不确定请等待 / 跳过 |
| 依赖版本冲突（项目需求 A.B，Kunpeng 环境只有 A'.B'） | `"XXX 项目需求版本 A.B，Kunpeng 环境已有 A'.B'，如何处理？"` 选项：使用 A'.B' / 升级 / 中止 |
| 静态分析完成且无待决策项（允许保留待验证项） | 追加一条"确认开始迁移"总项，不要求先编译验证 |

---

## 阶段 3：汇总子 agent 待确认项 + 等待用户确认

> **硬性约束**：本阶段集中告知和请求真实用户决定，使用宿主允许的交互方式（见文末映射）；未获明确答复不得执行依赖该决定的操作。首次阶段 3 即使无疑问项也执行既有迁移确认。工具调用返回、默认选项和等待超时都不是用户同意，不得自答或伪造授权。

### 3.1 汇总待确认项和告知事项

读取阶段 1、2 两个子 agent 输出的待确认项中间文件：

```bash
cat $WORK_DIR/reports/stage_1_pending_items.md
cat $WORK_DIR/reports/stage_2_pending_items.md
```

合并去重后形成统一清单。每项保留 `id`、`category`、`question`、`options`，按需附 `route`（plan9/native/cgo）、`scope`（具体模块/函数组）、触发条件及依据。普通 Plan 9 的优化范围、模板候选、WORD、纯 Go 回退和浮点语义取舍均在此集中告知或确认。

**性能基线告知**。说明原版 arm64 实现和 benchmark 的可用线索。原版可运行性尚无证据时标“待验证”。原版缺少 arm64 路径但有可信对照时说明来源和对比口径。无法建立可信对照时明确告知“本次迁移缺少可信 arm64 基线，无法展示迁移前后性能对比，仅报告新版绝对性能”。阶段 5 发现状态变化时更新记录并按本阶段集中告知。

**普通 Plan 9 WORD 条件授权**：项目现有汇编器可能缺少所需 SVE 指令时，说明保持 Go 版本、工具编码及可读来源、硬件分派和验证要求；询问“对清单内普通 Plan 9 模块，若项目现有 Go 汇编器不支持所需 SVE 指令或操作数形式，是否允许使用指定工具生成 WORD 并完成编码与运行验证？”选项为允许／保留非 WORD 路线／暂缓。缺证据时可确认这一条件，而不是提前运行阶段 4 探针。此授权不包含 Native，不能仅凭同意优化推定同意 WORD。

**Sonic Native 告知（存在时必须）**：读取阶段 2 依赖分析报告，在提问前向用户说明已识别的 JIT/SL 路径、LLVM 是否需要下载及 Clang 版本/工具链准备情况，并明确“阶段 2 未对 Sonic Native 运行环境进行整体验证，后续由 `asm2arm_tool` 按原模式生成并进行构建和运行验证；当前 CPU 支持 SVE 时，将同时生成并接入 NEON、SVE 两条路线”。需用户决策的准备项合并到本阶段既有提问中。

### 3.2 向用户提问（强制）

> 优先使用宿主允许的结构化交互工具，提交清晰的问题、范围和选项。非阻塞工具提交后保持相关路径等待真实回复；无可用交互工具时在对话中明确请求用户决定并等待。不能因为工具不可用而跳过本阶段。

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

### 3.3 等待用户回复（相关操作保持待确认）

收到回复后：
- 将用户选择逐条记录到 `$WORK_DIR/reports/user_decisions.txt`
- 对"跳过"项记录降级方案；对"中止"立即终止流程

### 3.4 登记清单 + 确认切换 + 校验

> **必须读取文件 `dependency-analysis/references/kunpeng-confirmed-write.md` 获取完整执行步骤。**

先完成 [源码副本准备](references/migration-workspace.md)。随后在工作目录内的新版副本完成以下三件事：
1. **登记**：把用户确认的依赖 Kunpeng 适配信息按依赖库写入 `$WORK_DIR/kunpeng_confirmed.md`
2. **确认切换**：把待切换清单**逐项向用户确认**后，立即把已确认且兼容项目原有 Go 的依赖分支/commit/URL 切换为清单记录的 Kunpeng 版本，保留项目 Go 版本约束
3. **校验**：切换后逐项核对分支是否真切到 Kunpeng 版（一句话提醒：切错会让后续编译错误极难排查）

> **分支切换必须用户确认**：清单记录的 ARM 分支未必与当前项目实际一致，切错会导致编译错误极难排查、迁移成本陡增——未获用户逐项确认不得执行任何切换命令。切换在阶段 3 末尾完成，阶段 4 不再涉及分支切换。

**校验通过后**，阶段 3 结束，进入阶段 4。

### 3.5 条件授权与增量返回

主编排根据真实用户回复，在 `user_decisions.txt` 记录作用范围、触发条件、允许工具和拒绝后的路线。普通 Plan 9 WORD 同步写入机器可读的 `$WORK_DIR/reports/plan9_decisions.json`，格式见 [模板库授权接口](references/plan9-template-library.md#阶段-3-授权接口)。

阶段 4/5 发现新事项时写入 `$WORK_DIR/reports/stage_3_additional_pending_items.md`，仅暂停相关路径，独立工作可继续；主编排返回本阶段合并新增事项、等待真实答复并续写决定，不重跑阶段 1/2，不撤销已完成结果。拒绝 WORD 时不得静默使用或升级 Go 绕过；在已授权的 NEON/其他汇编范围内继续，仍无法满足时登记性能缺口或回退待决策项。

---

## 阶段 4：源码迁移扫描与适配（严格串行）

> **必须立即读取文件 `source-migration-scan/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：先扫描工作目录内的新版副本，再处理架构问题和阶段 2/5 已登记的 arm64 性能热点。已有 arm64 实现也可进入性能优化。需要基线采样时，由阶段 5 执行。

涉及独立 C/C++ 或 Native 生成物时，扫描后按 [Native 迁移参考](source-migration-scan/references/native-loader-migration.md) §2～§4 完成限域委托；仅涉及 Native 生成链时，遵循源头代码风格并保持原 JIT/SL 模式，仅通过 `asm2arm_tool` 生成 Native 产物，不分析生成代码具体逻辑。保留 NEON 路线；当前 CPU 支持 SVE 时添加工具的 SVE 参数，额外生成并接入 SVE 路线，将实际重新生成和集成证据写入既有 `fix_history.txt` / `source_changes.txt`。其余 CGO、手写 Plan9 及构建适配继续使用原流程。

> **硬性约束（严格串行，不可并行）**：
>
> 阶段 4 内部分为**两个不可并行的子步骤**：
>
> 1. **4.1 DevKit 扫描**（门控步骤）：必须先完成 DevKit 扫描（`-s go`）并生成报告，**在此期间不得进行任何源码或构建配置修改**
> 2. **4.2 构建配置 + 源码适配**：**必须等待 4.1 扫描结束后**，根据扫描报告的指导再开始修改。扫描报告会明确指出哪些文件存在 x86 专属问题及修改建议，直接指导 4.2 的修改范围和优先级
>
> **不可并行的原因**：DevKit 扫描结果对后续修改有**直接指导作用**——它会定位需要修改的源文件、指出问题类型（Go 汇编 x86 指令 / CGO intrinsics / build tags 缺失 / 平台特定 API 等）、给出修改建议。如果先修改再扫描，可能遗漏问题或做重复/冲突修改。因此**必须先等扫描结束、拿到报告，再开始源码和构建适配**。
>
> `which devkit` 返回空时不允许跳过扫描，缺少已有授权时返回阶段 3 集中确认：手动提供安装路径 / 由 Skill 自动下载安装 / 中止（详见 source-migration-scan/SKILL.md 4.1.1）。
>
> 阶段 4 只做源码迁移扫描与适配——依赖分支切换已在阶段 3 末尾完成，此处不再切换。
>
> **DevKit 扫描报告是阶段 5 错误修复的最高优先级参考依据，路径 `$WORK_DIR/reports/devkit-*/`。**

**阶段 4 完成后**，进入阶段 5。

---

## 阶段 5：编译验证循环

> **必须立即读取文件 `sourcecode-build-verify/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：使用项目原有工具链完成双架构构建、相关运行与性能验收。在迁移和功能验证完成后，按 [920B 性能验证](references/kunpeng-920b-performance.md) 在本次迁移服务器原生串行测量 arm64 基线与候选，保存原始样本和 benchstat 比较。优化循环返回阶段 4，新增决策返回阶段 3。编译成功不代表性能目标已完成。

**Go 编译方式**（根据环境选择）：
- **ARM 原生编译**：在鲲鹏服务器上直接 `go build`（GOARCH=arm64 原生）
- **交叉编译**：在 x86 上 `GOOS=linux GOARCH=arm64 go build`（纯 Go 可直接交叉编译；CGO 需 C 交叉编译器）

涉及独立 C/C++ 或 Native 生成链（JIT/SL）的错误，先按阶段 4 的来源记录和 [Native 迁移参考](source-migration-scan/references/native-loader-migration.md) §5 回到对应委托或生成步骤，并续写实际改造、重新生成和集成证据；下方通用错误修复不得撤销该分流、擅自切换生成模式或以性能降级绕过问题。

**错误修复优先级（两级查询，详见 sourcecode-build-verify/SKILL.md 5.2/5.5 节）**：
- **第1级**：查 [build-error-quickfix.md](sourcecode-build-verify/references/build-error-quickfix.md) 速查表（扁平关键字表，扫描快），命中则按「修复」列描述修复
- **第2级**：速查表未命中时，查 [migration-cases/](sourcecode-build-verify/references/migration-cases/) 案例库（generic/version/project 路由索引 → 详细案例，结构化教案兜底），命中则按案例修复；**每次查询须在交互界面输出醒目标识**（格式见 sourcecode-build-verify/SKILL.md 5.5 节）
- **代码仓权限问题**：遇到代码仓无权限时，**严禁在服务器其他目录查找代码仓**，登记新增事项返回阶段 3，请用户提供已下载的代码仓路径（详见 sourcecode-build-verify/SKILL.md 5.2.1 节）
- **报告目录不存在**：回到阶段 4 重新执行 DevKit 扫描，不得跳过

**阶段 5 编译、适用运行与专项验证通过，且普通 Plan 9 满足 [完成条件](references/kunpeng-920b-performance.md#普通-plan-9-的完成条件) 后**，才按正常完成进入阶段 6。可行候选未测、目标机或资源缺失、验证失败未解决时继续修复或生成阶段性报告，明确未完成项；标量收益及编译成功不能替代候选覆盖与性能复验。

---

## 阶段 6：迁移总结报告

> **必须立即读取文件 `migration-summary/SKILL.md` 获取完整执行步骤。**

**本阶段目标**：汇总整个迁移过程，生成结构化总结报告，包含各阶段执行时长、修改文件清单及修改点描述、编译命令与编译产物路径、重要提示与建议；并生成 patch 文件（含源码 + 构建配置改动，排除 `.so`/`.a` 等二进制文件）供归档与跨环境应用。

**触发条件**：
- 阶段 5 满足编译、适用运行/专项验证及普通 Plan 9 完成条件 → 正常生成完整总结报告
- 因候选未测、缺少目标机/授权/资源或未解决失败而未满足条件 → 生成阶段性报告，列出待实现、待验证、待测及所需条件，不宣称迁移或性能优化已完成

普通 Plan 9 的逐函数算法与向量化评估、候选比较和采用依据，以及映射语料/模板命中和模型补齐改进机会，均按阶段 6 子 Skill 要求写入报告。向量化增益与相对迁移前版本的总收益分列，最终回复展示各自可证实的数值和限制。

仅当本次实际发生 Native 源码改造、重新生成或集成变更时，按阶段 6 子 Skill 的条件报告要求汇总对应证据；只有识别记录或无需修改时不伪造 Native 改造结果。

**报告保存路径**：`$WORK_DIR/reports/migration_summary_report.md`
**patch 保存路径**：`$WORK_DIR/reports/migration.patch`（排除二进制文件）

**报告生成后**：向用户展示报告和新版副本路径、性能基线及关键实测结果，以及报告中的“必须执行”项和“建议关注”项。

---

## 子 Skill

本主 Skill 包含以下子模块，阶段 1、2 均为子 Skill（以子 agent 模式执行，含完整方法与输入/输出契约，由主编排拉起子 agent），阶段 4、5、6 为子 Skill（由主编排直接调用）：

| 子模块 | 入口文件 | 用途 |
|----------|----------|------|
| `environment-prepare` | [environment-prepare/SKILL.md](environment-prepare/SKILL.md) | 阶段 1 子 Skill：环境检测与编译环境准备（Go 工具链、CGO C 编译器、构建工具，含输入/输出契约、待确认项格式） |
| `dependency-analysis` | [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md) | 阶段 2 子 Skill：依赖分析与 Kunpeng 静态兼容性评估（go.mod 依赖、CGO C 依赖、Go 汇编、vendor 预编译二进制，含输入/输出契约、待确认项/待切换清单格式） |
| `source-migration-scan` | [source-migration-scan/SKILL.md](source-migration-scan/SKILL.md) | 阶段 4 子 Skill：源码迁移扫描与适配（DevKit `-s go` 扫描、Go 汇编迁移、CGO x86 代码适配、build tags 补全、平台特定代码处理） |
| `sourcecode-build-verify` | [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md) | 阶段 5 子 Skill：编译验证与循环修复（go build 交叉编译/原生编译、build-error-quickfix 速查表、migration-cases 案例库） |
| `migration-summary` | [migration-summary/SKILL.md](migration-summary/SKILL.md) | 阶段 6 子 Skill：迁移总结报告生成与 patch 导出（含各阶段时长统计、修改文件清单、重要提示、patch 生成排除二进制） |

> 子 Skill 保留原有资源。跨阶段的版本能力、Plan 9 模板与 920B 性能知识放在主目录 `references/`，由上文入口按需读取，不在启动时全部加载。

---

## 调起约定与跨助手适配

本 Skill 的阶段 1、2 以**子 agent** 模式执行（阶段 1 用 environment-prepare/SKILL.md、阶段 2 用 dependency-analysis/SKILL.md 的提示词模板）。为支持不同编程助手，调起方式与工具调用统一采用语义描述，具体 API 按运行环境映射。

### 子 agent 调起语义

主编排读取对应子 Skill 的 SKILL.md，把只读项目输入（`PROJECT_ROOT` 取 `ORIGINAL_PROJECT_ROOT`）及 `WORK_DIR`、`SKILL_DIR` 传入后，**作为提示词拉起一个独立上下文的子 agent 执行**。子 agent 在自己的上下文里完成检测/分析，把报告与待确认项写入中间文件，最终向主编排返回摘要。

**阶段 2 派发限定**：任务目标必须写明“仅执行阶段 2 静态依赖分析，遵守该子 Skill 的执行边界；未知项写报告，完成即返回”。不得给阶段 2 子 agent 派发“确保编译通过”“验证工具链可用”或“修复直到成功”等阶段 4/5 目标。后续参考中的命令即使已被读取，也不构成本阶段的执行授权。

**子 agent 边界（重要）**：子 agent **不向用户提问**--所有需用户决策的项一律按「子 agent 待确认项输出契约」写入中间文件，由主编排在阶段 3 统一提问。这条边界是阶段 1、2 的核心约束：避免子 agent 在独立上下文里打断用户、也避免主编排漏收待确认项。正文各阶段不再重复此约束，统一以本节为准。

### 各助手映射（示例，可扩展）

| 编程助手 | 子 agent 调起方式 | 读取文件 | 写入文件 | 执行 shell 命令 | 阶段 3 交互方式（以宿主实际权限为准） |
|---|---|---|---|---|---|
| Codex | collaboration 子 agent | 文件工具 | apply_patch | exec_command | 优先 `request_user_input_async`；只在宿主允许的模式/用途使用阻塞输入工具 |
| Claude Code | Agent 工具（`subagent_type: general-purpose`） | Read | Write | Bash | `AskUserQuestion`（阻塞，headless 可用） |
| OpenCode | `task` 工具 | read | write | bash | question |
| CatPaw IDE | `task` 工具（`subagent_type` / `prompt` / `description`） | `read_file` | `write` | `run_terminal_cmd` | `AskQuestion` |

> 正文使用语义动词，运行时映射到宿主实际提供且允许使用的工具，不要求调用不存在或禁止用于确认的 API。任何交互形式都必须收到真实用户答复并记录作用范围；非阻塞提交或正文问题本身不构成授权。
