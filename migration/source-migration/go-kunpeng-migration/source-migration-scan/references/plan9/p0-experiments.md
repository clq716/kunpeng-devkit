# P0 验证实验手册

下列三项实验用于验证 SVE 路线；仅在更换目标机或工具链后按步骤复测并记录到验证日志（微架构或 VL 变化时历史数据不可复用）：

## P0-1 工具链 SVE 汇编能力

目的：确认 SVE 编译与编码生成路径可用。

步骤：
1. 列出候选工具链：上游 Go（1.27+ 需 `GOEXPERIMENT=simd`，默认未开启）、以及统一使用的 `c2plan9.py`（标准 Clang `-march=armv8-a+sve` 编译 `<arm_sve.h>` 并输出 Go 1.16+ Plan 9 `WORD` 序列，见 [go116-word-encoding.md](go116-word-encoding.md)）。
2. 在候选工具链上写最小 SVE 函数：
   - `whilelt` 谓词建立循环
   - `LD1W` 谓词加载与向量 `ADD`
   - 循环计数用 `incw` 步进
3. `go build` + `go test` 通过则该路线可行。
4. 记录可行路线、语法差异与运行期探测方式（`prctl(PR_SVE_GET_VL)`，见 [go116-word-encoding.md](go116-word-encoding.md) §4）。

判定：
- 任一路线可行 → 可生成 SVE 候选（本 Skill 统一经 `c2plan9.py -march armv8-a+sve` 生成 VLA SVE `.s`，上游 `GOEXPERIMENT=simd` 仅记录工具链能力状态）
- 全部不可行 → SVE 候选阻塞，改用 NEON 或标量 ARM64 `.s`

## P0-2 抢占安全

目的：确认 goroutine 异步抢占后 SVE 状态（Z 高位、P 谓词寄存器）是否被 runtime 正确保存。

背景：上游 Go runtime 的 `g.sched` 仅恢复通用寄存器与 V 寄存器低 128 位。

步骤：
1. 写一个含长循环的 SVE 内核（循环体内不 `CALL`）。
2. 压测程序：多 goroutine 并发调用 + `runtime.GC()` 高频触发 + 正常异步抢占（不设 `GODEBUG`）。
3. 每次调用校验输出与真值，跑 ≥100 万次调用，统计出错次数。
4. 若有错：`GODEBUG=asyncpreemptoff=1` 重跑，确认错误消失。

判定（三选一）：
- 零错误 → 无需特殊约束
- 关抢占后零错误 → 交付要求 `asyncpreemptoff=1`，并评估性能影响
- 均有错 → 需 runtime 补丁或每迭代重建谓词（评估性能代价后决定）

## P0-3 硬件勘察

阶段 1 `preflight_scan.py` 已自动探测 CPU 特性与 SVE VL，以下手工步骤用于更换目标机或人工交叉验证，目的：确认目标机的 SVE 真实能力与 perf 可用事件。

步骤：
1. `grep sve /proc/cpuinfo`：确认 SVE 标志存在；若无，仅使用 NEON / 标量 ARM64 `.s`。
2. 检查 auxv 可信性：对比 `getauxval AT_HWCAP` 的 SVE/ASIMD 位与 `/proc/cpuinfo`；沙箱屏蔽 auxv 导致误报时参考 [go116-word-encoding.md](go116-word-encoding.md) §4。
3. 交叉验证实际 VL：
   - C 探测程序（`#include <arm_sve.h>` 打印 `svcntb()`，`clang -march=armv8-a+sve` 编译）；硬件不支持 SVE 时会触发 `SIGILL`。
   - 读取 `/proc/sys/abi/sve_default_vector_length` 记录实际 VL 字节数（16/32/64 字节对应 128/256/512 位；16 字节下 SVE 相对充分展开的 NEON 通常无吞吐优势）。
4. 运行 `perf list | grep -i sve` 并试跑常用事件，记录可用 PMU 事件；用 `lscpu` 确认 NUMA 节点与 CPU 分布。
5. 验证 `plan9_verify_entries.py quick-verify` 在目标机上可完成最小函数的 ABBA 测速（见 [plan9-operator-workflow.md](plan9-operator-workflow.md)）。

判定：
- `sve` 标志存在 + VL 有收益 + PMU 可用 → 进入 SVE 候选评估
- 任一项不成立 → 采用 NEON / 标量 ARM64 `.s` 为主线
