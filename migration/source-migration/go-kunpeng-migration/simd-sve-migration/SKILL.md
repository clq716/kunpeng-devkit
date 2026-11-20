---
name: simd-sve-migration
description: Go 鲲鹏迁移的 SIMD/SVE 性能迁移子 Skill。作为 go-kunpeng-migration 阶段 4.2.2 的专项路线被调用，处理性能敏感项目的 amd64 Plan9 SIMD 汇编（SSE2 及以上）到 arm64 SVE Plan9 的转换：P0 门禁实验（工具链/抢占安全/硬件勘察）、多候选生成与真值校验；性能择优在阶段 5 §7.1 专项验证执行。不处理 CGO intrinsics（走 4.2.3 SIMD_STRATEGY）、非 SIMD 的标量汇编（走 4.2.2 常规流程）和 AMX tile 指令（拒绝并要求算法级重写）。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# SIMD/SVE 性能迁移子 Skill（amd64 Plan9 → arm64 SVE，鲲鹏 920 系列目标机）

> 机型命名统一说明：本 Skill 及参考库中的验证数据来自两台 Kunpeng 920——**920 V200**（2×64 核 256 线程 / openEuler 24.03 / gcc 12.3.1，P0 三实验与 Skill 3 数据）与 **920B**（8 核 2.9GHz / openEuler 22.03 SP3 / gcc 10.3.1，fastgo 四/五轮端到端验证）。两台均支持 SVE（VL=256bit）与 FEAT_CRC32；历史文档中"920B/920 V200"混用处按本说明归一，具体数据出处以各 reference 标注为准。

## 定位与触发条件

本子 Skill 是 [源码迁移扫描与适配](../source-migration-scan/SKILL.md) 4.2.2 的**专项性能路线**，非默认路径。仅当同时满足以下条件时由阶段 4 委托调起：

1. 待迁移项为**手写 Plan9 汇编且含 SIMD 指令**（SSE2/SSE4.x/AVX/AVX2/FMA3/AVX-512，非标量汇编）
2. 阶段 3 用户决策对该汇编项选择了 **SVE 性能路线**（区别于 4.2.2 常规的手写 arm64 汇编 / 纯 Go 替代 / 禁用）——"是否性能敏感、是否值得为性能引入 SVE 专项成本"是用户在阶段 3 阻塞式提问中的显式判断，agent 不代为裁定；待确认项 context 已注明 P0 门禁与专项验证成本
3. 用户接受 SVE 路线的附加成本（P0 实验、多候选验证、阶段 5 真机择优）

架构决策：AVX→SVE 直连（VLA 范式强制），NEON 仅为独立附属参考（范式隔离，见 Skill 2），真机多候选择优。**本路线不与 CGO 的 `SIMD_STRATEGY`（neon/ksl/disable）共用决策**——Go Plan9 汇编与 CGO 各自独立决策（与 plan9 参考 §2.4 一致）。

**当前状态：P0 三实验已在 Kunpeng 920 V200 真机完成回填**（见 [references/p0-experiments-920v200-results.md](references/p0-experiments-920v200-results.md)）。实测结论：路线 C（WORD 机器码）可用、抢占零错误、VL=256bit。仍标 `[待验证]` 的仅剩 perf PMU 事件清单与 NUMA 绑核方案。

**与主流程的契约**：
- 遵循双架构兼容原则：产物为 `_arm64.s` + build tags，**不改动原 `_amd64.s`**
- 候选与中间产物落 `$WORK_DIR/reports/sve-candidates/`，仅将最终选定产物集成到工作目录的项目副本（沿用项目已有 `avx`/`sse` 分层命名，同层加 `sve`）
- 改造记录、验证计划、P0 实验结果写入 `$WORK_DIR/reports/fix_history.txt` / `source_changes.txt`（与阶段 4/5 证据契约一致）
- 性能择优闭环（本文件 Skill 3）在阶段 5 编译通过后作为 Go 汇编专项验证的一部分执行（见 sourcecode-build-verify/SKILL.md §7.1）

---

## 第 0 步：P0 门禁实验（未通过前禁止执行 Skill 1 转换）

以下三个实验的结果决定后续所有硬约束的具体取值。920 V200 真机已回填（P0-1/P0-2 已验证，P0-3 部分验证），详见下方状态列与 [references/p0-experiments-920v200-results.md](references/p0-experiments-920v200-results.md)。

| 编号 | 实验 | 决定的东西 | 执行时机 | 状态 |
|------|------|-----------|---------|------|
| P0-1 | 用项目实际 Go 和构建参数验证所选编码能生成、汇编并链接最小 SVE 内核 | 记录项目工具链、编码方式与机器码核验结果 | 阶段 4 生成，阶段 5 在目标机运行 | 920 V200 实验中的 go1.16.15 与 go1.24.6 拒绝所测助记符，WORD 路线通过 |
| P0-2 | 抢占安全：多 goroutine 并发压测 SVE 函数（开 GC、开异步抢占），验证输出稳定性 | Skill 1 的安全约束、是否需要 `GODEBUG=asyncpreemptoff=1` 或 runtime 补丁 | 静态部分（工具链补丁核查）阶段 4；运行压测在阶段 5 专项验证 | **已验证**：32×2000 轮 + GC 压测零错误，无需关抢占 |
| P0-3 | 硬件勘察：920B 上确认 `/proc/cpuinfo` 含 `sve` 标志、RDVL 实际读数、perf PMU 事件可用清单 | Skill 3 的打分函数事件表；SVE 相对 NEON 的收益上限判断 | 本子 Skill 被调起时（阶段 4），可与 P0-1 并行 | **部分验证**：SVE 标志齐全、RDVL=32B(VL=256bit)；PMU 事件清单待补 |

P0 任一失败的处理：P0-1 无可用路线或 P0-3 确认目标机无 SVE → **回退 4.2.2 常规流程**（手写 arm64 NEON 汇编或纯 Go 替代），并在 fix_history.txt 记录回退原因，不强行继续 SVE 路线。

详细实验步骤见 [references/p0-experiments.md](references/p0-experiments.md)；
920 V200 实测回填（含 Skill 3 数据与打分经验）见 [references/p0-experiments-920v200-results.md](references/p0-experiments-920v200-results.md)。

### 工具链路线表

| 路线 | 适用条件 | Skill 1 产物形态 |
|------|---------|-----------------|
| A / B. 用项目实际使用的 Go 工具链生成助记符 | 选择原生助记符，项目汇编器和构建参数支持所需指令及操作数 | 含 SVE 助记符的 `_arm64.s` |
| C. 专项用 sve-as 生成 WORD | 专项指定 WORD，sve-as 支持所需形式 | `_arm64.s`、原指令和编码清单 |
| C′. 专项用 GCC 和 objdump 提取 WORD | 专项指定 WORD，目标汇编器支持所需 ISA | 同上，生成方法见 [GCC 与 objdump 实例](references/go116-word-encoding.md) |

### 专项指定 WORD

阶段三在 `$WORK_DIR/reports/plan9_decisions.json` 保存 4.2.2 的专项委托，例如 `{"stage":3,"simd_sve":{"scopes":["decode"]}}`。专项为委托范围内的 SVE 候选明确选定 WORD 后，主流程直接按 WORD 生成，即使项目汇编器支持同一助记符。已有委托即为该范围的依据，无需追加 WORD 授权、逐项确认或先取得原生助记符被拒的结果。用户明确禁用 WORD 或另行限定 WORD 范围时，以用户约束为准。未指定 WORD 的公共生成继续使用原有 `auto` 决策。

- 公共模板生成入口在原生成参数上使用 `--encoding word --decisions "$WORK_DIR/reports/plan9_decisions.json" --scope "$SCOPE" --feature sve`。`SCOPE` 取阶段三记录中本候选所属的精确范围。公共后端使用 LLVM MC 或 Clang 编码。
- 专项独立采用 C / C′ 时，生成前核对同一份委托、范围及用户约束。保留候选 ID、WORD 选择、决策文件及摘要、作用范围、原始指令、编码器版本和参数、反汇编及产物摘要，供阶段五复核。sve-as 或 GCC/objdump 的参数仅用于对应的专项生成链。
- 将 C / C′ 候选纳入公共 `regional_sve` 交付时，保存独立产物，把相同的原始 SVE 指令写成经资源计划审阅的汇编宿主中的 `// SVE: <指令及操作数>`，按既有资源计划用 `compose --encoding word` 直接生成公共清单。逐条对照两份产物中对应的 SVE 指令字。分支目标、符号和重定位按实际宿主核对。仅有裸 WORD 的文件缺少重放所需证据。若公共后端无法可靠表达所需形式，记录具体缺口和专项独立验证结果，公共交付标记待验证。[生成与重放](../references/plan9-replay-and-delivery.md#阶段-4-的检索与生成检查)
- 所有路径都沿用项目 Go 版本和实际构建参数，保留运行时 ISA 分派。阶段五核对链接后指令字并在支持目标 ISA 的机器上验证真实入口。

---

## 第 0.5 步：内核分类与路线分派（决策矩阵，替代逐项问用户）

> 背景：fastgo 首迁实践证明，"逐内核翻译现有 SIMD 汇编"路线即使全部择优成功，端到端也只有 +0.8%——因为被翻译的不是端到端瓶颈。本步骤把"选哪个内核、走哪条指令集路线"从**逐项问用户**改为**矩阵预置 + 一次性确认**。

执行顺序：**先做端到端 profile（阶段 5 产物或项目已有 benchstat），再分派路线**。没有 profile 数据时，按"该内核在 amd64 全量汇编中的占比 + 是否位流串行"静态预估，并在阶段 3 告知用户"端到端占比 <5% 的内核只做 P2 记录，不投入转换"。

### 内核类型 → 路线分派矩阵（写死，仅矩阵未覆盖的类型才升级给用户）

| 内核类型 | 特征 | 路线 | 依据 |
|---|---|---|---|
| 位流/熵编解码（bit-reader、Huffman、token 打包） | 串行依赖、定宽数据、寄存器驻留表 | **NEON 移植（Skill 2）**，禁走 SVE | codex 实证 Decode 端到端大幅提升（数据见 gap-analysis §1）；定宽位流逻辑可复用 NEON 实现 |
| 哈希/校验指令（CRC32、Adler 类） | 单指令硬件原语 | **逐指令等价映射**（CRC32L→CRC32CW 等，见 plan9 参考 §2.4），禁改标量 | 详见 plan9 参考 §2.4（含 fastgo 误判教训） |
| 宽度敏感吞吐内核（长匹配、大块 gather/copy） | 数据并行、宽度可变收益 | **SVE（Skill 1，路线 C'）** | VLA 一次覆盖未来机型 |
| 查找表/散列桶遍历（gather/scatter） | 不规则访存 | 谓词化 ld1w/st1w（Skill 1） | codex 与首迁同路线 |
| 标量敏感/控制密集（跳转表、启发式） | 分支为主 | **保持 Go**，不动 | 向量化收益为负 |
| 定宽 32B 块哈希/模乘内核（AVX2 源含 vpmuludq 类零扩展宽乘） | 32×32→64 位宽乘无 SVE 单指令对应物 | **NEON（Skill 2, umull/umull2 位宽乘）**，禁走 SVE | highwayhash 实测（2026-11-16, 920B PMU 硬计数器）：NEON IPC 1.99 vs SVE 1.09，后端停顿 64.7% vs 80.7%——SVE 模拟位宽乘多出 sel+谓词 mul 且拉长依赖链，NEON 稳定快 21%；属指令集能力差异，非写法可修 |
| **已有已签收 arm64 参考实现** | 项目内或关联仓库存在验证过的 arm64 汇编 | **路线 D：整体移植**（见下） | 已验证资产 > 重新翻译 |

### 路线 D：参考实现整体移植（优先级高于一切转换路线）

1. 触发：项目存在历史签收/生产在用的 arm64 汇编资产（如 fastgo 的 codex 14-patch 系列）。
2. 动作：**整文件搬运 + 适配构建标签与符号名**，不逐指令重写、不"顺手优化"；保留原实现的注释与结构。
3. 验证：移植后在目标机重跑 noasmtest 对拍 + 基准，以 benchstat 端到端出结论。
4. 例外声明：feedback 中"禁止复制粘贴式迁移"针对的是**跨架构逐指令抄改**；路线 D 是**搬运同架构已验证资产**，不受该条约束，但必须在阶段 3 明示来源与签收证据。

### 用户交互契约（写死）

- 阶段 3 只问**一次**："按上述矩阵分派，P0 主攻 = <profile 得出的 top1 端到端瓶颈>，是否确认？"
- 矩阵已覆盖的内核**不再逐项提问**；只有矩阵未覆盖或 profile 与静态预估矛盾时才追加提问。
- 全部候选择优完成后必须汇报**端到端 benchstat**；禁止只拿微基准交付。

---

## Skill 1：AVX Plan9 → SVE Plan9（主链路，阶段 4 内执行）

输入：amd64 Plan9 汇编，覆盖 SSE2 及以上任意 SIMD 代际（SSE2/SSE4.x/AVX/AVX2/FMA3/AVX-512）。Go amd64 基线是 SSE2，stdlib 与历史内核多为 SSE2 写法 + 运行期特性分发，纯 AVX 起手的是少数——识别输入属于哪一代后按同一流程转换。真值基准：原始 amd64 内核在同代指令集上的输出。

### 硬约束（写死，不可协商）

1. **必须使用 VLA（向量长度无关）范式**：`whilelt` 谓词驱动循环 + `incw`/`incd` 步进。禁止手动固定步长 + 单独 tail 分支。
2. **禁止硬编码通道数**：不允许出现 `.4s`、`.8d` 等定宽后缀思维，禁止假设 VL=128/256/512。
3. **禁止从 NEON 实现复制循环结构**：NEON 版本仅作数值真值对照（见 Skill 2），循环步进、分块、展开因子完全独立推导。
4. **SVE 内核中禁止 CALL，且单一入口单一出口**：调用其他函数会触发 goroutine 调度点，Go 1.16 runtime 不保存 Z 高位与 P 寄存器（P0-2 已在 920 V200 真机验证），CALL 前后状态不一致。所有计算状态放内存。**GAS 内核体内同样禁止出现多个 `ret`**——路线 C' 生成器只剥离最后一个 `ret`，中途 `ret` 会混入 WORD 流破坏 Go 调用约定（2026-11-16 fzf 冒烟实测：体内第二处 `ret` 导致返回值高位脏数据）。所有出口收敛到单一标签（如 `9f`），由生成器统一补 Go 尾声。
5. **对齐处理**：amd64 AVX 依赖非对齐访问（`MOVU*`），SVE 连续加载（LD1W/LD1D）要求元素对齐。入口必须有对齐探测 + 标量 prologue，对齐后再进入向量主循环。
6. **正确性分级**（禁止一刀切 bitwise）：
   - 逐元素运算（对位 FMA 结构保持）：输出与 AVX 基准 bitwise 一致，不过即淘汰。
   - 归约/横向操作（FADDV 等）：结合顺序与 AVX 必然不同，采用标量参考值 + 容差判定（`|x-ref| ≤ tol`，tol 按算子精度需求在用例中显式声明）。
7. **产物**：`_arm64.s` 文件（build tags 保护）+ 单元测试（与原始 amd64 输出比对的测试用例，含边界长度：0、1、VL-1、VL、VL+1、非对齐起点）。非对齐维度必须覆盖起点偏移 1..7 的每个切片偏移（2026-11-16 fzf 冒烟补入：仅测长度边界不足以暴露谓词窗口类 bug）。候选全部通过正确性测试后交 Skill 3 择优，未选定前候选不入源码树。真值测试必须附**状态变化哨兵断言**：n 超过块阈值时输出/state 必须发生变化（2026-11-16 highwayhash 实测补入：谓词残留型静默 no-op——候选不 crash、不脏写、state 原样返回，等值测试虽能兜住但定位极难；哨兵断言直接钉死症状，常见根因是生成器把 "sub+条件跳转" 直译为非置位 sub，条件分支消费调用方残留 flags）。
8. **AMX 排除**：输入若含 AMX tile 指令（TDPBF16PS/TDPBSSD 类），本 Skill 拒绝转换并报告——arm64 侧对应物是 SME（矩阵扩展），920B 不具备，AMX 内核需算法级重写而非指令级翻译。同理，SSE 之前的 MMX/x87 时代的代码不在本 Skill 范围。
9. **FMA 结构保真**：已融合的 `vfmadd*` → SVE `fmad`/`fmla`；分立的 `vmulps`+`vaddps` 必须保持分立，禁止顺手融合（单次舍入 vs 两次舍入，bitwise 直接挂）。融合状态跟随源码，不可改变。

### 候选生成规则

每次转换从 [references/sve-idioms.md](references/sve-idioms.md) 候选模板库中选 **2~3 个**有代表性的变体生成（基础 whilelt / 谓词复用 / 分块预取 × 展开因子等正交维度组合），禁止自由创造模板库之外的写法。候选必须全部通过正确性测试后交给 Skill 3。

### 开关：`--use-neon-truth`

- 关闭（默认）：只用原始 AVX 输出当真值，主链路保持干净。
- 打开（调试模式）：同时生成 NEON 版本做二次交叉比对，仅在 SVE 正确性难调时启用。

---

## Skill 2：AVX Plan9 → NEON Plan9（附属，按需触发）

**不默认串联。** 仅两种情况触发：
1. Skill 1 反复真值对齐失败，需要一份 NEON 作算法逻辑参考（对照数值，不对照结构）；
2. 业务需要交付仅支持 NEON 的老鲲鹏 920 版本（P0-3 确认目标机无 SVE 时的回退产物）。

规则：固定宽度范式 + 标准 tail 处理；输出只作独立交付物或数值对照，**永不自动喂给 SVE 生成器**。详见 [references/neon-subskill.md](references/neon-subskill.md)。

---

## Skill 3：SVE 候选真机评估择优（阶段 5 §7.1 专项验证执行）

**必须在交付目标 920B 本尊上执行**，不可在其他 SVE 开发机上替代（微架构、VL 可能不同，打分不可迁移）。若 920B ≠ SVE 开发机，此环节只能在 920B 上跑。

流程：
1. 记录环境真值：`RDVL` 实际向量长度、`/proc/sys/abi/sve_default_vector_length`、核绑定的 NUMA 节点。`[待P0-3]`
2. 跑单元测试，淘汰正确性不过的候选（按 Skill 1 的分级标准）。
3. perf 采集：instructions、cycles、IPC、cache misses。FMA 吞吐 / stall 类事件需先在 920B 上用 `perf list` 确认 PMU 可用性后再进打分函数。`[待P0-3：事件清单]`
4. 对照组：加入充分展开的 NEON 版本作性能对照。带宽受限算子上 NEON 可能不输 SVE，**per-kernel 谁快交付谁**（此为性能对照，不违反 NEON 范式隔离）。
   实测补充（920 V200）：**必须同时看内核微基准与端到端基准，两者冲突时以端到端为准，落选内核保留运行期开关而非删除**。完整案例数据（matchLen 微基准 +142% 但端到端持平、token 反交织 -3%、codex 签收版对照）见 [e2e-gap-analysis-fastgo-920v200.md](references/e2e-gap-analysis-fastgo-920v200.md)。
   基准纪律（2026-11-16 highwayhash 实测补入）：**多候选择优必须同进程同轮跑**，禁止跨进程拿数字直接比——进程级布局/热噪声实测可达 10%（首轮单独进程 4.73 GB/s vs 同进程复测 5.20 GB/s，会得出错误结论）。同进程长跑仍有**轮内位置效应**（基准在序列中的先后位置影响实测 ~8%，highwayhash 1K 档全量跑 -7.9%、隔离重跑消失），关键交付结论须用"隔离重跑复核"确认后方可定稿。
   微基准输入分布纪律（2026-11-16 klauspost/compress s2 实测补入）：**LZ77 匹配类内核的择优基准必须覆盖 avg-match-len 三档（短/中/长，如 16/64/256B）**——同一批候选在长匹配分布下纯 VLA +91%、短匹配分布下 -14%（标量基线反超），只测单一长度档会得到方向性错误结论。端到端落地按目标项目实测匹配长度分布加权；短匹配主导且加权后无正收益时，按"择优后仍不落地"记录（候选留档，源码树不动）。
5. 按打分函数选最优；打分权重（吞吐 vs cache vs 稳定性）在 P0-3 完成后按 PMU 实际可用事件定稿。选定产物进工作目录的项目副本，其余候选留档 `$WORK_DIR/reports/sve-candidates/`。
6. 可选交付形态：VLA 主版本 + 按实测 VL 特化版本，运行期 HWCAP + RDVL 分发。最终交付产物必须包含 VLA 版本。
7. 结果（选定候选、性能数据、P0-2 压测结论）写回 `$WORK_DIR/reports/fix_history.txt`，供阶段 6 汇总。

### runtime 抢占与 SVE 状态（P0-2 已验证，防御性写法保留为硬约束）

P0-2 在 920 V200 真机验证通过：32×2000 轮 + GC 压测零错误，**无需关抢占**。结论成立的前提是 Skill 1 硬约束 4（SVE 内核禁止 CALL、单一入口单一出口）的防御性写法——runtime 抢占保存不覆盖 Z 寄存器高位与 P 谓词寄存器，任何引入调度点的写法（CALL、栈增长可能）都可能破坏 SVE 状态。因此：硬约束 4 长期保留；Skill 3 判定无需再执行"P0-2 未通过前"的 N≥10 次重复跑协议，常规一次通过 + 抽样复跑即可。

---

## Skill 0：公共参考库索引

各 reference 的读取入口与读取权限以正文引用处为准（P0 节、第 0.5 步、Skill 1/2/3 各节内均已逐一链接）；本表只补充两项正文未覆盖的入口约定：

- [references/neon-subskill.md](references/neon-subskill.md)：仅 Skill 2 可读取；Skill 1 禁止优先查阅（范式隔离）。
- [references/validation-targets.md](references/validation-targets.md)：SVE 路线**实机验证目标库**（第一档冒烟 / 第二档核心 / 第三档复杂案例 + 明确排除清单 + 实机执行顺序）。任何针对本 Skill 的流程契约验证、模板校准、打分权重定稿，都必须从该库选目标并按其执行顺序推进；每个目标的测试结论按本文件契约写 `fix_history.txt`，回流项（P0 真值、模板库修订、打分权重、正确性分级边界案例）回改本 Skill 及参考库。
- ARM ACLE DDI0589、learn.arm.com SVE 迁移指南、Go doc/asm：外部资源，P0-1 定路线后按选定工具链版本锚定。

---

## 未完成事项清单（在 920B 环境上补齐）

- [x] P0-1/2/3 三实验执行并回填真值（工具链路线 = C' WORD 编码；抢占 = 零错误；VL = 256bit）
- [x] 920B 第四轮真机验证回填（2026-11-12，另一台 920）：标杆复现成功（NEON -31.45% / SVE -37.76% / 稀疏 +180%）；迁移版稀疏回归 -91.2% 复现且加重，CRC32C 误判在源码坐实；**稀疏数据基准已升级为 DEFLATE 类迁移的强制验证项**（见 e2e-gap-analysis §4）
- [ ] sve-idioms.md 中的模板从骨架补为可编译完整示例（路线 C' 的编码速查已补，见 go116-word-encoding.md）
- [ ] Skill 3 打分函数权重定稿（依赖 P0-3 的 PMU 事件清单）
- [ ] NUMA 绑核方案（920B 多路拓扑确认后补充；本次已确认 2×64 核 256 线程）
- [ ] perf PMU 事件清单实测（P0-3 剩余项）
- [ ] 与 DevKit 天成 Code Optimizer（`--simd-target=sve`）的交叉验证流程
- [x] 路线 D 实证闭环（第四/五轮，2026-11-12 完成）：codex 14 个 arm64 文件整体移植 + 二次修复（删 flate 层钩子），稀疏回归彻底关闭（+176% vs 标准库，与 codex 持平），e2e 48 项 v2(SVE) 反超 codex -2.16%。复盘与定式见 [e2e-gap-analysis-fastgo-920v200.md](references/e2e-gap-analysis-fastgo-920v200.md) §3-§5
- [ ] 实机验证目标库迭代（见 [references/validation-targets.md](references/validation-targets.md)）：第一档冒烟（fzf/nebula/ws/semantic-router）→ 暴露流程契约 bug、回改 skill 文本；第二档核心（klauspost/compress s2、highwayhash、xxhash）→ P0 真值回填、Skill 3 打分权重定稿、sve-idioms 模板实战校准；highwayhash 生成候选 vs 上游手写 SVE 对比 → 交叉验证生成质量
  - [x] 第一档 fzf indexbyte2 冒烟（2026-11-16，920B 真机）：流程契约闭环——4 候选（fwd/bwd × 变体1/变体2）全部通过穷举+非对齐真值测试、三重校验、P0-2 压测（32×2000+GC 零错误）、Skill 3 微基准（NEON 34.88 / SVE1 40.49 / SVE2 34.71 ns/op @1000B）。结论：字节搜索类算子 NEON 胜出，per-kernel 择优=NEON（fzf 已有 NEON 资产，路线 D 优先）。回改 4 项：硬约束 4 补"禁 RET/单一出口"、硬约束 7 补非对齐偏移维度、sve-idioms.md 新增搜索类 brka/哨兵/rev 定式、go116-word-encoding.md 补生成器结构约束与 objdump 比对剔除规则。920B PMU 清单与打分权重补充见 p0-experiments-920v200-results.md §第二台 920B
  - [x] 第二档 highwayhash update 内核（2026-11-16，920B 真机）：生成候选 C1（AVX2 UPDATE 宏数据流 → ptrue 满载主循环 SVE，WORD 编码三重校验）vs 上游手写 highwayhashSVE_arm64.s 交叉验证。正确性：n={32,64,96,128,1024,65536}+非对齐 off=1..7+短输入 17B no-op 语义全 PASS（vs updateGeneric 真值）。性能（同进程同轮 count=6，64K）：GEN1 ≈5.20 GB/s ≈ 手写 SVE 5.23 GB/s（差距 <1%，噪声内），NEON 6.37 GB/s 领先两条 SVE 路线 ~21%——32B 固定块+VL=256bit 下 SVE 谓词范式无宽度收益，与第一档结论互证。**生成管线质量结论：候选与手写持平，WORD 编码管线在非平凡数据流（模乘+tbl 交织）hash 内核上可用**。捕获 2 个真 bug 回改 skill：①生成器把 "sub+b.mi" 直译非置位 sub → 条件分支消费调用方残留 flags → 谓词残留型静默 no-op（state 原样返回不 crash），修复 subs 并在硬约束 7 补"状态变化哨兵断言"、go116-word-encoding.md §2.3 补"条件分支前置位校验"；②TEXT frame size 从签名推算公式（ptr 8B/slice 24B）补入 go116-word-encoding.md。基准纪律回改：候选对比同进程同轮（跨进程噪声实测 10%）。候选留档 reports/sve-candidates/，不进源码树（NEON 择优）
