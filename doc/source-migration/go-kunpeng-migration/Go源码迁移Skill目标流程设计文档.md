# Go 源码迁移 Skill 目标流程设计

## 1. 适用范围与架构前提

本设计面向运行在固定鲲鹏 Linux/arm64 主机上的 `go-kunpeng-migration` 迁移体系（[SKILL.md](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/SKILL.md)），覆盖 Go 构建标签、外部依赖评估、CGO 适配，以及将有效的 `amd64` Plan 9 汇编迁移并优化为面向鲲鹏处理器的 `*_arm64.s` 实现。运行期不依赖外部物理 amd64 服务器。

总体沿用已验证的 6 阶段主控状态机与隔离交付规则：

1. `SOURCE_ROOT` 全程保持只读，修改与验证均在 `$WORK_DIR/source/<源码目录名>` 副本内完成，最终通过 `migration_workspace.py` 导出补丁。
2. 所有代码调整通过 `//go:build` 与 `// +build`（兼容 Go 1.16+）与原架构隔离，保留 `amd64` 既有行为，不做无关 Go 语法改写。
3. 阶段 3 锁定 `perf-kernel`、`generator` 或 `lightweight` 三条路径后不得擅自切换。除整文件空探测 `hw-probe` 外，存在可迁移计算型 `amd64` `.s` 文件时必须交付并验证 `*_arm64.s`，严禁把纯 Go 回退实现作为最终替代品交付。
4. 鲲鹏向量实现按 `SVE2 > SVE > NEON` 优先级构建候选，并在工具链尚缺 SVE 助记符时由 [c2plan9.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/c2plan9.py) 自动降级输出 `WORD $0x...` 编码；同一入口存在多个候选档位时以鲲鹏实机实测最快者为准，不设固定加速比阈值。

在静态范围划界上，[plan9-analyzer](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/plan9_analyzer.py) 主动排除三类超出 Go 常见优化汇编目标的情形，以控制引擎复杂度与误报率：

- `<ABIInternal>` 汇编入口：Go 工具链在 `cmd/internal/objabi/pkgspecial.go` 中仅允许 8 个标准库特权包在 `.s` 中使用 ABI 选择器并强制要求 `NOSPLIT`，普通业务仓与第三方开源库在 `cmd/asm` 编译期即被禁止声明 `<ABIInternal>`，因此工具专注绑定 Go `ABI0` 顶层声明。
- 一般跨函数 `CALL` 与隐式调用伪指令：除块尾单处直接 `CALL runtime·memmove(SB)` 后 `next` 直达纯 `RET` 的内置搬运特例外，默认准入模式 `repo-callstack` 将跨过程 `CALL` 判为 `out-of-scope: has-call`，不维护通用的跨过程寄存器/栈摘要求解。
- 系统与特权原语：`architecture/amd64.json` 中的控制/调试/表寄存器与 `instructions/amd64.json` 中的 `system_primitives`（端口 I/O、MSR、描述符操作、直接段寄存器访问、无环叶函数 `PUSHFQ`/`POPFQ`、裸 `LFENCE` 包装及非常规 32 位 `MOVL TLS`）按 `x86-system-primitive` 排除出计算核分析范围。

## 2. 设计合理性论证：工具与模型的职能边界划分

评估「amd64 Plan 9 汇编迁移优化为 arm64 Plan 9 汇编」的技术路线，需要同时满足 4 项工程判据：

1. 隐蔽边界零静默错误：ABI0 栈槽覆盖与越界、GC 指针写栅安全、物理 `SP` 对齐安全、切片内存重叠与边界长度不能依赖运行期碰巧覆盖。
2. 鲲鹏微架构性能上限：生成结果需利用 NEON、SVE/SVE2 谓词向量化、点积或硬件密码/校验指令，显著优于纯 Go 编译器标量产出，避免逐条模拟 x86 指令引发性能倒退。
3. 长尾泛化成本可控：面对未见过的大规模展开 SIMD 内核时，不需要先重写大量分析规则或整核模板即可交付。
4. 返工次数与定位开销小：测试失败时能够快速隔离「算法理解误差」与「代码生成误差」，并向修改者返回精确反例输入。

历史实践表明，三条常见路线在前两项或后两项上存在结构性失衡：

| 候选路线 | 核心做法 | 主要短板 | 结论 |
| :--- | :--- | :--- | :--- |
| 编译链接再反编译 | 将汇编编成目标码后用反编译器恢复伪 C | 丢失 Go 签名、参数命名、构建标签与注释，伪 C 难编译且跨架构耦合重 | 放弃 |
| 通用 CPG 加模型直翻汇编 | 将长段汇编或大指令图直接交由大模型手写目标 arm64 `.s` | 模型在千行级汇编中追踪寄存器活跃、标志传播、Plan 9 逆序与手写调度极易出错，返工率高 | 放弃 |
| 确定性静态证据加 C/ACLE 合成加自动差分（目标架构） | 静态工具管边界与简报，模型只写中层 C/ACLE，Clang 与 `c2plan9.py` 生成 `.s`，差分脚本管语义与测速 | 需为无纯 Go 基线的纯汇编孤岛提供运行期预言机或审阅标识 | 采用 |

目标架构的核心洞察在于：不要把 `amd64.s` 当作唯一且必须由静态工具完全逆向恢复的语义真源。绝大多数包含 `*_amd64.s` 的 Go 包同时维护着兼容跨平台的同签名纯 Go 回退实现（`!amd64` 或 `purego` 标签分支）。纯 Go 实现本身就是无歧义的数学规格说明与免费测试预言机，而 `amd64.s` 与 [plan9-analyzer](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/plan9-analyzer/plan9_analyzer.py) 真正不可替代的价值在于提供 Go ABI0 契约、调用前置条件、内存重叠与栈边界证明、已解码常量表，以及原作者所用的并行分块与硬件指令策略。

把纯 Go 基线升格为阶段 4 的一等输入和差分预言机，与「强制交付并验证 `*_arm64.s`」规则完全兼容：纯 Go 代码只充当规格对照、差分基准与最低性能下限，永远不作为目标汇编函数的交付物。据此，整个迁移阶段在四类执行主体之间建立严格分工：

| 执行主体 | 负责职责 | 明确不负责的事项 | 依据能力特点 |
| :--- | :--- | :--- | :--- |
| 确定性静态分析器（`plan9-analyzer` 及 `plan9_match.py`） | 生效源发现、ABI0 帧与溢出检查、GC 指针写检查、物理 `SP` 边界检查、`DATA`/`GLOBL` 常量表解码、循环角色/步长/别名/Go 前置条件摘要、高频标准核 L3 到 L4 证明、行为切片 `lifted.txt` | 不承担任意长尾循环的全自动符号执行等价证明，不做 x86 浮点/SIMD 数值仿真 | 擅长精确语法树/CFG 核对与不变量证伪，不擅长跨千行弱规则直出 |
| 大语言模型 | 结合纯 Go 基线（或局部行为切片）与静态简报设计 SIMD 算法，按 `atoms/primitives/*.h` 与参考实现编写 freestanding C/ACLE，依据结构化最小反例修正 C/ACLE 逻辑 | 不直接从零编写复杂 arm64 Plan 9 汇编，不自行计算 `WORD` 机器码，不靠脑内推演替代码验证正确性 | 擅长读懂几十到百余行 Go/C 算法并合成习惯性 C/ACLE，极不擅长手动维护千行汇编寄存器状态 |
| 编译器与降低器（`Clang -O3` 与 `c2plan9.py`） | 32 个向量寄存器分配、指令调度、SVE VLA 谓词与尾循环消除、Go ABI0 序言尾声包裹、缺失助记符的 `WORD` 编码 | 不负责算法语义正确性与跨切片别名证明 | 编译器在通用调度和寄存器分配上稳定成熟，`c2plan9.py` 对 ABI0 封套完全确定 |
| 动态差分与测速脚本（`go_verify_gate.py`、`go_dual_build_diff.py`、`plan9_verify_entries.py` 与可选 `qemu-x86_64`） | 构造边界/非对齐/重叠/随机测试矩阵，在鲲鹏上执行双端比对并抽取最小失败反例，同入口实测 `SVE`/`NEON`/`scalar`/纯 Go 吞吐并择优 | 不替代 ABI0 槽位与 GC 指针写静态检查 | 动态测试能以低成本验证位级数值等价与真机耗时，静态测试守住非必现内存红线 |

## 3. 目标流程与阶段 4 三通道架构

在保留阶段 1 至阶段 6 主干的前提下，阶段 4 围绕「三通道路由、C/ACLE 中间生成、自动差分反馈、鲲鹏实测择优」重整如下：

```mermaid
flowchart TD
    S1["阶段 1 与阶段 2: 环境探测、可选 QEMU 探测与静态依赖盘点"] --> S3["阶段 3: 集中确认阻塞项并锁定路径"]
    S3 --> P4_0["阶段 4.0: plan9-analyzer 静态提取 (含优化摘要与 DATA 解码)"]
    P4_0 --> Route{"三通道路由 (asset_registry / plan9_routes)"}

    Route -->|"命中高频标准核 full"| LaneA["通道 A: 高频标准核 fast_path 直出"]
    Route -->|"未中整核, 存在纯 Go 基线或上游 C"| LaneB["通道 B: 纯 Go 基线加静态策略简报合成 C/ACLE"]
    Route -->|"无纯 Go 与上游 C 的纯汇编函数"| LaneC["通道 C: 行为切片先还原 scalar.c, 对拍后再升级 C/ACLE"]

    LaneA --> Codegen["Clang -O3 与 c2plan9.py 编译为目标 *_arm64.s"]
    LaneB --> Codegen
    LaneC --> ScalarVer{"C1-C2: 纯鲲鹏环境 scalar.c 语义验证"}
    ScalarVer -->|"对拍发现偏差"| LaneC
    ScalarVer -->|"语义对齐或标记 review-required"| C3["C3: 以已验证 scalar.c 为规格合成 SVE/NEON C/ACLE"] --> Codegen

    Codegen --> DiffGate["自动差分与边界重叠 Fuzz 验证"]
    DiffGate -->|"失败: 输出最小反例 JSON (上限 3 轮)"| ModelFix["模型仅基于反例与对应 C/ACLE 源码定向修复"]
    ModelFix --> Codegen
    DiffGate -->|"等价校验通过"| Bench["鲲鹏 920 同入口多档位基准对比并择优"]
    Bench --> S5["阶段 5 与阶段 6: 全仓回归、最终 ABBA 核验、报告与补丁交付"]
```

三条通道按证据完备度确定性分流，职责互不混杂：

### 通道 A：高频标准核直出（`fast_path`）
适用于跨多个项目反复出现、签名与行为契约高度稳定的高频标准核与通用原子/循环骨架（规模控制在核心 Tier-A 范围）。要求 `plan9-analyzer` 给出无缺口的 L3/L4 行为证明且逐项通过 `asset_registry.py` 的 `applicability` 核验后，零模型推理直接调用 `c2plan9.py` 编译对应档位实现，进入静态与动态验证。

### 通道 B：纯 Go 基线驱动的 C/ACLE 合成（主力路径）
当目标函数未命中通道 A，且同包存在通过入口核对的纯 Go 实现（`pure_go_fallback`）或有出处证据的上游 C 源码时启用。步骤如下：
1. 工具确定性打包上下文摘要：已定位的纯 Go 函数原文、Go 函数签名、`plan9-analyzer` 的 `optimization`（`loop_roles`、`memory_strides`、`alias_risks`、`go_preconditions`、`unroll_hints`）、解码后的 `data_tables`、按领域检索到的 `atoms/primitives/*.h` 清单，以及匹配的 `playbooks`/参考样例内核。
2. 模型不必再从数百至数千行 x86 汇编逆推数学计算，而是直接依据纯 Go 的精确语义和静态简报里的向量策略（展开因子、步长、长度守卫、硬件原语类型）编写面向鲲鹏的 freestanding C/ACLE（优先 `SVE`、`NEON`，按需附带标量回退）。
3. 经过 Clang 与 `c2plan9.py` 编出 `*_arm64.s` 后，直接把同包纯 Go 实现作为权威差分预言机，在鲲鹏本机完成位级一致（或按需配置浮点 ULP 容差）校验。

### 通道 C：无纯 Go / 无上游 C 的纯汇编两阶段合成
当函数既无完整标准核模板，也无纯 Go 基线与可用上游 C 时，禁止让模型一步完成「长汇编逆向 + 激进向量重构」，强行把任务拆成解耦的两阶段：
1. 语义还原阶段（`scalar.c`）：向模型提供 `plan9_analyzer.py query --region` 按自然循环和阶段切分后的紧凑行为视图 `lifted.txt`、解码后的 `DATA`/`GLOBL` 常量表与仓内调用点约束；指令模型先写最朴素、易审查的纯标量 `scalar.c`，不做任何向量技巧展开。
2. 纯鲲鹏标量验证与升级阶段：在允许安装用户态模拟器的鲲鹏主机上，通过 Go 原生交叉编译与 `qemu-x86_64` 在本机直接为原版 `amd64.s` 导出黄金输入输出向量，与 `scalar.c` 在鲲鹏原生逐位对拍清零语义偏差；对拍通过后，`scalar.c` 正式接替纯 Go 基线的角色，再按通道 B 流程升级为 SVE/NEON C/ACLE，并复用同一批黄金向量完成优化后等价检验。在严格禁止任何模拟器的离线环境中，跳过 `qemu-x86_64` 导出步骤，先通过包内既有 `go test` 与算法往返/性质不变式验证，再结合静态 ABI/访存结构核对；对缺乏充分测试覆盖且无对照基线的纯汇编孤岛函数，必须在阶段交付报告中显式标记 `review-required`。

## 4. 三库资产的目标定位与复用晋升机制

面对长尾汇编函数时，[assets/plan9-arm64/](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/assets/plan9-arm64) 下的三库从「试图包办全部函数自动识别与局部打补丁」收敛为两层协作定位：

| 资产库 | 目标定位 | 日常使用方式 | 停止投入的方向 |
| :--- | :--- | :--- | :--- |
| 原子库 `atoms/` | 面向模型与人工编写 C/ACLE 的标准化 `#include` 积木库 | 生成精简机器可读原语索引供模型查阅；生成 C 源码时直接复用已过护栏测试的 `primitives/*.h` 内联函数，减少 SVE 谓词与越界错误 | 停止为了局部碎片自动替换去为剩余长尾原语补写 `analysis_binding` 和处理碎块 `override` 摩擦 |
| 算子优化库 `optimizations/` | 拆分为「Tier-A 高频直出库」与「Tier-B 参考样例及调优手册库」 | Tier-A（约 30–50 个高频核）走通道 A 零模型直出；Tier-B 长尾核、`skeletons` 与 `playbooks` 按算法标签和指令信号做领域 Top-K 召回，作为通道 B/C 的写码参考 | 停止把无法静态自动证明的无约束长尾实现继续当作自动直出候选项制造 `insufficient` 噪声 |
| 算子库 `operators/` | 轻量契约层 | 仅保留给 Tier-A `fast_path` 内核与少量高复用标准骨架使用，确保每一条入库契约都有可机检的 `applicability` 与验收样例 | 停止为单项目长尾核同步堆砌一套 `plan9_whole.py` 模板与无条件 `operators/*.json` 包装壳 |

为确保三库保持精简同时不损失长期复用积累，设立显式的晋升门槛：只有当一个通过通道 B 或通道 C 合成验证的 C/ACLE 函数同时满足「跨 3 个及以上独立 Go 项目反复出现」「Go 签名与输入输出契约稳定」「存在完整可机检的 `applicability` 前置证明与独立正反验收用例」「鲲鹏实机对比纯 Go 具有可重复实测收益」4 项条件时，才由资产维护流程（[go-kunpeng-asset-harvester](file:///home/ashes/Workspace/kunpeng-devkit_dev/tools/go-kunpeng-asset-harvester)）将其沉淀晋升为 Tier-A 确定性内核。

## 5. 纯鲲鹏环境下的验证体系与性能择优

整个验证流程固定在鲲鹏 Linux/arm64 机器上自动推进，以「静态红线 + 动态差分 + 实机对比」互相补位：

1. 静态合规门禁（不可被动态测试替代）：由 `plan9-analyzer`、`c2plan9.py` 与 [go_verify_gate.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/go_verify_gate.py) 共同检查 ABI0 参数/结果槽宽度与全路径回写覆盖、GC 指针槽写入约束、构建标签双架构互斥编译、`go vet`/`asmdecl` 与 `.abi0` 导出符号一致。
2. 自动化差分与反例迭代：面向每个被修改的 Go 入口函数自动生成差分驱动测试矩阵，覆盖边界长度（0 至页边界跨越）、指针非对齐切片偏移、基于 `alias_risks` 生成的前向/后向切片重叠场景、极值/特殊数值与随机种子样本。差分引擎在鲲鹏按三档预言机优先级运行：纯 Go 基线原生差分、交叉编译 `GOARCH=amd64 go test -c` 后经 `GOMAXPROCS=1 GODEBUG=asyncpreemptoff=1 qemu-x86_64 -cpu max` 导出的黄金向量对比（遇到老版本 QEMU 不支持的指令触发 `SIGILL` 时自动捕获降级）、以及仅依靠既有包单测加算法不变式（此时标记 `review-required`）。测试失败时导出包含入口、长度、重叠状态、输入十六进制切片与期望/实际输出首个差异偏移的结构化最小反例 JSON 喂回模型，单入口最多执行有界修复轮次（默认 3 轮），避免无止境试错。
3. 鲲鹏 920 同入口多档位测速与止损选择：等价验证全绿后，由 [plan9_verify_entries.py](file:///home/ashes/Workspace/kunpeng-devkit_dev/migration/source-migration/go-kunpeng-migration/scripts/plan9_verify_entries.py) 在鲲鹏真机同一入口对比 `SVE`/`SVE2`、`NEON`、`scalar` 编译变体及 `-tags noasmtest` 纯 Go 基线吞吐。依据实测几何平均选定最快且无显著短包退化的版本；对少数实机 profile 证实仍受 Clang 循环序言或局部发射瓶颈拖累的极热函数，拿 `c2plan9.py` 产出的已过测 `.s` 作为底稿做微调，随后仍须重新通过同一套差分与门禁校验。

## 6. 已知边界、风险与非目标

| 风险点 | 具体表现 | 架构应对方式 |
| :--- | :--- | :--- |
| 差分测试非形式化证明 | 特定大整数进位链、极罕见控制分支或特殊 NaN 位型可能未被随机测试命中 | 将项目完整原仓 `go test`、静态 ABI0/GC 红线与针对性边界模板（全 0xFF 进位、2 幂次前后、非对称重叠）强绑定到差分前置集合 |
| 旧版 QEMU 遇到部分 AVX-512 指令崩溃 | 低版本 `qemu-x86_64` 在部分 AVX-512 变体、GFNI 或 VAES 上可能抛出 `SIGILL` | 阶段 1 只读探测 QEMU 版本与指令能力；运行期捕获退出码后自动降级至纯 Go 差分或包单测预言机，不阻断流水线 |
| 极短叶函数的 Clang 序言开销 | 指令少于约 20 行的热点短函数经 Clang 编译有时会多出栈保存或对齐指令 | 优先纳入 Tier-A 模板直出或短标量批量生成；仅在实机基准确实落后时局部微调其已验证 `.s` 产物 |
| 严格无模拟器离线环境下的孤岛纯汇编 | 无纯 Go 基线、单测极弱且环境禁用任何模拟器时，无法自动化证明计算等价 | 保留清晰 `review-required` 诊断标识交人工核对，严禁通过伪造“已验证”或退回空操作蒙混过关 |

设计明确声明以下非目标：不把 `plan9-analyzer` 改造成通用 x86 数值仿真器或全自动反编译器；不在缺少可复现收益数据时为单仓库偶现函数新增刚性整核识别模板；不允许大模型绕过 `c2plan9.py` 直接从零撰写未验证的多百行手写 arm64 Plan 9 汇编。
