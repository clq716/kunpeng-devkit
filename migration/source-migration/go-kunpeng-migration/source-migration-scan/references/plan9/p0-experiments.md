# P0 门禁实验手册

三个实验是 SVE 路线的门禁，首轮已在鲲鹏 920 服务器真机验证通过（工具链路线 = WORD 编码、抢占零错误、VL=256bit）。本文保留原始步骤，供更换目标机/工具链时复跑。

复跑时只需替换目标机，按下列步骤执行，结果写入当轮 `fix_history.txt`（微架构/VL 不同，历史数据不可迁移）。

## P0-1 工具链 SVE 汇编能力

目的：确认"用哪条工具链路线、产物什么形态、参考语法按谁的标准"。

步骤：
1. 列出候选工具链：上游 Go（原生 SVE 助记符；1.27.3 实测需 `GOEXPERIMENT=simd`，默认未开启）、官方 stable + sve-as，
   以及**实测推荐的 C'：官方 stable + gcc/objdump 提取 WORD 编码**（见 [go116-word-encoding.md](go116-word-encoding.md)）。
   openEuler Golang 分支不在候选内：实际项目无落地。
2. 在每个候选工具链上写最小 SVE 函数（示意，语法以工具链实测为准）：
   - whilelt 谓词建立循环
   - LD1W 谓词加载
   - 向量 ADD
   - 循环计数用 incw 步进
3. `go build` + `go test` 通过则该路线可行。
4. 记录：可行路线列表、每条的 SVE 指令语法差异、运行期检测方式（`prctl(PR_SVE_GET_VL)`，见 [go116-word-encoding.md](go116-word-encoding.md) §4）。

判定：
- 有任一路线可行 → 候选生成采用（优先 B > C，可维护性排序：原生助记符优先，其次 WORD；编码生成方式的细分见 plan9-operator-workflow.md「SIMD 前置门禁（P0）与内核分派」工具链路线表——C 家族中 C'（gcc+objdump 提取编码）为鲲鹏 920 实测推荐，已作为 WORD 编码的默认生成路径，见 go116-word-encoding.md）
- 全部不可行 → SVE 候选生成阻塞，需评估等待上游或自建汇编器

## P0-2 抢占安全

目的：确认 goroutine 异步抢占后 SVE 状态（Z 高位、P 谓词寄存器）是否被 runtime 正确保存。

背景：上游 Go runtime 的 `g.sched` 仅恢复通用寄存器与 V 寄存器低 128 位。

步骤：
1. 写一个含长循环的 SVE 内核（循环体内不 CALL）。
2. 压测程序：多 goroutine 并发调用 + `runtime.GC()` 高频触发 + 正常异步抢占（不设 GODEBUG）。
3. 每次调用校验输出与真值，跑 ≥100 万次调用，统计出错次数。
4. 若有错：`GODEBUG=asyncpreemptoff=1` 重跑，确认错误消失。

判定（三选一）：
- 零错误 → 无需特殊约束
- 关抢占后零错误 → 候选生成增加硬约束"交付物运行要求 asyncpreemptoff=1"，并评估性能影响
- 均有错 → 需 runtime 补丁或每迭代从内存重建谓词的防御性写法（性能代价需评估）

## P0-3 硬件勘察

目的：确认目标机的 SVE 真实能力与 perf 可用事件。

步骤：
1. `grep sve /proc/cpuinfo` —— 确认 SVE 标志存在。若无：老 920（TaiShan V110，仅 NEON），方案经济性重算，考虑 NEON 主线。
1a. **auxv 可信性检查（920B 实测教训）**：对比 `getauxval AT_HWCAP` 的 SVE/ASIMD 位与 cpuinfo——沙箱可能屏蔽 auxv（cpuinfo 报 SVE、C 探针可执行，但 auxv 位缺失）。auxv 不可信时，分发检测层不得依赖 Go runtime `cpu.ARM64.HasSVE`，改用 `prctl(PR_SVE_GET_VL)`（不经 auxv）或 `/proc/cpuinfo` Features 解析（见 go116-word-encoding.md §4）。
2. 读实际 VL，三种方式交叉验证：
   - C 探测程序（learn.arm.com 官方实例）：`#include <arm_sve.h>` 后打印 `svcntb()`（返回 VL 字节数），用 `gcc -march=armv8-a+sve` 编译。注意：硬件不支持 SVE 时该程序以 illegal instruction 崩溃，这本身就是探测手段之一。
   - `/proc/sys/abi/sve_default_vector_length`（系统默认 VL）
   记录具体值（128/256/512）。VL=128 时 SVE 相对充分展开的 NEON 无吞吐优势，SVE 主线收益存疑。
3. `perf list | grep -i sve` 及常用事件逐个试跑，产出目标机可用 PMU 事件清单。
4. 确认拓扑：`lscpu` NUMA 节点数与 CPU 分布。
5. perf 择优基准确认：在目标机上验证择优流程（见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md) Step 4，执行器 `plan9_verify_entries.py`）的采样能跑通（依赖一个已通过 P0-1 的最小 SVE 函数）。

判定：
- sve 标志在 + VL 有收益 + PMU 清单非空 → 确定性进入 SVE 候选评估
- 任何一项不成立 → 降级采用 NEON / 标量为主线

（P0-1 实测产出的 ISA 知识与工具链注意项归 arm64-performance-patterns.md 定式 9 与工作流工具链路线表，本文只保留门禁定义与判定。）

