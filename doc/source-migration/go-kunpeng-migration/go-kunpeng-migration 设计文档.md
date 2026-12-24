---
status: current
covers:
  - SKILL.md
  - scripts/state_manager.py
  - scripts/go_verify_gate.py
  - scripts/preflight_scan.py
  - scripts/migration_workspace.py
  - environment-prepare/assets/route-tools.json
verified: ef740ee4
---
# `go-kunpeng-migration` 设计文档

Skill 把 Go 项目从 x86（`amd64`）迁到鲲鹏或其他 Linux ARM64，覆盖构建标签、依赖评估、CGO 适配和 Plan 9 汇编的 ARM64 实现与调优。纯 C/C++、Java、SQL、Docker 镜像和非 Linux/arm64 平台不在范围内，独立 C/C++ 源码委托给同级的 `cpp-kunpeng-migration`。

本文讲整体结构和流程，路径相对 Skill 目录 `migration/source-migration/go-kunpeng-migration/`。数量、步骤名和子命令见现状，取舍的理由见[决策记录](决策记录.md)，专题设计见[文档入口](README.md)。

## 1. 设计原则

- **源码只读，补丁交付**：`SOURCE_ROOT` 全程只读。修改、编译和测试都在 `$WORK_DIR/source/<源码目录名>` 副本里做，交付时核对原码未变并导出 `migration.patch`。
- **双架构共存**：改动用 `//go:build` 与 `// +build` 或构建配置隔离，兼容 Go 1.16，不破坏 `amd64`，不顺带改写无关代码。
- **汇编不降级**：可迁移的 `amd64` 汇编必须交付并验证 `*_arm64.s`。例外只有两种：证明 ARM64 用不到的 CPU 探测函数，以及按性能理由交付纯 Go（第 6 节）。
- **确定性工作交给脚本**：探测、分析、匹配、校验、生成、差分和门禁由脚本判定。模型写 C、核对调用方证据、改 Go 侧分派。
- **生成结果可追溯**：每个 `c2plan9` 入口绑定计划、C 源、生成记录和单包回执，不能手改产物，也不能绕过校验。
- **保持通用**：资产按算法形态组织，不写项目特例。

## 2. 分工

| 主体 | 负责 | 不负责 |
| :--- | :--- | :--- |
| 静态分析与匹配脚本 | 生效源文件、ABI0 帧、内存与别名事实、循环角色、候选资产 | 证明任意长尾循环等价，模拟 x86 数值行为 |
| 模型 | 依据 Go 参考和摘要写 freestanding C，核对调用方，按反例修正 | 手写长段 ARM64 汇编，计算机器码，代人签收 |
| Clang 与 `c2plan9.py` | 寄存器分配、指令调度、ABI0 序言与尾声、`WORD` 编码 | 判断算法是否正确 |
| 差分与性能脚本 | 与参考逐位对拍，给出最小反例，在目标机实测 | 替代 GC、ABI 和别名的静态检查 |

静态分析报告没有缺口，只说明在可见证据里没有发现冲突，不能替代目标机差分。

## 3. 模块

启动时只加载根 `SKILL.md`，子 Skill 和参考文档按阶段与触发条件读取。

| 层 | 主要文件 | 职责 |
| :--- | :--- | :--- |
| 调度 | `SKILL.md` 与 5 个阶段子目录 | 六阶段流程、三条路径、按需加载表 |
| 隔离与状态 | `migration_workspace.py`、`state_manager.py` | 工作副本、状态机、决策、台账、门禁和报告 |
| 工具 | `tool_installer.py`、`tool_registry.py`、`go_toolchain.py` | 按涉及的路线安装工具，登记到 `/opt/kunpeng-migration/manifest.json` |
| 预检与依赖 | `preflight_scan.py`、`go_dep_probe.py`、`upstream_c_sniff.py` | 一次只读扫描，得出路线、文件归属、外部模块的 ARM64 状态和待确认项 |
| 静态分析 | `scripts/plan9-analysis/`、`assets/plan9-analysis/` | 提取 AMD64 汇编的事实、关系和行为视图 |
| 匹配与试跑 | `plan9_match.py`、`asset_registry.py`、`plan9_adopt.py`、`plan9_views.py` | 静态适用性判定，库内核与参考对拍 |
| 编排 | `plan9_deliver.py` | 一条命令完成一个包，只调用现有脚本，不放宽判据 |
| 计划与生成 | `plan9_plan.py`、`clang_ast.py`、`c2plan9.py` | 校验计划，把 C 编译成 Go 1.16+ 可用的 Plan 9 汇编 |
| 验证 | `go_oracle.py`、`go_diff_matrix.py`、`go_verify_gate.py`、`go_dual_build_diff.py`、`plan9_verify_entries.py` | 差分、单包与全仓门禁、双构建对比、性能对比 |
| Sonic Native | `asm2arm_build.py` | 只服务 Sonic Native，调用定制 LLVM19 与 `asm2arm_tool` |

迁移资产在 `assets/plan9-arm64/`，分三库：`atoms/` 是指令映射、原语头和结构模板；`operators/` 是算子契约；`optimizations/` 是 C 内核、循环骨架和手册。算子的 `tier_role` 分两种：直出层声明了可机检的适用条件，满足后可直接编译；参考层只给模型阅读，除非试跑认定。

新增资产由仓库 `tools/go-kunpeng-asset-harvester/` 入库，不需要改路由代码。

## 4. 六阶段流程

```mermaid
flowchart LR
    P1["1 环境检测与装工具"] --> P2["2 依赖静态分析"]
    P2 --> P3["3 提前构建、确认、切换依赖"]
    P3 --> P4["4 适配与逐包迁移"]
    P4 --> P5["5 全仓回归与性能验收"]
    P5 --> P6["6 报告与补丁"]
```

用户只在两处介入：启动时选择是否续做旧任务，阶段 3 统一回答待确认项。

| 阶段 | 做什么 | 关键产物 |
| :--- | :--- | :--- |
| 1 | 探测 CPU、工具链和模块代理，按路线装工具，初始化共享模块缓存，按项目 Go 版本重扫 | `preflight.json`、`tool_install_report.json`、`stage_1_pending_items.md` |
| 2 | 只读盘点依赖、CGO、预编译二进制、汇编、生成器、构建标签和测试数据，不编译、不下载 | `dependency_analysis_<项目名>.md`、`stage_2_pending_items.md`、`stage_2_switch_list.md` |
| 3 | 切换依赖前先编译一次原项目，合并待确认项一次问清，逐项切换依赖，锁定路径 | `baseline_early_receipt.json`、`user_decisions.md`、`migration_state.json` |
| 4 | 摸底、适配、就绪基线、生成器产物、Plan 9 逐包迁移 | `*_arm64.s`、`build/csrc/<包>/plan.json`、`reports/plan9/<包>/*.build.json` |
| 5 | 一次全仓回归、一次轻量 ABBA、`gate` 放行 | `repo_gate_receipt.json`、`build/verify/abba/final/results.json` |
| 6 | 渲染报告、导出补丁、归档并隔离重建 C 源 | `migration_summary_report.md`、`migration.patch`、`csrc_manifest.json` |

### 4.1 三条路径

阶段 3 锁定后不能私自切换。

| 路径 | 条件 | 阶段 4 的做法 |
| :--- | :--- | :--- |
| `perf-kernel` | 有手写 `amd64` 汇编，或选 `skill-builtin` | 按包经三库和 `c2plan9.py` 生成 |
| `generator` | 含 avo 或 Sonic Native，且选择沿用生成器 | 生成器产物按原路线生成，其余手写汇编仍按包迁移 |
| `lightweight` | 纯 Go，或只含可证明的 CPU 探测 | 只修构建标签，完成基线构建 |

### 4.2 构建基线

`go_verify_gate.py baseline` 分四次运行。目的是在花时间迁移之前，分清原项目的问题、依赖切换的问题和迁移的问题。

| `--phase` | 时机 | 作用 |
| :--- | :--- | :--- |
| `early` | 阶段 3 提问和切换依赖之前 | 编译原项目，把下载、鉴权和源码问题并入待确认项 |
| `prewarm` | `early` 之后，后台 | 预编译分析工具和测试依赖，不阻断 |
| `probe` | 阶段 4 入口 | 确认 amd64 没有退化。输入没变时沿用 `early`，失败时给出 `failure_origin` |
| `ready` | 适配完成后 | 默认与负向标签的全仓构建。只缺汇编实现的目标包放行，其他错误阻断 |

没有待迁移的 Plan 9 汇编时，`early` 自动跳过。`plan9_deliver.py` 开始前会核对 `probe` 与 `ready` 两份回执，缺失、失败或依赖已变时返回 `run-baseline`。

### 4.3 Plan 9 逐包迁移

先运行一次 `state_manager.py prioritize`，再循环同一条命令，直到 `status` 为 `idle`：

```bash
python3 -B "$SKILL_DIR/scripts/plan9_deliver.py" run --work-dir "$WORK_DIR"
```

需要判断时它停下，用 `next` 列出动作、文件、字段和要读的文档。步骤、停下条件和接线规则见[阶段 4 流程](analyze/Plan9阶段4流程收敛设计.md)，数据流和脚本职责见[流程与资产梳理](analyze/Plan9迁移流程与资产梳理.md)。

每个入口归入一个通道：

| 通道 | 条件 | 做法 |
| :--- | :--- | :--- |
| A | 静态适用性为 `full` 的直出层内核，或试跑认定的内核 | 直接编译 |
| B | 有通过一致性准入的 Go 参考，或有出处的上游 C | 模型依据参考和上下文包写 C |
| C | 只有汇编 | 先写标量 C 并验证，再向量化。没有运行期预言机时等待人工签收 |

Go 参考要核对签名、写回位置和调用守卫。只在其他构建里生效的同名实现叫跨构建孪生，它与入口同名，不能放在同一进程里对拍，要改用基线构建导出的结果。

静态分析判为 `out-of-scope` 不等于放弃：同包叶函数先迁移或内联，屏障和计时等平台原语按手册映射，特权指令上报架构不兼容。

### 4.4 生成与编译约定

- 普通 Plan 9 迁移只用标准 Clang 和 `objdump`。编译参数固定为 freestanding、`-O3`，保留 Go 运行时使用的寄存器。
- 不接受外部调用、外部重定位和对保留寄存器的修改。常量池转成 `DATA` 与 `GLOBL`，其余指令写成带注释的 `WORD`。
- 最多两个返回值。更多返回值改用输出指针，由保留原签名的 Go 函数转调。
- C 源统一放在 `$WORK_DIR/build/csrc/`，不能留在 Go 包目录。

## 5. 多路线并行与隔离

同一仓库可能同时有手写汇编、Sonic Native 和独立 C/C++。预检用 `project.file_ownership` 划清每个文件的归属，三类工作各记台账：

| 工作 | 台账 | 登记命令 |
| :--- | :--- | :--- |
| Plan 9 | `required_targets` | `entry` |
| Sonic Native | `sonic_native_targets` | `sonic-entry` |
| C++ 委托 | `delegations` | `delegation` |

- 生成器目标不加载 Plan 9 分析器，`plan9_deliver.py` 遇到它们时指向原路线的文档。
- Sonic Native 先登记 C 委托再生成，产物模式（JIT 或 SL）取阶段 3 确认的 `dep_sonic_native_mode`，不能先用另一种试跑。它的 C 源不参考 amd64 汇编。
- 官方 sonic/loader 缺 ARM64 支持时，默认推荐切换到配套的非官方仓库，由阶段 3 确认。
- 免检清单分任务、机器和 Skill 内置三层，前者优先。命中只表示可以进入切换清单，仍要逐项确认。

## 6. 验证与门禁

| 层次 | 时机 | 内容 |
| :--- | :--- | :--- |
| 差分 | 每个入口 | 边界长度、错位、重叠和极值输入与参考对拍。同一入口失败达到上限就停下交给用户 |
| 短输入 | 差分之前 | 在目标机实测，汇编在短输入上更慢时自动加长度判断，短输入走原 Go 实现 |
| 单包 | 每包一次 | 双架构编译、`-short` 单测、构建标签和 `.abi0` 符号 |
| 全仓 | 阶段 5 一次 | 双架构 `build`/`vet`、全量单测、`-short -race`、负向标签、旧版 Go 兼容构建 |
| 性能 | 阶段 5 一次 | 与纯 Go 交替运行。全区间退化时改 C 重编，带 `--retune-of` 重测一次 |

`state_manager.py gate` 分四段检查：公共项、Plan 9、Sonic Native、CGO 与 C++ 委托。任何一段不合格，整仓不放行。公共项包括路径与决策完整、依赖切换已验证、全仓回执通过、原始源码未变。

按性能理由交付纯 Go 要同时满足三项：用户选择 `perf-first`；有一份功能通过、在全部长度上都慢于纯 Go 的汇编候选回执；由人执行 `signoff`。

排错收敛：同一错误累计 3 次，或修复记录超过 20 条，停止自动重试并请求人工介入。

## 7. 能力边界

- ARM64 主机上只能交叉编译和检查 `amd64`，运行测试要在 x86 机器上补做。
- 访问不了的私有依赖标为“未知待验证”，由用户提供路径或策略。
- 非 ARM64 主机不能做真机差分、性能对比和 AI Migration Tool 扫描，报告逐项列为未实测。
- 与官方 ARM64 实现的对比要人工实测，取不到数据就不写 `eval_report.json`。
- 没有解决的问题见[待办](待办.md)。
