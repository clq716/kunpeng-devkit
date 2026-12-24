---
status: current
covers:
  - scripts/plan9_deliver.py
  - scripts/plan9_match.py
  - scripts/plan9_context.py
  - scripts/plan9_routes.py
  - scripts/c2plan9.py
verified: ef740ee4
---
# Plan 9 汇编迁移流程与资产梳理

本文描述 Plan 9 汇编迁移的整体链路，是读其他设计之前的概览。数量见现状，流程细节见[阶段 4 流程](Plan9阶段4流程收敛设计.md)，性能问题见[耗时与性能分析](../plans/Plan9迁移耗时与性能分析及优化思路-20261224.md)。

## 1. 一句话概括

把 amd64 Plan 9 汇编迁到 arm64 的办法不是逐条翻译指令，而是：脚本从 amd64 汇编里提取可核对的事实，拿这些事实去匹配资产库里已经写好并验证过的 C 内核；匹配不上的由模型写 freestanding C，再由 Clang 编译、`c2plan9.py` 转成 Go 汇编器能接受的 `WORD $0x...`，最后用差分对拍证明和参考实现逐位一致。模型不直接写 arm64 汇编，只写 C 和一份说明每段实现来源的 `plan.json`。

这个设计把正确性交给了机器：静态证据、计划校验、差分、门禁四层都由脚本判定，模型改不了判据。

## 2. 六阶段里 Plan 9 的位置

| 阶段 | 内容 | 与 Plan 9 的关系 |
| :--- | :--- | :--- |
| 1 环境 | 预检、自动补工具 | 确认 Go、Clang、objdump，记录 CPU 特性与 SVE 向量长度 |
| 2 依赖 | 静态盘点 | 列出 amd64 `.s` 清单、构建标签、纯 Go 回退线索 |
| 3 确认 | 提前构建原项目，汇总待确认项，锁定路线 | `perf-kernel`、`generator`、`lightweight` 三选一 |
| 4 源码适配 | 摸底构建、标签修复、逐包迁移 | Plan 9 迁移在 4.3b，循环一条命令 |
| 5 验收 | 全仓回归、ABBA、门禁 | 与项目自带基准的性能对比在这里 |
| 6 交付 | 报告、补丁 | 无 |

## 3. 阶段 4.3b 主链路

入口只有一条命令，循环到 `status` 为 `idle`：

```bash
python3 -B "$SKILL_DIR/scripts/plan9_deliver.py" run --work-dir "$WORK_DIR"
```

它先核对阶段 4 的两份全仓构建回执，不合格就返回 `run-baseline`，再对一个包依次执行 12 步。退出码 0 表示交付或空闲，2 表示有事要模型处理，3 表示差分用尽尝试次数要交给人，1 是环境或输入错误。

| 步骤 | 调用的脚本 | 做什么 | 谁出力 |
| :--- | :--- | :--- | :--- |
| `analyze` | `plan9_analyzer.py`、`plan9_match.py`、`plan9_context.py` | 解析 amd64 汇编，生成逐函数事实、迁移摘要和上下文包 | 脚本 |
| `adopt` | `plan9_adopt.py run` | 按签名形状召回库内核，在目标机上对拍参考实现，通过的直接认定 | 脚本 |
| `draft` | 内部 | 给没有被认定的入口起草 `plan.json`，区域按 amd64 循环划分 | 脚本 |
| `wire` | 内部 | 生成 `*_arm64.go` 声明，收窄原回退文件的构建条件 | 脚本，复杂分派由模型 |
| `ready` | 内部 | 检查 C 文件和计划字段是否齐全，不齐就停下 | 模型写 C、补计划 |
| `generate` | `plan9_plan.py materialize`、`c2plan9.py --batch` | 校验计划，编译 C，产出 `*_arm64.s` 与生成记录 | 脚本 |
| `build` | `go build` | arm64 默认、arm64 加每个负向标签、amd64 三种构建 | 脚本 |
| `calibrate` | `go_oracle.py cutoff` | 实测 1 至 256 字节，汇编在短输入上更慢时改由 Go 处理，并重做接线到构建 | 脚本 |
| `differential` | `go_oracle.py verify` | 逐入口正式差分 | 脚本，失败由模型修 |
| `gate` | `go_verify_gate.py pkg --stage quick` | 单包门禁 | 脚本 |
| `checkpoint` | git | 工作副本内提交检查点 | 脚本 |
| `register` | `state_manager.py entry` | 按源符号登记入口 | 脚本 |

模型被叫到时，输出里的 `next` 会列出动作、文件、字段和要读的文档。其中 `fix-<步骤>` 是某一步调用的脚本自己失败时给出的，步骤名随情况变化。

| 类别 | 动作 |
| :--- | :--- |
| 构建 | `run-baseline` |
| 写实现 | `write-c`、`write-short`、`complete-plan`、`declare-entry`、`change-signature` |
| Go 侧 | `wire-go`、`confirm-callers`、`cover-symbols`、`choose-output` |
| 修问题 | `fix-plan`、`fix-difference`、`fix-gate`、`fix-calibrate`、`fix-environment`、`tune-long-input`、`fix-<步骤>` |
| 交给人 | `review-probe`、`sign-off` |
| 推进 | `rerun`、`deliver-first`、`quick-verify` |

`quick-verify` 在全部包交付后给出，是阶段 5 的入口。

命令行选项不多：`--package` 选包，`--reference <入口>=<函数>` 指定 Go 参考，`--reference-tags` 指定选出参考的构建标签，`--march` 设定库内核可用的特性上限（默认 `armv8-a+simd`），`--in-place` 声明调用方输入输出同址，`--cutoff` 与 `--long-input` 控制短输入的处理，`--refresh` 清掉该包的旧结论。`c2plan9.py` 的 `--mtune` 和 `--align-loops` 没有透传。

几个影响耗时的常数：试跑每批 4 个入口（`TRIAL_BATCH`），提示每次最多详细列 8 个入口（`BATCH`），逐入口步骤累计到 420 秒先返回（`SOFT_SECONDS`），差分同一入口最多失败 3 次。

### 3.1 数据怎么流

```text
amd64 *.s
  │  plan9-cfg（Go 提取器）+ plan9_analyzer.py
  ▼
analysis/<tag>/   cpg.json、briefs、逐函数 function.json / facts.jsonl / lifted.txt
  │  plan9_match.py（asset_registry.match_function）+ plan9_routes.py
  ▼
matching/<tag>/   migration-briefs.json / .md、逐函数 matches / bindings / coverage
  │  plan9_context.py                      │  plan9_adopt.py（试跑）
  ▼                                        ▼
build/csrc/<包>/<入口>.context.json      build/adopt/<包>__<入口>/adopt.json
  │  模型写 C、补 plan.json                 │  认定的内核直接写进 plan.json
  ▼                                        ▼
build/csrc/<包>/plan.json + *.c
  │  plan9_plan.py materialize → c2plan9.py --batch
  ▼
<工作副本>/<包>/*_arm64.s + reports/plan9/<包>/*.build.json
  │  go_oracle.py verify（差分） → go_verify_gate.py pkg（门禁） → state_manager.py entry（登记）
  ▼
build/deliver/<包>/delivery.json（各步耗时、试跑结论、差分结果）
```

### 3.2 三个通道

| 通道 | 条件 | 模型工作量 |
| :--- | :--- | :--- |
| A 直出 | 静态匹配适用性为 `full` 的直出层内核，或试跑认定的内核 | 没有，或只补调用方证据 |
| B 有 Go 参考 | 包内有纯 Go 回退、跨构建孪生、同族参考或上游 C | 读上下文包和 Go 参考写 C |
| C 无参考 | 只有 amd64 汇编 | 先还原并验证标量 C，再向量化 |

评审路线、范围外的函数、硬件探测（`hw-probe`）和冗余的 x86 档位不归任何通道。Go 参考要先过一致性准入（签名、写回位置、调用守卫、实现是否为占位）才能当规格和差分对照，其他构建下与入口同名的实现叫跨构建孪生，也走这套准入。

### 3.3 两种匹配

1. 静态匹配（`plan9_match.py`）。分析器把指令归纳成操作站点（如 `accumulate`、`word-rotate-left`），`asset_registry.match_function` 拿算子契约逐条核对，给出 `full`、`partial`、`insufficient`、`incompatible`。名称和指令特征只用来召回，不能当结论。
2. 试跑认定（`plan9_adopt.py`）。只按 Go 签名形状召回候选内核，编成一个共享库，在带保护页的缓冲区里和参考实现逐位对拍，通过的再按 16、64、257、1000 四个长度计时，取几何平均最快的档位。这条路绕开了「静态模式必须认出算法」的限制，是最近几个提交的重点。没有获准参考的入口不试跑，提示里会列出同签名的 Go 函数，由模型确认后用 `--reference` 传回。

## 4. 脚本清单

主链路脚本，规模见现状：

| 脚本 | 职责 |
| :--- | :--- |
| `plan9_deliver.py` | 单包编排，只调用下面这些脚本，不放宽判据 |
| `plan9-analysis/plan9_analyzer.py` | amd64 汇编到 CPG、逐函数事实、行为视图。所在目录另有提取器 `plan9-cfg/` |
| `plan9_match.py` | 把事实交给匹配器，写迁移摘要 |
| `asset_registry.py` | 三库加载、严格校验、适用性判定 |
| `plan9_routes.py` | 通道与路线判定、重构策略、摘要 Markdown |
| `plan9_context.py` | 通道 B 的上下文包 |
| `plan9_views.py` | 签名视图，把 Go 签名展开成内核能接的形状 |
| `plan9_adopt.py` | 试跑认定与档位计时 |
| `plan9_plan.py` | 计划校验与物化 |
| `c2plan9.py` | C 经 Clang 到 Plan 9 `WORD`，生成 ABI0 序言与尾声 |
| `go_oracle.py`、`go_diff_matrix.py` | 差分预言机与输入矩阵 |
| `go_verify_gate.py` | 摸底、就绪、单包、全仓门禁 |
| `plan9_verify_entries.py` | 阶段 5 的 ABBA 性能评测 |
| `state_manager.py` | 状态机、台账、门禁、报告 |

### 4.1 c2plan9 的编译约定

- 编译参数：`-O3 -ffreestanding -fno-builtin -fno-stack-protector`，保留 `x18`、`x27`、`x28`（Clang 支持时还有 `x30`），关闭分支保护、尾调用优化和跳转表，`-march` 取计划里的档位，`-mtune` 在 `auto` 下取 `tsv110`，`-falign-loops=64`。
- ABI0 序言把 FP 上的参数装进寄存器，切片展开成指针和长度；所有返回汇到尾声，把结果写回 FP。函数为 `NOSPLIT`，栈预算 512 字节，不允许调用外部函数。
- 产出是 `WORD $0x...` 加反汇编注释。C 里的只读常量池转成 `DATA` 和 `GLOBL RODATA|NOPTR`。

### 4.2 差分与性能验证

- 差分三档：`pure-go`（进程内对拍纯 Go 参考）、`baseline-golden`（用 `go test -overlay` 在基线树里导出参考输出再比对）、`pkg-tests-only`（只有包测试，需人工签收）。输入矩阵由 `go_diff_matrix.py` 按签名和一致性分级生成。
- 性能：阶段 5 的 `quick-verify`，基线是 `-tags noasmtest` 的纯 Go，默认 3 轮、每负载 50 毫秒、最多 6 个负载，取项目自带基准。短慢长快时给 `cutoff`，全区间退化时要求调优后带 `--retune-of` 重测。

## 5. 资产三库

位置 `assets/plan9-arm64/`，当前数量见现状，改动后运行 `asset_registry.py validate --strict`。

| 库 | 内容 |
| :--- | :--- |
| `atoms/` | `isa-mapping.csv` 指令映射，`primitives/` 原语头文件，`abi-patterns/` 结构模板 |
| `operators/` | 算子契约，包括适用条件和 `tier_role` |
| `optimizations/` | C 内核、循环骨架、调优手册和待补清单 `BACKLOG.md` |

内核的档位分布（按 `ef740ee4` 统计）：

| 档位 | 内核数 |
| :--- | ---: |
| 有 `neon` 档 | 170 |
| 有 `scalar` 档 | 148 |
| 有 `sve` 档 | 59 |
| 有 `dotprod` 档 | 5 |
| 硬件 CRC32、SHA2 档 | 4 处 |

默认档位：`neon` 156 个，`scalar` 60 个，`sve` 7 个，其余 8 个。22 个内核带可参数化常量，224 个内核的签名能展开成数值形状、可以参与试跑。算子领域以数值向量（164）和加密存储（58）为主，其次是解析编解码（31）、压缩（25）、内存（14）。

试跑的默认特性上限是 `armv8-a+simd`，所以 59 个内核的 `sve` 档默认不参与。

同目录下还有三样东西：

- `adapters/signature-views.json`：签名视图，决定 Go 签名能展开成哪些内核能接的形状。
- `atoms/abi-patterns/`：结构模式，其中 `structure-neon-tail` 规定「16 字节 NEON 主循环加标量尾」，`structure-constant-table` 是手写汇编的常量表模板。
- `tests/`：差分驱动、保护页测试、微基准等模板。

分析侧资产在 `assets/plan9-analysis/`（指令语义、行为、模式、识别规则）。

## 6. 参考文档

`source-migration-scan/references/plan9/` 按主 `SKILL.md` 的加载表按需读取。按用途分四组：

| 组 | 文档 |
| :--- | :--- |
| 主流程 | `plan9-deliver.md`、`plan9-operator-workflow.md`、`plan9-channels.md`、`plan9-plan-records.md`、`plan9-failure-handling.md` |
| 资产与匹配 | `operator-libraries.md`、`plan9-asset-tiers.md`、`plan9-adopt.md`、`plan9-brief-routes.md`、`plan9-direct-entry.md`、`whole-kernel-shapes.md` 等 |
| 验证 | `plan9-diff-oracle.md`、`plan9-scalar.md`、`plan9-source-disposition.md` |
| 专题 | 浮点（`plan9-fp-*.md`、`plan9-float-stride.md`）、ABI（`go-runtime-abi.md`、`go116-word-encoding.md`）、性能（`arm64-performance-patterns.md`、`sve-idioms.md`、`isa-tier-dispatch.md`）、特殊控制流等 |

## 7. 模型在环的位置

一个入口从领取到登记，模型可能被叫到的地方只有这几处：

1. 写 C。读 `<入口>.context.json`（Go 参考全文、ABI0 帧、循环角色、内存步长、调用方、原语目录），写 `build/csrc/<包>/<入口>.c`。
2. 补计划。每个自写区域填 `reason`、`reads`、`writes`、`checks`，循环区域带 `carried`。
3. 核对调用方。试跑认定的内核若依赖别名或长度前提，要给出 `file:line` 证据。
4. Go 侧分派。脚本能自动处理常见标签，带长度阈值或 CPU 探测的分派要模型改。
5. 修差分。根据最小反例修 C。
6. 阶段 5 的调优。短输入的长度判断通常已由 `calibrate` 加好；ABBA 仍判退化时改 C 重测，或用 `--cutoff` 指定长度。

## 8. 我对这套设计的理解

1. 正确性的防线很扎实。实测 xxhash 时，计划校验、三种构建、差分、门禁全部由一条命令串起来，改一处 C 后重跑只要十几秒，模型没有机会跳过校验。
2. 试跑认定是对的方向。它把「能不能用库内核」从静态模式识别换成了实际对拍。实测 fzf 的两个入口一次调用全部认定，parquet-go 根包 34 个入口首轮认定 12 个，都不需要模型写 C。
3. 计划里的区域是声明，不是结构约束。草稿按 amd64 循环划分区域、`carried` 里预填的是 x86 寄存器名，但校验只要求每个可观察写点恰好归一个区域。实测中把两个 amd64 循环改写成直线代码，计划照样通过。这一点对性能很重要，下一篇会展开。
4. 阶段 4 的性能信号还不完整。`calibrate` 已把短输入和 Go 实现比较，但试跑选档只在库内候选之间比，长度从 16 起。与项目负载的比较仍在阶段 5。
5. 资产既是提速的手段，也是性能的上限。入口一旦被认定，交付的就是库里那份 C 的性能。
