# Go Plan9 汇编：amd64 → arm64（鲲鹏）迁移参考

> **适用范围**：Go 工具链使用的手写 Plan9 风格汇编（如 `TEXT ·name(SB)`），从 Linux/amd64 迁移至 Linux/arm64，同时保留 amd64 实现。
> **不适用**：原版 Plan9 操作系统汇编、CGO 的 GNU/GAS 汇编或 C 内联汇编、Go 编译器自动生成的汇编。
> **版本基准**：以项目实际使用的 Go 工具链版本、目标 Linux 内核和鲲鹏 CPU 特性为准；Go 的 `GOARCH` 名称是 `arm64`，Linux 常将该架构显示为 `aarch64`。
> **依据优先级**：项目对应版本的官方汇编/ABI 文档、工具链源码和目标 Linux syscall 常量/结构体定义高于本文速查表。示例用于解释，不代表已在项目工具链和目标机器验证，不能未经验证复制到生产代码。

## 阅读路由

本参考由阶段 4「源码迁移扫描与适配」的 4.2.2 按需读取。阶段 2 只识别并记录汇编依赖；阶段 5 根据阶段 4 的改造记录和验证计划执行排错与验证，需要补充技术核查时回到阶段 4 的 4.2.2。

| 使用阶段/场景 | 必读内容 | 输出或约束 |
|---|---|---|
| 阶段 4：核对来源、方案与风险 | 适用范围、第 1～3、9 节 | 核对阶段 2 记录和阶段 3 确认的迁移范围与策略 |
| 阶段 4：实施 ABI/原子/向量/syscall 适配 | 第 2 节对应小节、第 4～6 节 | 完成适配，不机械映射指令 |
| 阶段 4：静态核查与验证计划 | 第 7～8 节 | 将适用验证项和依据记入改造记录，最终验证由阶段 5 执行 |
| 阶段 4：处理阶段 5 反馈的汇编/ABI 问题 | 第 2 节、对应第 6 节示例、第 8～9 节 | 补充技术核查和修复记录，再由阶段 5 验证 |

## 1. 概述与迁移原则

- Go 工具链原生支持 arm64 Plan9 风格汇编，不需要第三方实验性汇编器。
- `TEXT`、`SB/FP/SP` 伪寄存器等语法体系仍可使用，但指令语义、寻址、ABI、内存序和 CPU 特性需要逐函数核对。
- 禁止仅替换寄存器名或机械映射助记符。先明确算法语义，再选择等价的 arm64 指令序列。
- 以目标机性能优化为首要目标。已有 arm64 实现或等价纯 Go 实现可用作基线，按[算子迁移流程](../../../references/plan9-operator-workflow.md)生成并比较可行的 SVE 候选。
- 保留原 amd64 实现，通过架构文件后缀、build tags 和构建系统约束隔离。使用纯 Go 替代也不能破坏 amd64 或引入重复定义。
- **asm / Go 分工契约（稳态主循环与边界收尾）**：Go 侧先做缓冲余量与档位预检（不满足直接走 Go 路径），并将尾部保留给 Go 处理（避免汇编越界写入）；汇编仅处理稳态主循环，遇到边界、畸形输入或缓冲尾部时提前返回 `errno` 整数状态码，由 Go 侧映射为 `error`，禁止汇编内部调用 Go 运行时。

## 2. 核心差异速查

### 2.1 Go ABI、寄存器与栈帧（最高优先级）

**先区分三种接口，不得混用：**

| 接口 | 适用范围 | 迁移规则 |
|---|---|---|
| Go ABI0 | 普通 Go 包中的手写汇编通常使用该栈参数接口，工具链按需生成与 Go 函数的适配包装 | 按 Go 声明核对 `arg+offset(FP)`、`ret+offset(FP)` 和 `TEXT` 的参数区大小 |
| Go ABIInternal | 编译器生成代码和特定工具链内部实现；属于不稳定内部接口 | 核对项目 Go 版本的 `abi-internal.md`，不要在普通包中自行套用寄存器传参 |
| AAPCS64（C ABI） | CGO/C 函数或明确采用该 ABI 的外部边界 | 才使用该 ABI 的传参和被调用者保存约定；不是 Go 汇编的默认接口 |

- Go arm64 汇编通常将整数寄存器写作 `R0`、`R1` 等，而不是 GAS 的 `X0`、`W0`；32/64 位访问由具体指令及操作数决定。向量寄存器及排列形式按 Go 汇编器文档使用。
- 不得因为 AAPCS64 将 X19～X28 定义为被调用者保存寄存器，就要求所有 Go 汇编保存同一集合。Go ABI 不沿用通用 C ABI 的被调用者保存规则。
- 按工具链版本核对专用/保留寄存器，例如 arm64 的平台寄存器 R18、Go `g` 寄存器 R28，以及 R16/R17 的临时用途、R29 的帧指针和 R30 的链接寄存器；不得任意用作普通临时寄存器。
- `FP` 是参数访问的伪寄存器，不是硬件帧指针。硬件栈指针在 Go arm64 汇编中使用 `RSP`，不要混淆伪 `SP` 与硬件栈指针。FP 只能作数据搬运源（`MOVD offset+32(FP), R15`），**不能直接参与 ALU 运算**——`ADD offset+32(FP), R8, R8` 报 `illegal combination`，先装载再相加。
- 同包符号必须带中间点前缀 `·`（如 `·myTable`）。漏写时**编译期不报错、链接期报** `relocation target xxx not defined`，且报错位置在使用方包的测试二进制、与根因文件不同包，定位时注意跳转。
- amd64 与 arm64 都是 64 位架构，不少 ABI0 签名的 FP 偏移相同；不能断言偏移必然不同，也不能未经核对直接复用。以签名、类型大小/对齐和 ABI 为依据重新核对。
- `TEXT` 的帧大小、参数/返回区大小、调用其他函数时的 LR/栈处理、栈增长和 GC 元数据按官方文档核对。栈对齐需满足 arm64 工具链约束，尤其是硬件 SP 的 16 字节对齐要求。
- `NOSPLIT`、`NOFRAME`、指针栈槽等不是可随意添加的优化标记；非叶子函数和包含指针的局部栈帧需要单独审查。

### 2.2 指令语义与寻址

arm64 是 Load/Store 架构，不支持像 x86 一样直接对内存操作数进行通用 ALU 运算：

```asm
// amd64：非原子的内存自增
ADDQ $1, (BX)
```

```asm
// arm64：语义对应的非原子 Load-ALU-Store 序列
MOVD (R1), R2
ADD  $1, R2, R2
MOVD R2, (R1)
```

这不是原子自增的替代。复杂寻址、立即数范围、符号重定位、移位和条件标志均需核对 Go arm64 汇编器支持的操作数形式，不能直接粘贴 GAS 指令。

| amd64 场景 | arm64 迁移方向 | 必须核对 |
|---|---|---|
| `BSWAP` | 按宽度选择 `REVW` / `REV` 等 | 32/64 位宽度及高位语义 |
| `POPCNT` | 纯 Go `math/bits` 或向量计数后归约 | 向量 `VCNT` 不是标量 POPCNT 的一对一替代 |
| `LZCNT` / `BSF` / `BSR` | `CLZ`、位反转及必要的算术/分支 | 零输入、扫描方向和标志位语义不同 |
| `CMPXCHG` / `XADD` | `sync/atomic` 或匹配内存序的独占/LSE 序列 | 返回值、失败重试、acquire/release 与 CPU 支持 |
| `MFENCE` / `SFENCE` | 根据实际同步语义选择屏障或有序原子指令 | `DMB` / `DSB` 不能机械替换 |
| `RDTSC` | 标准计时 API 或经过验证的计数器访问 | 计数器不等于 CPU 周期，权限与频率需核对 |

### 2.3 内存模型与原子代码

- amd64 与 arm64 的内存模型不同，x86 上成立的隐式排序假设未必在 arm64 成立。
- 优先使用 `sync/atomic`、锁或已有维护良好的 arm64 实现。
- 手写时按操作的同步语义选择 acquire/release、独占访问循环或 LSE 指令；不能统一要求给每个操作添加 `DMB/DSB`。
- 核对访问宽度、自然对齐、CAS 返回语义、失败重试和发布/读取顺序。压力测试通过不能代替内存模型推理。

**Go arm64 汇编器语法与语义差异速查（书写与评审必核）**：

- **双操作数指令目的在后**：`CMP`/`CLZ`/`RBIT`/`EOR`/`NEG` 等——`CLZ R19, R14` 是 R14→R19（与 GAS 相反）
- **`CMP Ra, Rb` ⇒ flags = Rb − Ra**（条件分支读"后减前"，与 GAS 方向不同——先探针核实再写分支）
- **`RBIT`+`CLZ` 是尾零习语**（BSF 对应）；BSR（最高位）用 `CLZ` + `MOVD $62; SUB`
- **无内存算术**：直方图自增等必须 load-add-store 三步，不能 `ADDL offset(FP)`
- **FP 伪寄存器只作装载源**，不参与 ALU 运算（先 `MOVD offset+32(FP), R15` 再运算）
- **同包符号带中间点 `·`**：漏写时编译期不报、链接期报 `relocation target not defined`（在使用方包）
- **索引寻址不支持 `offset(R0)(R1)` 组合**；变长移位 `LSLV/LSRV/ASRV/RORV`、`BZHI`、`PRFM` 无助记符 → WORD（见 [go116-word-encoding.md](go116-word-encoding.md)）
- **CSEL 全条件码可用**：GT/LT/GE/LE/EQ/NE/HS/LS/HI/LO/MI/PL/VS/VC——条件在先、目的在后（`CSEL GT, R10, R12, R12` = if GT then R10 else R12 → R12）
- **LSLV/LSRV 非常规边界**：移位量来自寄存器且 ≥64 时结果为 0（LSLV/LSRV 无符号）；Go 汇编器不支持助记符但语义遵循 ARM ARM
- **VMOV 向量↔通用**：`VMOV R2, V13.D[1]`（读 D1 lane）、`VMOV V13.D[0], R22`、`VDUP R5, V1.B16`（广播）——均可用，与 GAS 语法一致
- LSE 等扩展需要目标 CPU/工具链支持或特性检测与回退，不得假定所有鲲鹏处理器都具备相同扩展。

### 2.4 向量与 CPU 特性

- SSE/AVX 与 NEON 的向量宽度、排列、加载对齐和运算语义不同，算法需按 arm64 重写。
- 检查尾部长度、越界读取、溢出、浮点舍入和 NaN 等边界语义。
- SVE/SVE2、加密指令及 LSE 等可选特性必须依据目标 CPU 和 Go 版本确认，并提供必要的特性分派或回退。项目 Go 汇编器缺少可行 SVE 形式的助记符时，直接使用经独立编码核验的 `WORD`。
- **Go 1.16~1.26 的 `cmd/asm` 原生不支持 SVE 助记符**（1.27 需 `GOEXPERIMENT=simd` 且默认未开启）。若项目使用这些版本，SVE 需以 `WORD $0x...` 机器码写入，编码由 `gcc -march=armv8-a+sve` + `objdump` 提取；完整方法、三重校验与编码速查见 [go116-word-encoding.md](go116-word-encoding.md)。
- arm64 无 CPUID：能力探测用 `prctl(PR_SVE_GET_VL)`（linux 专属，build tag 需 `arm64 && linux`）+ `RDVL`，映射到与 amd64 `ArchLevel` 对齐的整数；`arm64 && !linux` 必须提供返回 0 的回退文件。
- 源项目本身存在 GOAMD64/`ArchLevel` 式多档位结构（`detect_*.s` 梯、`ArchV<n>` 命名、`>=`/`switch` 分发）时，源档选择与 arm64 档位阶梯重建见 [isa-tier-dispatch.md](isa-tier-dispatch.md)。
- CGO 的 NEON/KSL 选择不自动适用于 Go Plan9 汇编；两者应有独立决策。
- 含 SIMD 指令（SSE2 及以上）的手写 Plan9 汇编自动走 SVE 性能路线（性能优先全局约束，不经用户确认），完整转换流程（P0 门禁、内核分派矩阵、SVE/NEON 候选生成约束与真机择优）见 [plan9-operator-workflow](../../../references/plan9-operator-workflow.md)；本参考的通用差异速查与风险 Checklist 仍适用于其静态核查环节。
- **SSE4.2 CRC32 系列可逐指令等价映射**：x86 `CRC32L`/`CRC32Q` 即 CRC-32C（Castagnoli，0x11EDC6F4），与 ARMv8 `CRC32CW`/`CRC32CX`（`FEAT_CRC32`，ARMv8.1 起标配）计算完全相同的 CRC-32C（bit-reflected、raw，无前后取反差异）。Go 汇编器自 1.11 起原生支持 arm64 CRC32 助记符（可直接书写 `CRC32CW`/`CRC32CX`，无需 `WORD`）。迁移映射：`CRC32L Rm, Rn` → `CRC32CW Rm, Rn`；`CRC32Q` → `CRC32CX`，保持哈希表布局与输出完全一致。

## 3. 迁移难度分级

| 类型 | 相对难度 | 评估重点 |
|---|---|---|
| 简单整数算法、无调用的循环 | 低至中 | 位宽、边界输入、标志位、ABI0 签名 |
| SSE/AVX 向量逻辑 | 中至高 | 分块、尾部处理、CPU 特性、性能目标 |
| 原子、无锁结构与同步代码 | 高 | 内存序证明、对齐、重试、并发验证 |
| syscall、线程与 runtime 交互 | 很高 | 内核 ABI、结构体布局、调度器边界、目标平台运行验证 |

阶段 4 先核对阶段 2 按文件/函数记录的当前实现、已有 arm64/纯 Go 回退、相关 build 约束、风险类别、推荐方案及依据。存在对应 arm64 文件不等于已验证兼容，还需确认导出符号、签名和目标构建约束。

## 4. Linux Syscall ABI 对照

**Linux 内核 syscall ABI 与 Go ABI 独立。** ABI0 汇编从 FP 参数区取值后，必须按内核接口准备寄存器。

| 项目 | Linux/amd64（Go 汇编写法） | Linux/arm64（Go 汇编写法） |
|---|---|---|
| 系统调用号 | `AX` | `R8` |
| 参数 1～6 | `DI, SI, DX, R10, R8, R9` | `R0, R1, R2, R3, R4, R5` |
| 指令 | `SYSCALL` | `SVC $0` |
| 原始返回值 | `AX` | `R0` |

- Linux 原始错误返回通常在 -4095～-1 范围；与 Go 封装的 `(r1, r2, errno)` 返回接口不同。
- 优先使用标准库或 `golang.org/x/sys/unix` 的平台封装，避免硬编码 syscall 号和结构体。
- 阻塞系统调用必须考虑 Go runtime 的系统调用进入/退出协议，不能用任意裸汇编替代受控封装。
- 本节不适用于 Darwin/macOS。Android 基于 Linux 内核，但还需核对其内核、沙箱与 API 限制，不能仅凭架构认定可用。

## 5. Linux 系统调用速查（常用子集）

**同名 syscall 和替代 API 分开列出。** “无”表示 Linux/arm64 不提供该旧接口；替代接口不仅改变调用号，也可能改变参数、结构体或语义。本表不是完整 syscall 表。

| 接口 | amd64 号 | arm64 号 | 迁移说明 |
|---|---|---|---|
| read / write / close | 0 / 1 / 3 | 63 / 64 / 57 | 按内核 ABI 准备参数 |
| open | 2 | 无 | 使用 openat，新增 dirfd 参数 |
| openat | 257 | 56 | 不等于直接替换 open 的编号 |
| stat / lstat | 4 / 6 | 无 | 核对 newfstatat/fstatat 或 statx 封装与 flags |
| newfstatat（fstatat）/ fstat | 262 / 5 | 79 / 80 | 核对目标架构结构体布局 |
| poll / ppoll | 7 / 271 | 无 / 73 | ppoll 的 timeout 和 signal 参数不同 |
| access / faccessat | 21 / 269 | 无 / 48 | 新增 dirfd，核对 flags 对应的封装 |
| pipe / pipe2 | 22 / 293 | 无 / 59 | pipe2 有 flags 参数 |
| dup2 / dup3 | 33 / 292 | 无 / 24 | dup3 对相同 fd 的行为及 flags 不同 |
| lseek / mmap | 8 / 9 | 62 / 222 | 核对参数和地址相关行为 |
| mprotect / munmap / brk | 10 / 11 / 12 | 226 / 215 / 214 | 核对页大小及 runtime 内存管理边界 |
| rt_sigaction / rt_sigprocmask | 13 / 14 | 134 / 135 | 核对内核信号结构体和 sigset 大小 |
| ioctl / pread64 / pwrite64 | 16 / 17 / 18 | 29 / 67 / 68 | ioctl 命令编码及数据布局需单独核对 |
| readv / writev / nanosleep | 19 / 20 / 35 | 65 / 66 / 101 | 核对 iovec/timespec 定义 |
| getpid / gettid | 39 / 186 | 172 / 178 | 不代表 Go goroutine ID |
| exit / exit_group | 60 / 231 | 93 / 94 | 分别退出调用线程/整个线程组 |
| clone / fork | 56 / 57 | 220 / 无 | clone 参数顺序存在架构差异，见 6.4 节 |
| execve | 59 | 221 | 优先使用受控进程创建 API |
| socket / connect / accept | 41 / 42 / 43 | 198 / 203 / 202 | 核对 sockaddr 和长度 |
| sendto / recvfrom | 44 / 45 | 206 / 207 | 不得与 epoll 的编号混淆 |
| bind / listen | 49 / 50 | 200 / 201 | 核对参数及结构体 |
| setsockopt / getsockopt | 54 / 55 | 208 / 209 | 208/209 不是 arm64 epoll_ctl/epoll_wait |
| epoll_create / epoll_create1 | 213 / 291 | 无 / 20 | create1 使用 flags，不是 size |
| epoll_ctl | 233 | 21 | 必须核对 epoll_event 布局 |
| epoll_wait / epoll_pwait | 232 / 281 | 无 / 22 | pwait 有额外 signal 参数，见 6.3 节 |
| madvise / getrandom / bpf | 28 / 318 / 321 | 233 / 278 / 280 | 核对内核版本及权限 |
| timer_create / timer_settime | 222 / 223 | 107 / 110 | 核对 sigevent/itimerspec |
| gettimeofday / clock_gettime | 96 / 228 | 169 / 113 | 优先使用 Go 时间 API |

查证时使用项目锁定版本的 `syscall/zsysnum_linux_*.go`、`golang.org/x/sys/unix/zsysnum_linux_*.go`；Linux arm64 的编号主要来自 `include/uapi/asm-generic/unistd.h`，同时核对 arm64 的包含与覆盖规则。

## 6. 示例与高风险替代说明

### 6.1 ABI0：64 位字节反转

Go 声明应放在两个架构均可见的声明文件中：

```go
package example

func Bswap64(v uint64) uint64
```

amd64 文件 `bswap_amd64.s`：

```asm
#include "textflag.h"

TEXT ·Bswap64(SB), NOSPLIT, $0-16
    MOVQ v+0(FP), AX
    BSWAPQ AX
    MOVQ AX, ret+8(FP)
    RET
```

arm64 文件 `bswap_arm64.s`：

```asm
#include "textflag.h"

TEXT ·Bswap64(SB), NOSPLIT, $0-16
    MOVD v+0(FP), R0
    REV R0, R0
    MOVD R0, ret+8(FP)
    RET
```

该签名在两架构的 ABI0 参数偏移相同。`$0-16` 表示零局部帧和 16 字节参数/返回区；`NOSPLIT` 仅用于此简单无调用叶子示例，不应推广到任意函数。

纯 Go arm64 替代可使用 `math/bits.ReverseBytes64`，但必须让原汇编声明只在 amd64 生效，在 arm64 定义带函数体的版本，避免同包重复声明。

### 6.2 write/openat 的寄存器准备（非完整函数）

以下仅说明 Linux/arm64 内核参数准备，不包含 Go 栈参数读取、runtime 阻塞处理、指针活跃性和错误封装，不可直接当作完整函数使用：

```asm
// write：R0=fd，R1=buf，R2=count
MOVD $64, R8
SVC $0
// R0 为原始返回值

// openat：R0=dirfd，R1=path，R2=flags，R3=mode
MOVD $56, R8
SVC $0
```

迁移 `open` 时需要明确 dirfd（如 `AT_FDCWD`）、路径终止、mode 和错误处理，不能仅将 amd64 的 2 换为 56。

### 6.3 epoll：API 与结构体都需改造

- Linux/arm64 使用 `epoll_create1`（20）、`epoll_ctl`（21）、`epoll_pwait`（22）。没有独立的旧 `epoll_create` / `epoll_wait` syscall。
- `epoll_wait` 四参数封装可由平台库实现为 `epoll_pwait`，但裸调用必须处理第 5/6 参数的信号掩码和大小语义，不能只更换编号。
- 内核 `epoll_event` 包含 32 位 `events` 和 64 位 `data` 联合体。Linux/amd64 的打包布局通常为 12 字节，Linux/arm64 通常为 16 字节，不能复用数组步长或硬编码偏移。
- 使用目标架构的 `unix.EpollEvent` / 平台封装，并核对 `ztypes_linux_amd64.go`、`ztypes_linux_arm64.go` 与目标内核头文件。测试多个事件、超时、中断和 data 值往返。

### 6.4 clone：禁止复制简化的裸线程示例

| 参数位 | Linux/amd64 | Linux/arm64 |
|---|---|---|
| 1 | flags（DI） | flags（R0） |
| 2 | child_stack（SI） | child_stack（R1） |
| 3 | parent_tid（DX） | parent_tid（R2） |
| 4 | child_tid（R10） | tls（R3） |
| 5 | tls（R8） | child_tid（R4） |

- 两架构的第 4/5 参数顺序不同；Go 上层函数签名可以相同，但搬运到内核寄存器时必须正确重排。
- 非零 child_stack 时，子线程返回后栈上下文已变化，不能继续照搬父线程的 FP 返回槽访问和 `RET`。
- 线程创建还涉及 TLS、Go `g`、栈、信号和调度器。`runtime.LockOSThread` 只绑定当前 goroutine，不是裸 clone 的替代；CGO pthread 也不能绕过 Go runtime 的线程接入规则。
- 进程创建优先使用 `os/exec`；Go 并发使用 goroutine。确需底层实现时，以项目 Go 版本的 runtime/进程创建源码为依据，由熟悉调度器与内核 ABI 的人员审查。本文不提供可直接复制的裸 clone 函数。

## 7. 迁移实施与验证流程

阶段 4 执行步骤 1～3 并读取后续验证要求，将适用验证项及技术依据写入 `$WORK_DIR/reports/fix_history.txt`；阶段 5 根据该记录执行步骤 4～7。第 8 节的静态风险项在阶段 4 核查，运行验证项由阶段 5 完成或明确标记待验证。纯 Go 替代和手写 arm64 方案均适用，专项检查按实际涉及的功能选择。

1. **方案确认**：读取阶段 3 确认的迁移范围与策略决策，不继承 CGO SIMD 策略。
2. **基准实现**：优先复用可信纯 Go 实现或 amd64 测试结果，形成正确性基准。
3. **逐函数适配**：保留 amd64 文件，核对 arm64 的声明、ABI、build tags、CPU 特性与回退。构建约束包含 OS 时保留相同 OS 限制。
4. **静态与编译验证**：使用项目实际 Go 版本，按项目构建命令构建 linux/amd64 与 linux/arm64；适用时运行目标平台 `go vet` 的 asmdecl 检查。交叉编译测试二进制不等于执行测试。
5. **目标平台运行验证**：在鲲鹏执行单元/差分测试，覆盖空输入、边界长度、零值、溢出、对齐和错误返回；amd64 同时回归。CGO 使用对应平台工具链。
6. **专项验证**：原子代码审查内存序并进行并发压力测试；向量验证尾部与 CPU 回退；syscall 验证错误、中断、结构体布局和 runtime 边界。`-race` 可作为补充，不能证明所有手写汇编内存访问均被检测。
7. 接入并验证每个可行的 SVE 候选，在目标鲲鹏 CPU 上与同入口基线及其他已接入的算子候选比较。分别记录构建、功能和性能结果。可行 SVE 尚未生成或未完成实测时标为待验证。

## 8. 迁移风险 Checklist

- [ ] 已确认是 Go 手写 Plan9 风格汇编，而非 GAS/CGO 或编译器输出。
- [ ] 已按阶段 3 确认的迁移范围与策略选择 arm64 汇编、纯 Go 替代或明确的功能降级。
- [ ] 已保留 amd64 实现，核对两架构符号/签名和文件选择，无重复定义。
- [ ] 已区分 ABI0、ABIInternal、AAPCS64 和 Linux syscall ABI。
- [ ] 已按实际工具链核对 FP 偏移、帧/参数大小、专用寄存器、SP 对齐、LR 和 GC 元数据。
- [ ] 已核对整数位宽、条件标志、零输入、复杂寻址和立即数限制。
- [ ] 原子代码的内存序、对齐、重试和 CPU 特性已经审查，未机械添加屏障。
- [ ] 向量代码已核对尾部、越界、排列、数值语义和可选特性的回退。
- [ ] syscall 已核对目标架构常量、参数/返回语义和 runtime 阻塞边界。
- [ ] 替代 syscall 已调整新增参数和语义，未只替换调用号。
- [ ] 内核结构体已按目标平台核对大小、对齐和数组步长，尤其 epoll_event。
- [ ] clone 等底层操作已审查架构参数顺序、子线程栈、TLS 与 runtime 边界。
- [ ] 双架构构建与运行验证结果分别有记录；未执行项已标记待验证。

## 9. 常见误区

1. **“Plan9 外壳相同，替换寄存器就能迁移”**：必须按指令与算法语义重写，不是字符串替换。
2. **“Go arm64 汇编默认使用 C ABI 的前 8 个参数和保存寄存器”**：普通手写汇编通常采用 ABI0，C ABI 不可直接套用。
3. **“FP 偏移一定不同/一定相同”**：两者都不成立，应按实际声明、类型布局和 ABI 核对。
4. **“x86 原子加拆成 Load-ALU-Store 就够了”**：该序列不是原子操作，屏障也不能凭空使其原子化。
5. **“arm64 syscall 编号可以按表直接替换”**：旧接口可能不存在，替代 API 的参数和结构体也可能变化。
6. **“epoll_event 在两架构布局相同”**：打包、大小和步长需分别核对，data 不是 int32。
7. **“交叉编译成功就是迁移验证成功”**：编译无法验证并发、syscall、边界行为和目标 CPU 性能。

## 10. 官方核对入口

核对时选择与项目 Go、`golang.org/x/sys` 和目标内核匹配的版本，不盲目使用最新分支。

- Go 汇编指南：[A Quick Guide to Go's Assembler](https://go.dev/doc/asm)。
- Go 源码：`src/cmd/compile/abi-internal.md`、`src/cmd/internal/obj/arm64/`、`src/runtime/textflag.h`、`src/runtime/asm_arm64.s`。
- Go syscall/runtime 参考：`src/syscall/zsysnum_linux_amd64.go`、`src/syscall/zsysnum_linux_arm64.go`、`src/runtime/sys_linux_amd64.s`、`src/runtime/sys_linux_arm64.s`。
- `golang.org/x/sys/unix`：`zsysnum_linux_*.go`、`ztypes_linux_*.go` 和 Linux 平台 syscall 封装。
- Linux 内核：`arch/x86/entry/syscalls/syscall_64.tbl`、`arch/arm64/include/uapi/asm/unistd.h`、`include/uapi/asm-generic/unistd.h`、`include/uapi/linux/eventpoll.h`。
- ARM ISA 权威参考：Arm A-Profile Architecture Reference Manual（Arm ARM）、Arm Intrinsics Search Engine 与 DDI0589 SVE Programmer's Guide（仅作离线/预研期指令语义查证，指令编码以当前主机 `gcc`/`llvm-mc` 工具链为准）。
- x86 ISA 权威参考：Intel 64 and IA-32 SDM Vol.2 与 Intel Intrinsics Guide（核对源指令 flags 副作用、舍入与边界语义）。
