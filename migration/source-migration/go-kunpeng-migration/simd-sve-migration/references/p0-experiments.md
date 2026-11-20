# P0 门禁实验手册

三个实验已在 Kunpeng 920 V200 真机执行并回填，**实测结果见 [p0-experiments-920v200-results.md](p0-experiments-920v200-results.md)**（本文保留原始步骤，供其他机型复跑）。

复跑时只需替换目标机，按下列步骤执行，并把新结果写入新的回填文件（不要覆盖 920 V200 的结论——微架构/VL 不同，数据不可迁移）。

## P0-1 工具链 SVE 汇编能力

按项目既有 Go 版本和构建参数检查本次候选的编码及可执行性。

1. 核对阶段三的委托范围及用户对 WORD 的约束。专项明确指定 WORD 时直接编码，可使用公共 LLVM MC/Clang 后端或专项独立的 C / C′ 生成链。选择 `auto` 时沿用公共生成器对项目实际汇编器的探测。[专项指定 WORD](../SKILL.md#专项指定-word)
2. 选取候选实际使用的指令和操作数构建最小内核，例如用 `whilelt` 建立谓词，`ld1w` 加载，向量加法后按 `incw` 步进。
3. 用项目实际 Go 在工作副本构建、链接，核对机器码。记录范围、候选、编码方式、工具版本、参数及证据位置。
4. 阶段五在目标机记录 SVE 特性和实际 VL，验证分派命中及输出。若选定编码无法生成或验证，记录实际失败并按专项回退规则处理。

## P0-2 抢占安全

目的：确认 goroutine 异步抢占后 SVE 状态（Z 高位、P 谓词寄存器）是否被 runtime 正确保存。

背景：上游 Go runtime 的 `g.sched` 仅恢复通用寄存器与 V 寄存器低 128 位。openEuler 分支是否有 SVE 保存补丁需实测确认。

步骤：
1. 写一个含长循环的 SVE 内核（循环体内不 CALL）。
2. 压测程序：多 goroutine 并发调用 + `runtime.GC()` 高频触发 + 正常异步抢占（不设 GODEBUG）。
3. 每次调用校验输出与真值，跑 ≥100 万次调用，统计出错次数。
4. 若有错：`GODEBUG=asyncpreemptoff=1` 重跑，确认错误消失。
5. 若 openEuler 工具链：检查其 runtime 是否合入 SVE 保存补丁（对照发布说明）。

判定（三选一）：
- 零错误 → 无需特殊约束
- 关抢占后零错误 → Skill 1 增加硬约束"交付物运行要求 asyncpreemptoff=1"，并评估性能影响
- 均有错 → 需 runtime 补丁或每迭代从内存重建谓词的防御性写法（性能代价需评估）

## P0-3 硬件勘察

目的：确认 920B 的 SVE 真实能力与 perf 可用事件。

步骤：
1. `grep sve /proc/cpuinfo` —— 确认 SVE 标志存在。若无：老 920（TaiShan V110，仅 NEON），方案经济性重算，考虑 NEON 主线。
2. 读实际 VL，三种方式交叉验证：
   - C 探测程序（learn.arm.com 官方实例）：`#include <arm_sve.h>` 后打印 `svcntb()`（返回 VL 字节数），用 `gcc -march=armv8-a+sve` 编译。注意：硬件不支持 SVE 时该程序以 illegal instruction 崩溃，这本身就是探测手段之一。
   - `/proc/sys/abi/sve_default_vector_length`（系统默认 VL）
   - Go 侧（若 P0-1 路线 A 可用）：读 `cpu.ARM64.HasSVE` 确认运行期检测路径
   记录具体值（128/256/512）。VL=128 时 SVE 相对充分展开的 NEON 无吞吐优势，SVE 主线收益存疑。
3. `perf list | grep -i sve` 及常用事件逐个试跑，产出 920B 可用 PMU 事件清单。
4. 确认拓扑：`lscpu` NUMA 节点数与 CPU 分布。
5. perf 择优基准确认：在 920B 上验证 Skill 3 的 perf 采样脚本能跑通（依赖一个已通过 P0-1 的最小 SVE 函数）。

判定：
- sve 标志在 + VL 有收益 + PMU 清单非空 → Skill 3 打分函数按此清单定稿
- 任何一项不成立 → 回到 SKILL.md 未完成事项清单重新评估主线
