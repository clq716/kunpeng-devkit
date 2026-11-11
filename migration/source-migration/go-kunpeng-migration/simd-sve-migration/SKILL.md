---
name: simd-sve-migration
description: Go 鲲鹏迁移的 SIMD/SVE 性能迁移子 Skill。作为 go-kunpeng-migration 阶段 4.2.2 的专项路线被调用，处理性能敏感项目的 amd64 Plan9 SIMD 汇编（SSE2 及以上）到 arm64 SVE Plan9 的转换：P0 门禁实验（工具链/抢占安全/硬件勘察）、多候选生成与真值校验；性能择优在阶段 5 §7.1 专项验证执行。不处理 CGO intrinsics（走 4.2.3 SIMD_STRATEGY）、非 SIMD 的标量汇编（走 4.2.2 常规流程）和 AMX tile 指令（拒绝并要求算法级重写）。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# SIMD/SVE 性能迁移子 Skill（amd64 Plan9 → arm64 SVE，鲲鹏 920B 目标机）

## 定位与触发条件

本子 Skill 是 [源码迁移扫描与适配](../source-migration-scan/SKILL.md) 4.2.2 的**专项性能路线**，非默认路径。仅当同时满足以下条件时由阶段 4 委托调起：

1. 待迁移项为**手写 Plan9 汇编且含 SIMD 指令**（SSE2/SSE4.x/AVX/AVX2/FMA3/AVX-512，非标量汇编）
2. 阶段 3 用户决策对该汇编项选择了 **SVE 性能路线**（区别于 4.2.2 常规的手写 arm64 汇编 / 纯 Go 替代 / 禁用）——"是否性能敏感、是否值得为性能引入 SVE 专项成本"是用户在阶段 3 阻塞式提问中的显式判断，agent 不代为裁定；待确认项 context 已注明 P0 门禁与专项验证成本
3. 用户接受 SVE 路线的附加成本（P0 实验、多候选验证、阶段 5 真机择优）

架构决策：AVX→SVE 直连（VLA 范式强制），NEON 仅为独立附属参考（范式隔离，见 Skill 2），真机多候选择优。**本路线不与 CGO 的 `SIMD_STRATEGY`（neon/ksl/disable）共用决策**——Go Plan9 汇编与 CGO 各自独立决策（与 plan9 参考 §2.4 一致）。

**当前状态：未完成版。** P0 验证实验依赖目标机环境，所有依赖真机的约束均标注 `[待验证]`，须在目标 920B 环境补齐真值后方可执行真实转换。

**与主流程的契约**：
- 遵循双架构兼容原则：产物为 `_arm64.s` + build tags，**不改动原 `_amd64.s`**
- 候选与中间产物落 `$WORK_DIR/reports/sve-candidates/`，仅最终选定产物进项目源码树（沿用项目已有 `avx`/`sse` 分层命名，同层加 `sve`）
- 改造记录、验证计划、P0 实验结果写入 `$WORK_DIR/reports/fix_history.txt` / `source_changes.txt`（与阶段 4/5 证据契约一致）
- 性能择优闭环（本文件 Skill 3）在阶段 5 编译通过后作为 Go 汇编专项验证的一部分执行（见 sourcecode-build-verify/SKILL.md §7.1）

---

## 第 0 步：P0 门禁实验（未通过前禁止执行 Skill 1 转换）

以下三个实验的结果决定后续所有硬约束的具体取值。当前全部未验证。

| 编号 | 实验 | 决定的东西 | 执行时机 | 状态 |
|------|------|-----------|---------|------|
| P0-1 | 工具链 SVE 汇编能力：在候选工具链上手写最小 SVE Plan9 函数（`whilelt` + `LD1W` + `ADD` 循环），编译并运行通过 | Skill 1 的产物形态与语法参考标准（见"工具链路线表"）；结果反馈阶段 1 环境报告的 Go 版本决策 | 本子 Skill 被调起时（阶段 4） | 未验证 |
| P0-2 | 抢占安全：多 goroutine 并发压测 SVE 函数（开 GC、开异步抢占），验证输出稳定性 | Skill 1 的安全约束、是否需要 `GODEBUG=asyncpreemptoff=1` 或 runtime 补丁 | 静态部分（工具链补丁核查）阶段 4；运行压测在阶段 5 专项验证 | 未验证 |
| P0-3 | 硬件勘察：920B 上确认 `/proc/cpuinfo` 含 `sve` 标志、RDVL 实际读数、perf PMU 事件可用清单 | Skill 3 的打分函数事件表；SVE 相对 NEON 的收益上限判断 | 本子 Skill 被调起时（阶段 4），可与 P0-1 并行 | 未验证 |

P0 任一失败的处理：P0-1 无可用路线或 P0-3 确认目标机无 SVE → **回退 4.2.2 常规流程**（手写 arm64 NEON 汇编或纯 Go 替代），并在 fix_history.txt 记录回退原因，不强行继续 SVE 路线。

详细实验步骤见 [references/p0-experiments.md](references/p0-experiments.md)。

### 工具链路线表（P0-1 的三种可能结局）

| 路线 | 适用条件 | Skill 1 产物形态 |
|------|---------|-----------------|
| A. openEuler Golang 分支（已默认启用 SVE 汇编器支持，运行期 `cpu.ARM64.HasSVE` 决定） | 部署环境为 openEuler | 常规 `.s` 文件，SVE 指令直写 |
| B. 等待上游 Go 1.28（SVE 支持计划合入；1.27 的 archsimd 仅覆盖 NEON） | 可等、用官方工具链 | 同上 |
| C. sve-as（github.com/fwessels/sve-as）生成 opcode 字节序列，以 WORD 常量嵌入 `.s`（klauspost/reedsolomon 的生产级先例） | 必须用官方 stable 工具链且不能等 | 字节码嵌入的 `.s` + 生成脚本 |

P0-1 通过哪条路线，参考库中的语法标准就按哪家的写，禁止混用。

---

## Skill 1：AVX Plan9 → SVE Plan9（主链路，阶段 4 内执行）

输入：amd64 Plan9 汇编，覆盖 SSE2 及以上任意 SIMD 代际（SSE2/SSE4.x/AVX/AVX2/FMA3/AVX-512）。Go amd64 基线是 SSE2，stdlib 与历史内核多为 SSE2 写法 + 运行期特性分发，纯 AVX 起手的是少数——识别输入属于哪一代后按同一流程转换。真值基准：原始 amd64 内核在同代指令集上的输出。

### 硬约束（写死，不可协商）

1. **必须使用 VLA（向量长度无关）范式**：`whilelt` 谓词驱动循环 + `incw`/`incd` 步进。禁止手动固定步长 + 单独 tail 分支。
2. **禁止硬编码通道数**：不允许出现 `.4s`、`.8d` 等定宽后缀思维，禁止假设 VL=128/256/512。
3. **禁止从 NEON 实现复制循环结构**：NEON 版本仅作数值真值对照（见 Skill 2），循环步进、分块、展开因子完全独立推导。
4. **SVE 内核中禁止 CALL**：调用其他函数会触发 goroutine 调度点，若 runtime 未保存 Z 高位与 P 寄存器（P0-2 确认），CALL 前后状态不一致。所有计算状态放内存，函数单一入口单一出口。`[待P0-2确认严格程度]`
5. **对齐处理**：amd64 AVX 依赖非对齐访问（`MOVU*`），SVE 连续加载（LD1W/LD1D）要求元素对齐。入口必须有对齐探测 + 标量 prologue，对齐后再进入向量主循环。
6. **正确性分级**（禁止一刀切 bitwise）：
   - 逐元素运算（对位 FMA 结构保持）：输出与 AVX 基准 bitwise 一致，不过即淘汰。
   - 归约/横向操作（FADDV 等）：结合顺序与 AVX 必然不同，采用标量参考值 + 容差判定（`|x-ref| ≤ tol`，tol 按算子精度需求在用例中显式声明）。
7. **产物**：`_arm64.s` 文件（build tags 保护）+ 单元测试（与原始 amd64 输出比对的测试用例，含边界长度：0、1、VL-1、VL、VL+1、非对齐起点）。候选全部通过正确性测试后交 Skill 3 择优，未选定前候选不入源码树。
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
5. 按打分函数选最优；打分权重（吞吐 vs cache vs 稳定性）在 P0-3 完成后按 PMU 实际可用事件定稿。选定产物进源码树，其余候选留档 `$WORK_DIR/reports/sve-candidates/`。
6. 可选交付形态：VLA 主版本 + 按实测 VL 特化版本，运行期 HWCAP + RDVL 分发。最终交付产物必须包含 VLA 版本。
7. 结果（选定候选、性能数据、P0-2 压测结论）写回 `$WORK_DIR/reports/fix_history.txt`，供阶段 6 汇总。

### 已知风险：runtime 抢占污染闭环

Go runtime 抢占保存不覆盖 Z 寄存器高位与 P 谓词寄存器（上游未合入保存逻辑前）。后果：正确的候选可能因抢占偶发出错而被 Skill 3 误判淘汰。P0-2 未通过前，Skill 3 的判定必须：每个候选重复跑 N≥10 次，取"多次全对"才判正确；单次错即淘汰的策略在 P0-2 有结论前禁止使用。

---

## Skill 0：公共参考库索引

| 材料 | 位置 | 读取权限 |
|------|------|---------|
| SVE VLA 候选模板库（含 tradeoff 注释、等价候选维度、AVX/SSE→SVE 映射速查） | [references/sve-idioms.md](references/sve-idioms.md) | Skill 1 使用 |
| NEON 参考规则 | [references/neon-subskill.md](references/neon-subskill.md) | 仅 Skill 2；Skill 1 禁止优先查阅 |
| P0 实验手册 | [references/p0-experiments.md](references/p0-experiments.md) | 全部 |
| ARM ACLE DDI0589、learn.arm.com SVE 迁移指南、Go doc/asm | 外部，P0-1 定路线后按选定工具链版本锚定 | 全部 |

---

## 未完成事项清单（在 920B 环境上补齐）

- [ ] P0-1/2/3 三实验执行并回填真值（工具链路线、抢占策略、PMU 事件清单）
- [ ] sve-idioms.md 中的模板从骨架补为可编译完整示例（依赖 P0-1 的语法标准）
- [ ] Skill 3 打分函数权重定稿（依赖 P0-3）
- [ ] NUMA 绑核方案（920B 多路拓扑确认后补充）
- [ ] 与 DevKit 天成 Code Optimizer（`--simd-target=sve`）的交叉验证流程
