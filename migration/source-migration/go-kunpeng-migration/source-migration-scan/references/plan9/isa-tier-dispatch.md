# 多档位项目迁移参考（amd64 CPU 分层结构 → arm64 档位重建）

> 定位：源侧 CPU 档位（GOAMD64 / ArchLevel / 多内核变体）识别、源档选择、arm64 目标阶梯构建、候选池与选型的**单一事实来源**。指令映射归 [go-plan9-amd64-arm64-mapping.md](go-plan9-amd64-arm64-mapping.md)，P0 门禁归 [p0-experiments.md](p0-experiments.md)，真机打分归 plan9-operator-workflow.md「阶段 5 及 6」——本文档不重复（见 §6）。

> 由 4.2.2 的"多档位项目分流（条件执行）"段在检测到多档位结构时调用。机械排序用 `$SKILL_DIR/scripts/plan9_tier_select.py`，输入 `cpg.json` + `matches.json`（可选 `rule-coverage.json`），输出为**提案**；agent 确认分组后才进入深读。

## 架构事实（分发设计的依据）

- **AArch64 强制包含 NEON（ASIMD）**：不存在不带 NEON 的 ARMv8-A 64 位 CPU。SVE（FEAT_SVE）是可选拓展，必须叠加在完整 AArch64 基线之上——**支持 SVE 的机器必然支持 NEON**，架构上不存在"只有 SVE 没有 NEON"的 CPU。寄存器设计即证据：SVE 的 Z0–Z31 低 128 位复用 NEON 的 V0–V31。
- 因此目标侧分发链 **纯 Go → NEON → SVE** 单调安全：NEON 档是所有 arm64 机器（含 SVE 机器）都合法可用的最低向量档，无需为"SVE 机器跑 NEON"做额外能力探测；唯一门控是 SVE 快路用 HWCAP_SVE（及 VL 检查）守卫，不支持则落 NEON。

## §1 识别源侧多档位结构

满足以下任一形态即按本文档执行；全部不满足时不触发，常规流程不变。

| 层 | 约定 | 例子 |
|---|---|---|
| 检测层 | `detect_*.s` 用 CPUID/特性寄存器掩码阶梯返回单调档位，缓存到包级变量 | `internal/cpu/detect_amd64.s` → `cpu.ArchLevel` |
| 命名层 | 汇编内核符号带 `ArchV<n>` / `V<n>` / `v<n>` 后缀 = 分发的最低门槛 | `lz77Asm4kL12V1`、`decodeHuffmanAsmArchV3` |
| 分发层 | Go 宿主 `if ArchLevel >= n` / `switch` / init 函数指针挑选内核；宿主守卫出现在 CPG 的 `go_condition` | `decode_amd64.go` 的 `cpu.ArchLevel >= 3` |
| 文件层 | 真汇编 `*_amd64.go/.s` + 纯 Go 回退 `*_other.go` + build tag（如 `noasmtest` 强制 V0）三件套 | 共享参考 §2.4 |

CPG 中的档位证据字段（提取器以 `--amd64-level` 对应构建时 GOAMD64 出图，见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md) 阶段 4）：

- `build_context.amd64_level`：本轮出图的 GOAMD64 档位（源构建条件不同时分别出图）。
- `go_hosts[].assembly` / `go_hosts[].calls[].target`：入口 → 汇编函数的声明与调用边；`calls[].lexical_guards` 即分派守卫条件（如 `cpu.ArchLevel >= 3`），**逐入口登记为实际分派证据**。
- 未被任何宿主声明或调用链可达的汇编函数：抽取器标为 inactive（块级 `reachable=false`）——**未接线的档位变体不作为迁移源**（例：项目里存在但 Go 宿主从未引用的 V3/V4 内核）。
- 汇编内部的直接调用沿指令 `callee` 边可达（包装函数 → 各档内核）。

## §2 源档选择漏斗（E 覆盖驱动）

同一入口存在多个档位变体时，**按本漏斗执行，禁止逐档通读汇编正文**。

**第一步：机械排序（`plan9_tier_select.py`，提案）。** 脚本按命名约定剥离 tier 后缀分组变体，剔除未接线成员，对每个变体统计其命中的映射语料规则的 E 覆盖情况，输出排序表和每变体的待深读区域 ID：

- 语料状态三值来自 `plan9_pipeline.py coverage` 输出的 `atoms[].status`：`has-executable-forms`（可执行）/ `implementation-gap`（部分实现缺口）/ `corpus-gap`（语料缺口）；`host-metadata` 不计入分母。
- **E 覆盖完整度优先**：`E 覆盖率 = has-executable-forms 数 ÷ 可执行+缺口总数`，完整者胜出。E 覆盖并列时按档位号降序（结构更丰富且证据齐备者优先）。
- 既有"AVX2 可优先于 AVX-512"的例外由此自然实现：AVX-512 的掩码访存、scatter/gather 形式通常为 `corpus-gap`，覆盖率更低即自然落选。E 覆盖并列时 agent 仍可按语义保持难度**显式降档**（选 AVX2），须在 `source_changes.txt` 登记理由。
- 缺 `rule-coverage.json` 时脚本降级为"仅接线与匹配状态排序"，输出中标注 `coverage_joined: false`，此时 agent 补跑 `plan9_pipeline.py coverage` 后重跑。

**已知盲区（z2 实证）**：CPG 当前**不识别** `init()` 函数值赋值与 `switch` 分派形式的档位接线（go_hosts 的 calls/lexical_guards 只覆盖直接调用与 if 守卫）——此类入口必须人工核对全部变体的接线状态与 E 覆盖率（z2 案例：encodeTokens 的 V3/V4 双档经 init() 分派，E 覆盖手工计算 V3 0.58 > V4 0.49 后显式降档选 AVX2；hosts.go 的 init 追踪为登记的后续项）。未核对的变体一律按死变体处理，不进深读也不欠证明义务。

**第二步：agent 确认。** 脚本输出是提案：确认命名分组没有把无关函数并组（调 `--tier-pattern` 修正）；对推荐档执行契约等价核对——入口契约、代表性负载覆盖、实际并行计算区域（排除标量 VEX 形式与向量寄存器暂存）——核对要求见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md)"阶段 4 优先选用源向量版本"，本节不重复。

**第三步：深读纪律。** 只深读被选档位的区域（脚本输出的 `regions_to_read`）。其余变体仅在 `$WORK_DIR/reports/source_changes.txt` 按"合并覆盖的其他源符号"登记（符号、档位、未选原因），**正文不读**。

源侧没有向量版本的入口不适用本漏斗，按算子流程从标量源图归纳 SVE 候选（"任何可行的 SVE 方案都必须生成候选"不变）。

## §3 arm64 目标阶梯构建

**分发合同不变，层级内容按 arm64 自身谱系重建；源阶梯是输入不是模板，不强求一比一。**

合同层（与 amd64 源侧同构）：

- 单调档位整数 + `>=` / `switch` 分发 + 直接调用定路径（禁热路径函数变量钩子，见 [arm64-performance-patterns.md](arm64-performance-patterns.md) 定式 1）。
- **逐路径档位保留**：源侧某热路径停在低档（如 LZ77 停在 SSE 档），目标侧对应路径也按实测选层，不盲目追高档。
- 每层都有回退；`noasmtest` 类负向 build tag 语义保留，用于验证纯 Go 回退。

漏斗输出自带证据分级：每个变体的 `wiring.level` 区分 `call`（真实调用边，裁决级）与
`declaration`（stub `//go:noescape` 声明边，仅召回级）；整组只有声明边时进入
`stub_orphans`（默认排除、逐条列出待确认），不进档位提案——"12 declared, 4 called"
这类假接线在工具输出中直接分层可见，无需人工二次查图。`dispatch_kind` 为
`unresolved` 时（函数值分派未追到），必须人工确认而非自动排除。

层级内容（arm64 谱系）：

| 目标档 | 内容 | 生成要求 |
|---|---|---|
| L0 | 纯 Go | 必保；功能参考、实测基线、运行回退 |
| L1 | NEON（定长 128 位） | SIMD 路线内核默认生成（§4）；标准 tail 收尾 |
| L2 | SVE（VLA：`whilelt` + `incw/incd`，VL 无关） | 技术可行必须生成候选；硬约束见 plan9-operator-workflow.md「SVE/NEON 候选生成约束」 |
| L2+ | 按实测 VL 特化版本 | 可选；必须带 VL 守卫（档位数字表达不了 VL，特化是例外不是默认） |
| L3 | SVE2 | 预留，当前鲲鹏不支持，不生成 |

源档 → 目标档的映射示例（由内核类型矩阵细化，见 plan9-operator-workflow.md「SIMD 前置门禁（P0）与内核分派」）：AVX2/AVX-512 向量工作区域 → SVE 候选的源参考；定宽 32B 宽乘内核 → NEON；SSE 级 → NEON 或并入纯 Go；标量源 → 归纳 SVE。**一个 arm64 档的"出身"是择优选出的单一源参考，不是与 amd64 档位等级一一对应。**

分派实现约定直接落在生成的 arm64 代码里（不生成显式档位清单产物）：

- 能力探测：arm64 无 CPUID，用 `prctl(PR_SVE_GET_VL)` + `RDVL` 映射到与 amd64 `ArchLevel` 对齐的整数（build tag `arm64 && linux`，非 linux 提供返回 0 的回退文件）——详见共享参考 §2.4。
- 正交能力位单独探测、不挂档位：CRC32（`FEAT_CRC32`，鲲鹏 920 必有）、LSE 等逐特性核对与回退。
- SVE 快路守卫 `HWCAP_SVE`（及 VL 子门槛如 `ZCNTW==8`），不满足落 NEON；NEON-only 机器永不分发 SVE 代码路径。**auxv 不可信环境（沙箱屏蔽 AT_HWCAP，920B 实测：cpuinfo 报 SVE、C 探针可执行，但 auxv 的 ASIMD/SVE 位缺失）必须回退**：检测层解析 `/proc/cpuinfo` 的 `Features` 行（标准做法），或直接用 `prctl(PR_SVE_GET_VL)` 探测（系统调用，不经 auxv，天然免疫）；仅依赖 Go runtime `cpu.ARM64.HasSVE`（内部读 auxv）的分发在此环境会误判无 SVE。
- 内核命名沿用 `ArchV<n>` 式约定，`<n>` = 分发最低门槛。

## §4 候选池与选型（默认双候选）

SIMD 性能路线的每个内核**默认生成 NEON 与 SVE 两份候选**（分派矩阵判定禁走 SVE 的内核类型除外——串行位流、定宽宽乘等仅生成 NEON 候选，见 plan9-operator-workflow.md 内核分派矩阵）：

1. **NEON 候选默认必生成**：保证仅支持 NEON 的机型（老鲲鹏 920/TaiShan V110）可用；依据 §0 架构事实，它在任何交付机器上都是合法向量档。
2. **SVE 候选可行即生成**（"任何可行的 SVE 方案都必须生成候选"不变）。
3. **SVE 机器上双候选同机同轮实测**（外部保证运行机制支持 SVE，可直接比较）：per-kernel 谁快交付谁——判定沿用 dominates 规则（至少一个 workload 显著改善且无显著退化；多个合格逐对比较；无显著差异保留既有选择），见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md) 阶段 5 与 `plan9_verify_entries.py`。NEON 更优的函数**交付 NEON 内核**，机器有 SVE 不代表每函数都用 SVE。
4. **NEON-only 机器**：HWCAP 门控只分发 NEON；SVE 候选留档不发。
5. 规模分化出口不变：不同输入规模各有胜负时，按实测阈值准备分派候选或另建带长度分派的候选——把组合问题转为运行时分派，而非测全组合。

范式隔离与 NEON 候选规范（含 `--use-neon-truth`、老鲲鹏 920 交付边界）：见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md)「SVE/NEON 候选生成约束」，不在此复述。

## §5 验证清单（档位与分派）

随 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md) 阶段 5 执行，档位相关最小集：

- **分派测试先行**：`dispatch_tags` / `dispatch_tests` 具名分派测试通过后才计时；分派探针标签不参与计时构建。
- **禁能回退**：模拟不支持目标档位（降档环境变量/遮蔽能力位），验证回退路径接管且状态交接正确。
- **机器字核对**：向量候选在正常标签下链接真实包测试程序，按符号和偏移核对机器字并保存 ELF 摘要——证明运行时真分派到了该档内核。
- **逐档 × workload 覆盖**：性能样本取完整业务入口（含守卫与宿主分派），workload 覆盖不同输入规模三档。

## §6 分工边界

| 主题 | 归属 |
|---|---|
| 逐指令映射规则（含 AVX-512 子族） | [go-plan9-amd64-arm64-mapping.md](go-plan9-amd64-arm64-mapping.md) |
| P0 门禁实验 | [p0-experiments.md](p0-experiments.md) |
| SVE/NEON 候选生成约束、内核分派矩阵、择优纪律 | [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md) |
| WORD 编码 | [go116-word-encoding.md](go116-word-encoding.md) |
| **档位识别、源档选择、目标阶梯、候选池、分派验证** | 本文档 |
