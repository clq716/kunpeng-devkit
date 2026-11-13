# P0 门禁实验手册

三个实验已在 Kunpeng 920 V200 真机执行并回填，**实测结果见 [p0-experiments-920v200-results.md](p0-experiments-920v200-results.md)**（本文保留原始步骤，供其他机型复跑）。

复跑时只需替换目标机，按下列步骤执行，并把新结果写入新的回填文件（不要覆盖 920 V200 的结论——微架构/VL 不同，数据不可迁移）。

## P0-1 工具链 SVE 汇编能力

目的：确认"用哪条工具链路线、产物什么形态、参考语法按谁的标准"。

步骤：
1. 列出候选工具链：openEuler Golang（24.03 LTS SP4 分支）、上游 go tip / 1.28、官方 stable + sve-as，
   以及**实测推荐的 C'：官方 stable + gcc/objdump 提取 WORD 编码**（见 [go116-word-encoding.md](go116-word-encoding.md)）。
2. 在每个候选工具链上写最小 SVE 函数（示意，语法以工具链实测为准）：
   - whilelt 谓词建立循环
   - LD1W 谓词加载
   - 向量 ADD
   - 循环计数用 incw 步进
3. `go build` + `go test` 通过则该路线可行。
4. 记录：可行路线列表、每条的 SVE 指令语法差异、`cpu.ARM64.HasSVE` 等运行期检测方式。

判定：
- 有任一路线可行 → Skill 1 采用（优先 A > B > C，可维护性排序；编码生成方式的细分见 SKILL.md 工具链路线表——C 家族中 C'（gcc+objdump 提取编码）为 920 V200 实测推荐，已作为 WORD 编码的默认生成路径，见 go116-word-encoding.md）
- 全部不可行 → 本 Skill 阻塞，需评估等待上游或自建汇编器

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
