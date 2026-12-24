# Go 源码迁移 Skill 目标流程设计

> 已归档，仅供追查历史。状态和替代文档见[归档索引](README.md)。

## 1. 适用范围与架构前提

本设计面向运行在固定鲲鹏 Linux/arm64 主机上的 `go-kunpeng-migration` 迁移体系（[SKILL.md](../../../../migration/source-migration/go-kunpeng-migration/SKILL.md)），覆盖 Go 构建标签、外部依赖评估、CGO 适配，以及将有效的 `amd64` Plan 9 汇编迁移并优化为面向鲲鹏处理器的 `*_arm64.s` 实现。运行期不依赖外部物理 amd64 服务器。

总体沿用已验证的 6 阶段主控状态机与隔离交付规则：

1. `SOURCE_ROOT` 全程保持只读，修改与验证均在 `$WORK_DIR/source/<源码目录名>` 副本内完成，最终通过 `migration_workspace.py` 导出补丁。
2. 所有代码调整通过 `//go:build` 与 `// +build`（兼容 Go 1.16+）与原架构隔离，保留 `amd64` 既有行为，不做无关 Go 语法改写。
3. 阶段 3 锁定 `perf-kernel`、`generator` 或 `lightweight` 路径后不得擅自切换。除 `hw-probe` 外，存在可迁移计算型 `amd64` `.s` 时必须尝试构建并验证 `SVE`/`NEON` 候选 `*_arm64.s`，严禁未经实测直接降级或默认以纯 Go 替代；短长分派与全区间退化按第 5 节治理。
4. 候选档位与现有工具链统一收敛为三档 `SVE > NEON > scalar`（与 [plan9_verify_entries.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_verify_entries.py)、[plan9_plan.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py) 及 [plan9_routes.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_routes.py) 一致）；[preflight_scan.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/preflight_scan.py) 仅保留 `SVE2` 能力探测，暂不扩出独立构建档位。工具链尚缺 SVE 助记符时由 [c2plan9.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/c2plan9.py) 输出 `WORD $0x...` 编码，同一入口存在多个过测汇编候选时以鲲鹏多长度实测最优者为准。

设计明确区分「[plan9-analyzer](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_analyzer.py) 自动静态证明边界」与「`go-kunpeng-migration` 整体迁移能力边界」。静态工具主动排除三类超出 Go 常见优化汇编自动证明范围的情形，以控制引擎复杂度并压低误报率：

- `<ABIInternal>` 汇编入口：`cmd/internal/objabi/pkgspecial.go` 仅允许 8 个标准库特权包在 `.s` 中声明 ABI 选择器并要求 `NOSPLIT`，外部仓库与普通业务包编译期禁写 `<ABIInternal>`，因此工具专注绑定 Go `ABI0` 顶层声明。
- 一般跨函数 `CALL` 与隐式调用伪指令：除块尾单处直接 `CALL runtime·memmove(SB)` 后 `next` 直达纯 `RET` 的内置搬运特例外，默认准入模式 `repo-callstack` 将跨过程 `CALL` 判为 `out-of-scope: has-call`，不维护通用的跨过程寄存器与栈摘要。
- 系统与特权原语：`architecture/amd64.json` 控制/调试/表寄存器与 `instructions/amd64.json` `system_primitives`（端口 I/O、MSR、描述符操作、段寄存器访问、叶函数 `PUSHFQ`/`POPFQ`、裸 `LFENCE` 与非常规 32 位 `MOVL TLS`）判为 `x86-system-primitive` 并排除出计算核分析。

截至五阶段演进与收口修补完成，分析器已落地只读表、循环优化增强、调用方守卫归一化、同包薄包装与多模块仓调用采集，以及大函数匹配预算耗尽后的尾段调度。其中只读表与循环优化增强自阶段一（提交 `416ef91f`）起落地：[readonly.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/readonly.go) 提取同文件静态（`name<>` 与当前包 `·name<>`）`<=64B` RODATA 表，[plan9_loop_opt.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_loop_opt.py) 按 CFG 可达偏序判定循环角色、提取 `LEAQ`/分支步长与共享变址展开，并由 [plan9_routes.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_routes.py) `refine_strategy` 下游消费。

静态工具判为 `out-of-scope` 不等于 Skill 放弃该 Go 包迁移，而是触发第 3 节定义的 Skill 侧受控降级路由（同包辅助叶迁移/内联、平台原语映射或架构不兼容阻断）。

## 2. 设计合理性论证：工具与模型的职能边界划分

评估「amd64 Plan 9 汇编迁移优化为 arm64 Plan 9 汇编」的技术路线，需要同时满足 4 项工程判据：

1. 隐蔽边界零静默错误：ABI0 栈槽覆盖与越界、GC 指针写栅安全、物理 `SP` 对齐安全、切片内存重叠与边界长度不能依赖运行期碰巧覆盖。
2. 鲲鹏微架构性能上限：生成结果需利用 NEON、SVE 谓词向量化、点积或硬件密码/校验指令，显著优于纯 Go 编译器标量产出，避免逐条模拟 x86 指令引发性能倒退。
3. 长尾泛化成本可控：面对未见过的大规模展开 SIMD 内核时，不需要先重写大量分析规则或整核模板即可交付。
4. 返工次数与定位开销小：测试失败时能够快速隔离「算法理解误差」「编译降低误差」与「局部边界误差」，并向修改者返回精确反例输入。

历史实践表明，三条常见路线在前两项或后两项上存在结构性失衡：

| 候选路线 | 核心做法 | 主要短板 | 结论 |
| :--- | :--- | :--- | :--- |
| 编译链接再反编译 | 将汇编编成目标码后用反编译器恢复伪 C | 丢失 Go 签名、参数命名、构建标签与注释，伪 C 难编译且跨架构耦合重 | 放弃 |
| 通用 CPG 加模型直翻汇编 | 将长段汇编或大指令图直接交由大模型手写目标 arm64 `.s` | 模型在千行级汇编中追踪寄存器活跃、标志传播、Plan 9 逆序与手写调度极易出错，返工率高 | 放弃 |
| 确定性静态证据加 C/ACLE 合成加自动差分（目标架构） | 静态工具管边界与简报，模型写中层 C/ACLE，Clang 与 `c2plan9.py` 生成 `.s`，差分脚本管核验与测速 | 需先核定纯 Go 一致性并区分等价类型，且无可靠预言机的孤岛汇编必须阻断等待签收 | 采用 |

目标架构的核心在于降低大模型理解长段汇编的负担：多数含 `*_amd64.s` 的 Go 包除了同签名纯 Go 回退实现（`!amd64` 或 `purego` 分支），还存在 CPUID 动态分派的同族 Go 参考（如 `alternative-implementation`、`alternate-branch-logic`、`caller-baseline` 与 `wrapper-baseline`）。它们是高价值语义参考与首选预言机候选，但浮点 FMA 舍入、非同字节压缩码流、调用守卫拆分与过期代码均可能带来偏差，必须先经一致性核验与分级才能充当预言机。

因此，纯 Go 基线必须先经过一致性分级再作为规格与预言机；而 `amd64.s` 与 [plan9-analyzer](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_analyzer.py) 则提供不可替代的 Go ABI0 契约、调用前置条件、内存重叠证明、已解码常量表及源端向量策略。

把经过一致性核验的纯 Go 基线升格为阶段 4 一等输入，与强制尝试并验证 `*_arm64.s` 的规则并不冲突：纯 Go 默认只承担规格参考、差分对照与吞吐基准角色，只有经过阶段 3 显式授权性能优先模式且全部汇编候选全区间实测慢于纯 Go 时，才允许按受控例外保留纯 Go。据此，阶段 4 在四类执行主体之间建立严格分工：

| 执行主体 | 负责职责 | 明确不负责的事项 | 依据能力特点 |
| :--- | :--- | :--- | :--- |
| 确定性静态分析器（`plan9-analyzer`、`plan9_match.py`、`plan9_routes.py`） | 生效源发现、ABI0 帧与溢出检查、GC 指针写与物理 `SP` 检查、同文件 `DATA`/`GLOBL`（当前 `<=64B`）静态表解码、CFG 可达偏序循环角色/步长/别名/Go 前置条件摘要、`refine_strategy` 策略细化、高频核 L3 到 L4 证明及 `lifted.txt` | 不承担任意长尾循环的全自动符号执行等价证明，不做 x86 浮点/SIMD 数值仿真 | 擅长精确语法树/CFG 核对与不变量证伪，不擅长跨千行弱规则直出 |
| 大语言模型 | 结合经核验的纯 Go 基线（或局部行为切片）与静态简报设计 SIMD 算法，按 `atoms/primitives/*.h` 与参考样例编写 freestanding C/ACLE，依据按失败类型分流的最小反例修正代码 | 不直接从零编写复杂 arm64 Plan 9 汇编，不自行计算 `WORD` 机器码，不靠脑内推演替代码验证正确性 | 擅长理解数十到百余行 Go/C 算法并合成习惯性 C/ACLE，不擅长手动维护长汇编寄存器状态 |
| 编译器与降低器（`Clang -O3` 与 `c2plan9.py`） | 32 个向量寄存器分配、指令调度、SVE VLA 谓词与尾循环消除、Go ABI0 序言尾声包裹、缺失助记符的 `WORD` 编码 | 不负责算法语义正确性与跨切片别名证明 | 编译器在通用调度和寄存器分配上稳定成熟，`c2plan9.py` 对 ABI0 封套完全确定 |
| 动态差分与测速脚本（`go_verify_gate.py`、`go_oracle.py`、`go_dual_build_diff.py`、`plan9_verify_entries.py`） | 执行一致性分级核验（位精确/ULP/往返）、构造边界/非对齐/重叠/随机测试矩阵、以同进程纯 Go 参考或原生 ARM64/纯 Go 基线构建对拍并返回按失败归因分流的最小反例、在鲲鹏同入口多长度实测 `SVE`/`NEON`/`scalar`/纯 Go 并按交付策略择优 | 不替代 ABI0 槽位与 GC 指针写静态检查，不越过 `needs-human-signoff` 门禁放行未验证入口 | 动态测试以低成本验证功能等价与真机耗时，静态测试与状态门禁守住边界红线 |

## 3. 目标流程与阶段 4 三通道架构

在保留阶段 1 至阶段 6 主干的前提下，阶段 4 围绕「静态提取与范围界定、纯 Go 一致性核验与三通道路由、C/ACLE 中间生成、归因差分反馈、鲲鹏多长度择优」重整如下：

```mermaid
flowchart TD
    S1["阶段 1 与阶段 2: 环境探测与静态依赖盘点"] --> S3["阶段 3: 确认阻塞项、交付模式与路径锁定"]
    S3 --> P4_0["阶段 4.0: plan9-analyzer 静态提取 (含优化摘要、DATA 解码与 refine_strategy)"]
    P4_0 --> Route{"三通道路由与受控降级"}

    Route -->|"scope 为 out-of-scope"| OutScope["Skill 侧受控降级: 同包叶迁移或内联、平台原语映射或架构阻断"]
    Route -->|"命中高频标准核 full"| LaneA["通道 A: 高频标准核 fast_path 直出"]
    Route -->|"未中整核且有已定位入口基线、跨构建孪生、同族 Go 参考或上游 C"| LaneB_Chk{"纯 Go 一致性核验与分级"}
    LaneB_Chk -->|"bit-exact / float-ulp / round-trip"| LaneB["通道 B: 纯 Go 基线加静态策略简报合成 C/ACLE"]
    LaneB_Chk -->|"semantic-mismatch"| LaneC["通道 C: 行为切片先还原 scalar.c"]
    Route -->|"无纯 Go 与上游 C 的纯汇编函数"| LaneC

    LaneA --> Codegen["Clang -O3 与 c2plan9.py 编译为目标 *_arm64.s"]
    LaneB --> LaneBDiff["差分: 入口基线与同族参考同进程对拍, 跨构建孪生按构建标签对拍"]
    LaneBDiff --> Codegen
    LaneC --> ScalarVer{"C1-C2: 纯鲲鹏环境 scalar.c 语义验证"}
    ScalarVer -->|"对拍发现偏差"| LaneC
    ScalarVer -->|"有运行期预言机验证通过"| C3["C3: 以已验证 scalar.c 为规格合成 SVE/NEON C/ACLE"] --> Codegen
    ScalarVer -->|"无可靠预言机 (review-required)"| Signoff{"needs-human-signoff: 阻断 gate 直至补齐预言机或人工签收"}
    Signoff -->|"已补测通过或人工显式签收"| C3

    Codegen --> DiffGate["go_oracle.py verify: 差分矩阵与三档预言机"]
    DiffGate -->|"失败: 按 failure_class 分流修复 (上限 3 轮)"| ModelFix["依据最小反例定向修补或退回标量核对"]
    ModelFix --> Codegen
    DiffGate -->|"等价校验通过"| Bench["鲲鹏 920 多长度实测: 分段阈值分派或按交付模式择优"]
    Bench --> S5["阶段 5 与阶段 6: 全仓回归、gate 校验、报告与补丁交付"]
```

三条主通道及范围外受控降级按证据完备度确定性分流；其中通道 B（扩展纳入同族 Go 对照）与通道 C（行为切片先标量后向量及门禁阻断）作为并列 P0 主线推进，不以单侧命中占比排斥另一侧能力建设：

### 通道 A：高频标准核直出（`fast_path`）
适用于跨多仓反复出现、签名与行为契约高度稳定的核心高频标准核与通用原子/循环骨架（规模依据多仓真实语料与线上表现动态控制）。要求 `plan9-analyzer` 给出无缺口的 L3/L4 行为证明且逐项通过 `asset_registry.py` 的 `applicability` 核验后，零模型推理直接调用 `c2plan9.py` 编译对应档位实现，进入静态与动态验证。

### 通道 B：纯 Go 基线、跨构建孪生、同族 Go 参考与上游 C 驱动的 C/ACLE 合成
当目标函数未命中通道 A，且存在下列任一对照时启用：同包已定位的同入口纯 Go 实现（`pure_go_fallback`）、其他构建下与入口同签名的同名实现（`other_build_implementations`）、CPUID 分派同族 Go 参考（[brief.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/brief.py) 中的 `alternative-implementation`、`alternate-branch-logic`、`caller-baseline` 与 `wrapper-baseline`），或有出处证据的上游 C 源码。步骤如下：
1. 一致性准入与分级（[asset_registry.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py) 的 `oracle_consistency`）：候选依次是已定位的入口基线、签名兼容的跨构建孪生、同族参考；后两类按顺序取第一个通过核对的。入口基线与同族参考静态核对签名、经参数的写回与调用守卫。跨构建孪生与入口同名，没有调用方把它列为另一支，改为核对它没有转给本包由汇编实现的函数，源码不完整时不予准入；孪生按迁移目标 arm64、其他非 amd64 架构、排除汇编的标签、其余条件排序。通过的参考按是否涉及浮点分级为 `bit-exact`、`float-ulp` 或 `round-trip`，探针记录可以改判；判为 `semantic-mismatch` 的入口自动把参考降级为阅读线索并转入通道 C。准入只是静态核对，分级只决定比较方式，不证明等价。
2. 确定性上下文打包（[plan9_context.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_context.py)）：汇集通过准入的参考源码（标明仅作规格参考与差分对照，严禁直接作为交付件）、Go 签名与 ABI0 帧布局、`optimization` 摘要与 `data_tables`、带角色的原语目录，以及按信号召回的参考清单。对照是跨构建孪生时，上下文包带 `build_conditions`（生效条件）与 `differential: cross-build-tags`。
3. 合成 C/ACLE 与差分：模型依据已定级参考的语义与静态策略编写面向鲲鹏的 freestanding C/ACLE，经 Clang 与 `c2plan9.py` 编译为 `*_arm64.s` 后差分。入口基线与同族参考由 [go_diff_matrix.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/go_diff_matrix.py) 按分级生成矩阵、[go_oracle.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/go_oracle.py) 在鲲鹏本机同进程对拍。孪生与入口同名，同进程对拍等于拿候选比自己：`go_oracle.py verify` 跳过同进程档，差分用 [go_dual_build_diff.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/go_dual_build_diff.py) 在启用汇编的构建与 `-tags noasmtest` 基线构建之间做。交付的 arm64 汇编生效后须收窄孪生的构建约束，二者不能在同一构建里定义同一个名字。

### 通道 C：无纯 Go / 无上游 C 的纯汇编两阶段合成
当函数既无完整标准核模板，也无可用纯 Go 一致性基线（包含 `semantic-mismatch` 降级场景）与上游 C 时，禁止让模型一步完成「长汇编逆向 + 向量重构」，拆成两阶段执行：
1. 语义还原阶段（`scalar.c`）：向模型提供 `plan9_analyzer.py query --region` 按自然循环和阶段切分后的紧凑行为视图 `lifted.txt`、解码后的 `DATA`/`GLOBL` 常量表与仓内调用点约束；指令模型先写朴素易查的纯标量 `scalar.c`，不加入向量展开技巧。
2. 纯鲲鹏标量验证与升级阶段：优先在鲲鹏本机通过 `go_oracle.py verify --baseline-tree "$SOURCE_ROOT"`（或 `--baseline-tags`）走 `baseline-golden`，以未改动的原始 ARM64/纯 Go 基线在同入口或最近公共父入口导出黄金向量对拍 `scalar.c`，通过后再升级为 SVE/NEON C/ACLE；不存在原生基线对照时改跑包内 `go test` 与算法往返/性质不变量核对。若无运行期预言机且测试覆盖不足，必须写入 `review_required: true` 与 `verification_status: "needs-human-signoff"`。
3. 状态机强制阻断规则：[plan9_plan.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_plan.py) 物化时把每个入口是否属于通道 C 固定进物化记录的 `channel_c_entries`。通道 C 入口登记为完成必须带标量验证记录，命令行给出或取物化记录，缺记录时 [state_manager.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) 的 `entry` 直接拒绝，`pending` 不能登记为完成。`gate` 核对所有交付了汇编的通道 C 入口：缺记录、记录不合法，或停在 `pending`、`needs-human-signoff`，一律返回 `passed: false`，必须待补齐运行期预言机验证或录入显式人工签收后方可通过。

### 静态自动证明范围外入口的 Skill 侧受控降级
对 [plan9-analyzer](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_analyzer.py) 标为 `out-of-scope` 的计算相关函数，Skill 按起因走两条受控路径：

1. `has-call`（存在常规跨函数 `CALL`）：先核查目标符号所属包。若为同包计算型辅助子函数调用，采用自底向上先迁移被调用叶函数，或在确认无复杂栈状态时将小型纯计算辅助过程内联至同一 C/ACLE 编译单元；若涉及跨包或复杂运行期调度回调，转为明确的人工拆解建议与边界披露。
2. `x86-system-primitive`：按原语性质分类处理。CPU 探测收归 `hw-probe`；屏障（`LFENCE`/`MFENCE`/`SFENCE`）与时钟计数（`RDTSC`）对照手册映射至 `DMB`/`DSB`、`CNTVCT_EL0` 或标准库能力并保留告警；端口 I/O、MSR 或描述符表等特权依赖上报架构不兼容阻断，严禁静默跳过。

## 4. 三库资产的目标定位与复用晋升机制

面对长尾汇编函数时，[assets/plan9-arm64/](../../../../migration/source-migration/go-kunpeng-migration/assets/plan9-arm64) 下的三库从「试图包办全部函数自动识别与局部打补丁」收敛为两层协作定位：

| 资产库 | 目标定位 | 日常使用方式 | 停止投入的方向 |
| :--- | :--- | :--- | :--- |
| 原子库 `atoms/` | 面向模型与人工编写 C/ACLE 的标准化 `#include` 积木库 | 已绑定 `managed-region` 原语保留 `plan9_plan.py` 受控 `/* @kp-call */` 注入与绑定核对；其余无绑定积木原语与 `advisory-inline` 由模型按标准 C 头文件 `#include` 自由调用，不再强制声明计划区域或执行 AST 调用校验，仅将非系统头文件 SHA-256 记入生成记录 | 停止为了局部碎片自动替换去为剩余长尾原语补写 `analysis_binding` 和处理碎块 `override` 摩擦 |
| 算子优化库 `optimizations/` | 按算子上的 `tier_role` 分为直出层 `fast-path` 与参考层 `reference-only` | 直出层是已实现且声明了可机检适用性的内核与骨架，走通道 A 零模型直出；参考层是没有适用性的内核与骨架和全部手册，按名称词元、指令信号、魔数常量与领域标签打分，取前 10 项进摘要的 `References` 行，作为通道 B/C 的写码参考 | 参考层不再产生 `insufficient` 候选；停止把无法静态证明的长尾实现当作直出候选 |
| 算子库 `operators/` | 轻量契约层 | 每条入库契约都有可机检的 `applicability`；角色由同一条规则从适用性推出，`validate --strict` 拒绝角色与规则不一致的算子和没有约束的壳算子 | 停止为单项目长尾核堆砌模板与包装壳 |

为确保三库保持精简同时沉淀长期复用价值，晋升由多仓真实语料和鲲鹏实测驱动，不硬性设定固定项目数或规模上限。设计准入看四项：跨项目或跨包的复现频次、线上合成的返工与波动证据、能否写出不依赖函数名的可机检适用性与正反验收样例、模板维护开销低于继续线上合成的成本且有可重复的实机收益。落地机制在 [go-kunpeng-asset-harvester](../../../../tools/go-kunpeng-asset-harvester)：`asset_promoter.py` 入库时核对三项证据（可机检适用性、正反路由样例、鲲鹏实测），缺任一项就把适用性草案移到不参与匹配的 `applicability_pending`，算子按 `reference-only` 入库；`promotion_report.py` 按语料标定的复用下限给出复核建议，区分保持、晋升复核与退役复核。带契约的原语冻结在 `maintenance/analysis-bindings.lock.json`，不再为长尾原语补写契约，缺的积木直接 `#include`。当前只读表提取以 [readonly.go](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/readonly.go) 同文件 `<=64B` 静态表为基准，候选档位沿用三档（`SVE2` 仅保留探测）；语料实测未出现扩容需求，待真实样本出现再扩展。

## 5. 纯鲲鹏环境下的验证体系与性能择优

整个验证流程固定在鲲鹏 Linux/arm64 机器上自动推进，以「静态与状态门禁、归因分流差分、多长度实机择优」互相补位：

1. 静态合规与状态门禁（不可被动态测试替代）：由 `plan9-analyzer`、`c2plan9.py` 与 [go_verify_gate.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/go_verify_gate.py) 检查 ABI0 参数/结果槽、GC 指针写、双架构编译、`go vet`/`asmdecl` 与 `.abi0` 一致性；[state_manager.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) `gate` 拦截未签收的 `needs-human-signoff`，并核对每个通道 C 入口都带有标量验证记录。匹配大函数时，[plan9_patterns.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_patterns.py) 保留全局预算，主预算耗尽后才用四分之一配额为其余循环跑尾段，预算够用时事实与花费不变。
2. 归因分流差分与反例迭代：`go_diff_matrix.py` 按 `oracle_consistency` 的分级与调用方守卫生成覆盖边界长度、非对齐偏移、`alias_risks` 前后/同址重叠与极值输入的测试矩阵；`go_oracle.py verify` 按入口签名渲染临时差分驱动，全程在鲲鹏目标机原生依次尝试 `pure-go`（同进程对拍通过准入的参考）、`baseline-golden`（经 `go test -overlay` 在只读 `--baseline-tree` 或 `--baseline-tags` 上原生运行 ARM64/纯 Go 基线导出黄金输入输出，再对候选回放比对；导出失败自动降级）与 `pkg-tests-only`（只跑包单测与往返不变量，写入 `needs-human-signoff`）。失败时收缩出含 `failure_class`、输入与首差偏移的最小反例 JSON，同一入口最多 3 次失败尝试，用完停机转人工，按类分流修复：
   - `local_boundary_or_alias`（边界长度、非对齐偏移或重叠错误）：仅基于反例定位 C/ACLE 边界守卫与指针别名处理做局部修补（典型 1 到 2 轮收敛）。
   - `compile_or_lowering`（Clang 编译报错、`c2plan9.py` 降低受限或指令缺失）：不改动核心算法逻辑，切换等效 ACLE 原语写法或降档向量目标（如由 `SVE` 降级至 `NEON`）。
   - `whole_semantic_mismatch`（首轮即出现基础小样本全面错位）：立即停止向量层修补，退回通道 C 核对标量 `scalar.c` 或重新检视通道 B `oracle_consistency` 分级结果。
3. 鲲鹏 920 多长度测速与慢于纯 Go 门禁治理：等价校验全绿后，[plan9_verify_entries.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9_verify_entries.py) 在鲲鹏真机覆盖短、中、长多档输入区间对比 `SVE`、`NEON`、`scalar` 与 `-tags noasmtest` 纯 Go 基线吞吐。先判分段特征，再判全区间退化：
   - 短慢长快分段分派：复用 [state_manager.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) 的 `_check_target_abba` 既有的 `micro_regressions`、`cutoff_applied`、`exempt_reason` 字段，在 Go 分派入口做长度阈值切分（短包纯 Go、长包 `SVE`/`NEON` 汇编）。
   - 严格汇编交付模式（默认，对齐 [SKILL.md](../../../../migration/source-migration/go-kunpeng-migration/SKILL.md) 原则 3 与 6）：全部汇编候选全区间均慢于纯 Go 时，保留等价且最快的 `*_arm64.s`，但**严禁**手改已生成的 `.s` 文件以免破坏 [state_manager.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) `output.sha256` 溯源链；必须退回 C/ACLE 源码、Clang 参数或 `c2plan9.py` 降低器重编，带 `--retune-of` 指向上一轮回执重测一次；`gate` 重读两轮回执，上一轮同样全区间退化、候选摘要有变化且本轮测的是当前交付的汇编时，才把退化从阻断降为报告里逐条列出的披露项。
   - 性能优先模式（需用户在阶段 3 显式授权）：对应 [state_manager.py](../../../../migration/source-migration/go-kunpeng-migration/scripts/state_manager.py) 的 `perf_justified_problem` 与 `_perf_justified_registration_problem`，仅在同时满足三项机检锁时放行 `perf-justified-pure-go`：`state_manager.py decision --id delivery_policy --choice perf-first` 已登记、附有一份功能通过的 ARM64 汇编候选全区间慢于纯 Go 的 ABBA 实测回执、以及在 `KUNPENG_MIGRATION_HUMAN_SIGNOFF=1` 下由人执行 `state_manager.py signoff --kind perf-justified-pure-go` 留下的确认记录，经 `entry --route perf-justified-pure-go` 登记；登记与 `gate` 各自重读证据，严禁跳过汇编尝试直接回退，严禁模型代签。

## 6. 已知边界、风险与非目标

| 风险点 | 具体表现 | 架构应对方式 |
| :--- | :--- | :--- |
| 纯 Go 基线与 `amd64.s` 行为不逐位一致 | FMA 浮点舍入、非同字节等价码流、调用守卫分工不同或纯 Go 过期实现 | 通道 B 入口执行静态对齐核对与四档一致性分级；判为 `semantic-mismatch` 自动降级通道 C，必要时上抬至公共父入口以原始 ARM64/纯 Go 基线做 `baseline-golden` 或往返不变量对拍 |
| 通道 B 覆盖率受仓库结构完整性与口径影响 | 脱离原仓的独立 `.s` 切片会丢失同包纯 Go 回退；冻结语料的快照只保存汇编、同目录 Go 文件、头文件与根 `go.mod`，不含 `.c`，`upstream-c` 在它上面恒为 0 | 在完整 Go 仓库语料上按 `c_seed_route` 重算通道占比并单独核对口径；上游 C 的识别用带 `.c` 的工程另测 |
| 差分测试非形式化证明 | 特定进位链、罕见分支或特殊 `NaN` 位型可能未被随机测试命中 | 将项目完整原仓 `go test`、静态 ABI0/GC 红线与针对性边界模板（全 `0xFF` 进位、2 幂次前后、非对称重叠）强绑定到差分前置集合 |
| 跨构建孪生与入口同名 | 同进程对拍等于拿候选比自己；交付的 arm64 汇编生效后与孪生在同一构建里重复定义 | 准入核对孪生没有转给汇编，`go_oracle.py verify` 对它跳过同进程档，改用 `--baseline-tree` / `--baseline-tags` 走 `baseline-golden` 或用 `go_dual_build_diff.py` 做构建标签差分，交付时收窄孪生的构建约束 |
| 语料结果依赖检出方式 | `engine_sha256` 按分析器源码字节计算，CRLF 检出与 LF 归档对同一内容给出不同指纹，留存的分析结果跨检出方式不能直接重放 | 重放前先在当前检出上重新分析，或统一用同一种行尾检出 |
| 极短叶函数的 Clang 序言开销 |
| 缺少 ARM64/纯 Go 基线的孤岛纯汇编 | 无纯 Go 基线、无上层父入口对照且单测覆盖不足时，无法自动确认计算等价 | 强制标记 `review_required: true` 与 `needs-human-signoff` 阻断 `state_manager.py gate`，禁止伪造验证通过 |

设计边界与非目标声明如下：不把 `plan9-analyzer` 改造成通用 x86 数值仿真器或全自动反编译器；不在缺少真实语料与实测收益证据时为偶现函数新增刚性整核模板；严禁大模型绕过 `c2plan9.py` 手写长段 arm64 汇编，亦严禁在生成后手工修改 `.s` 以破坏 SHA-256 重建溯源链。

