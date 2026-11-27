# Go amd64 Plan 9 → arm64 Plan 9 汇编映射参考

> **Skill 集成说明**：本文件为用户收集语料的接入副本；语料在本仓库的落地结构见[三库架构参考](operator-libraries.md)（原 `plan9-corpus-integration.md` 接入说明未随附，其来源缺口保持原状）。下文“本工程/本机/已核对”均指原资料环境，不表示本仓库具备转换器或本次已验证。未随附的原工程/QEMU/工具链链接指向该说明的来源缺口；原始条目和外部证据保留。

- 初版日期：2026-11-12；补充核对日期：2026-11-13。
- 基础资料：[QEMU x86-64 → AArch64 汇编语义映射参考](plan9-corpus-integration.md#missing-qemu)。本表将其中的语义边界进一步落实到 Go 汇编语法；并非 QEMU 自带或导出的源码转换规则。
- 原表基线 Go 语法核对版本：**Go 1.26.10**，源码固定到提交 [`4e8c85f5319d999bfd7617fdc191631e5634e3c5`](https://github.com/golang/go/commit/4e8c85f5319d999bfd7617fdc191631e5634e3c5)。目标名采用 Go 的 `amd64`、`arm64`。
- 鲲鹏向量路线：优先 **SVE2 → SVE → NEON**；基础路线及[补充形式](#corpus-usage-forms)共覆盖 139 条向量相关记录。SVE 路线为语义描述，不绑定 Go 语法快照，v7 推荐通过 C Intrinsics + `c2plan9.py` 经 Clang 自动编码为 `WORD`。见[鲲鹏向量路线](#kunpeng-vector-routes)。
- 文档性质：面向转换器设计和人工迁移的条件化参考。规则和模板的实际执行证据按具体形式记录。
- 覆盖记录：**384 条指令/形式/指令族规则，加 9 条 Go 函数与元数据规则，共 393 条**。D 94、E 217、U 79。另附 16 行条件跳转及别名对照；遗漏形式补充新增 183 条，V96–V125 保留于基础表，[补充形式](#corpus-usage-forms)按实际源语义另列。
- 可筛选附件：[CSV 映射表](../../../assets/plan9-arm64/go-plan9-amd64-arm64-mapping.csv)。记录数、分类统计与导出字段见文末。

**分类描述的是本资料给出的转换规则，不是当前 kpmigrate 的支持状态。** 本工程已有一部分标量、向量和特定 AVX-512 路径；本表中的“暂不支持”表示没有在此给出可通用套用的完整规则，不表示硬件做不到，也不能据此推断现有工具不支持某个特定用法。工程现状另见 [README](plan9-corpus-integration.md#missing-project) 和 [验证说明](plan9-corpus-integration.md#missing-project)。

## 如何使用分类

| 标记 | 类别 | 判定标准 |
| --- | --- | --- |
| **D** | 可直接转换 | 在该行前提成立、寄存器和地址映射已完成时，可用一条 Go arm64 汇编语句表示该形式的所需效果。 |
| **E** | 需要多条指令展开 | 需要多条目标语句、额外临时值、状态维护或控制流改写；表中给出基本展开或设计路径。 |
| **U** | 暂不支持 | 尚未给出足够完整的通用规则，需要补足 ABI、异常、标志、浮点环境、内存模型或特定扩展的设计与验证。 |

同一助记符可以有不同分类：例如结果值之外的标志位全部失活时，寄存器形式的 `ADDQ` 可以是 D；要保留后续会读取的 x86 标志时，应按所需标志重新选择置标志形式或 E 规则。**不能只按助记符选行，必须同时匹配操作数形式、宽度和条件列。** 表中没有列出的指令或形式属于未覆盖，不能推定可转换。

这里的“一条”按 Go 汇编源语句计数。Go 汇编器可能把大立即数、符号访问等伪操作展开成多条机器指令；D 不承诺单条机器指令，也不承诺性能等价。E 中用中文描述的步骤是待实现规则，不是可直接粘贴的程序。

2026-11-13 的补充保留原条目编号，在各章继续编号，分别补入遗漏指令和已有指令族的具体形式。原有 U 类总览可以与新增的受限 D/E 子规则并存：只有子规则明确列出的前提成立时，才能使用该子规则；不能据此将整个家族升级为已支持。涉及性能提示、硬件随机数、缓存维护或系统状态的条目，还要明确迁移所需的行为，不能仅以“目标存在相似指令”判为 D。

## 共同前提与记号

1. **先建立寄存器映射。** 示例中常用 `AX → R0`、`BX → R1`、`CX → R2`，只是该示例的符号对应；它们不是 Go ABI 规定的参数寄存器映射。各章明确指定的映射优先。目标临时寄存器必须经过活跃性分析分配，避免覆盖 Go 保留寄存器、仍活跃的数据及地址。
2. **先明确每种写回宽度。** amd64 的 `B/W/L/Q` 通常表示 8/16/32/64 位；arm64 的 `B/H/W/D` 通常表示 8/16/32/64 位。amd64 32 位通用寄存器写回清零高 32 位，8/16 位写回保留其余位。arm64 `MOVB`、`MOVH`、`MOVW` 的寄存器或加载形式涉及符号扩展，不能按字母相似程度替换。
3. **普通访存需要地址和宽度已证明一致。** D 访存行只覆盖对应宽度的普通有效内存访问，并要求目标形式可编码、对齐条件满足。复杂地址生成、符号重定位、读改写、共享内存同步、MMIO 及精确故障恢复不自动包含在 D 中；应结合独立地址、原子或系统规则判断。
4. **“flags 失活”包括控制流后继。** 不是只检查下一条指令。若后续读取某个 x86 标志，必须证明其生产者、保存方式、消费方式一致。ARM 的 NZCV 没有 x86 PF/AF；也不能不加区分地把 ARM C 当成 x86 CF。
5. **原表回退基线为 AArch64 和通常可用的 Advanced SIMD；鲲鹏主要优化目标采用 SVE2 → SVE → NEON。** 具体 SVE/SVE2 路线、实际 VL 和落码方式见[独立补充](#kunpeng-vector-routes)。LSE、CSSC、密码学等扩展仍需逐项证明；硬件有指令不等于 Go 汇编器接受同名语句。
6. **向量寄存器的可观察状态必须明确。** 只迁移低 128 位时，要证明更高部分失活；legacy SSE、VEX 与 EVEX 在上部清零、保留、掩码和广播方面的行为不能混用。
7. **函数边界采用明确的 Go ABI。** 普通 Go 汇编函数通常涉及 ABI0；跨函数调用、栈帧、返回地址、栈增长和 GC 元数据需要单独处理。不能把 `FP`、`SP`、`SB` 及 `TEXT` 元数据当成普通字符串替换。ABIInternal 的规则还受 Go 版本约束。

上述约定缩小的是本表的适用范围，不是对原始 x86 指令语义的更改。任何一项无法证明，就应转到展开规则或暂不支持类别。

### 操作数顺序与标志位的关键约定

以下 `AX → R0`、`BX → R1`，仅表示数值关系和必要的条件标志；代码片段不是完整函数。

| amd64 Go 写法 | 数值或比较语义 | arm64 Go 写法 |
| --- | --- | --- |
| `MOVQ AX, BX` | `BX = AX` | `MOVD R0, R1` |
| `ADDQ BX, AX` | `AX = AX + BX` | `ADD R1, R0, R0`，仅在相关 flags 失活时 |
| `SUBQ BX, AX` | `AX = AX - BX` | `SUB R1, R0, R0`，仅在相关 flags 失活时 |
| `CMPQ AX, BX` | 比较 `AX - BX` | `CMP R1, R0`，结合下一项的 flags 约定 |

**Go amd64 的 `CMP` 第一操作数是减法左值；Go arm64 的 `CMP` 第二操作数是减法左值。** 这与普通双操作数减法的写回规则不同。源码证据可沿 [amd64 指令编码表](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go) 和 [arm64 语法说明](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/doc.go) 核对。

本表条件分支采用 **ARM 原生比较/减法产生的 NZCV**：等宽减法下，`N ↔ SF`、`Z ↔ ZF`、`V ↔ OF`，但 **`C = 1 - CF`**。因此比较后的 x86 无符号小于跳转 `JCS`/`JB` 对应 ARM `BCC`/`BLO`。加法的进位通常同极性，不能把此反转规则无条件用于全部指令。工程现有实现可能自行编码、保存或反转 carry；采用不同表示时必须连同生产者和消费者一起修改，不能混用两套约定。

## 阅读入口

- [标量整数、位操作与数据传送](#scalar)
- [SIMD、浮点与密码学](#simd)
- [暂不支持向量条目的受限E展开](#vector-u-expansions)
- [鲲鹏 SVE2 → SVE → NEON 向量路线](#kunpeng-vector-routes)
- [控制流、栈、原子与系统行为](#control)
- [Go 函数与元数据](#metadata)
- [本次补充范围与记录](#supplement-20261113)
- [覆盖范围、CSV 与维护](#maintenance)


<a id="scalar"></a>

## 标量整数：145 条 Go Plan 9 形式映射

本节承接[QEMU 映射文档](plan9-corpus-integration.md#missing-qemu)的“标量整数与条件运算”及“标志位不能当作同名寄存器直接对应”两节。QEMU 的指令语义、TCG 运算和 AArch64 后端帮助判断可行性；下表目标栏另按 **Go 1.26.10 ARM64 汇编语法**整理，不是把 QEMU 输出直接改写为 Go 文本。

为使每个例子可读，局部约定 `AX→R0`、`BX→R1`、`CX→R2`、`DX→R3`，`R8/R9` 为已确认空闲的临时寄存器。这只是表内记号，不能作为跨函数、跨调用的寄存器分配方案。源操作数 `AL/AH` 分别对应 `AX` 的位 0–7/8–15，`BL` 对应 `BX` 的位 0–7，`CL` 对应 `CX` 的位 0–7。单元格中的“；”分隔候选语句或不同形式，不能将整个单元格当作一行汇编复制。

`D` 只在该行前提成立时表示一条目标 **Go 汇编语句**；Go 汇编器仍可能把常量、地址等伪指令展开。`E` 表示本表提出的规则需要多条语句或额外语义分析，不保证它是最短序列；额外前提成立时可出现局部单条特化。`U` 表示本表尚未给出安全的通用规则；原因与解锁条件写在同一行。下列分类不描述当前转换器已经实现哪些功能。本节共 145 条：D 66 条、E 74 条、U 5 条。

AMD64 `B/W/L/Q` 是 8/16/32/64 位；ARM64 Go 内存指令的 `B/H/W/D` 是 8/16/32/64 位。尤其不能把 AMD64 `MOVW` 直接改名为 ARM64 `MOVW`。普通寄存器写入中，AMD64 32 位结果会清除高 32 位，8/16 位结果会保留其余位；ARM64 的窄加载/扩展通常写完整目标寄存器。

| 编号 | Go amd64形式 | 类别 | Go arm64形式或展开 | 成立条件/不支持原因 | 证据 |
|---|---|---|---|---|---|
| S01 | `MOVQ BX, AX` | D | `MOVD R1, R0` | 64 位整数寄存器传送；不改变 flags。 | [GS-MOV]；[GS-SYN]；[GS-REG]；[QS] |
| S02 | `MOVQ 16(BX), AX` | D | `MOVD 16(R1), R0` | 同一有效地址、普通 8 字节读取；目标寻址有效；不附带原子或排序语义。 | [GS-MOV]；[GS-SYN]；[QS] |
| S03 | `MOVQ AX, 16(BX)` | D | `MOVD R0, 16(R1)` | 同一有效地址、普通 8 字节写入；目标寻址有效。 | [GS-MOV]；[GS-SYN]；[QS] |
| S04 | `MOVQ $-1, AX` | D | `MOVD $-1, R0` | 保持同一 64 位常量；一条 Go 语句不保证一条机器指令；不改变 flags。 | [GS-MOV]；[GS-ARM]；[QS] |
| S05 | `MOVL BX, AX` | D | `MOVWU R1, R0` | 截取低 32 位并把高 32 位清零；不能使用会符号扩展的 `MOVW` 代替。 | [GS-MOV]；[GS-SYN]；[GS-REG]；[QS] |
| S06 | `MOVL 4(BX), AX` | D | `MOVWU 4(R1), R0` | 普通 4 字节读取后零扩展至 64 位；有效地址相同。 | [GS-MOV]；[GS-SYN]；[GS-ARM]；[QS] |
| S07 | `MOVL AX, 4(BX)` | D | `MOVW R0, 4(R1)` | 只写低 4 字节；这里目标 `MOVW` 是 32 位存储，不是符号扩展加载。 | [GS-MOV]；[GS-SYN]；[GS-ARM]；[QS] |
| S08 | `MOVBQZX BL, AX` | D | `MOVBU R1, R0` | 取源低 8 位，完整目标寄存器清零扩展；内存源需同样保持 1 字节读取。 | [GS-MOV]；[GS-SYN]；[GS-REG]；[QS] |
| S09 | `MOVWQZX BX, AX` | D | `MOVHU R1, R0` | 取源低 16 位，零扩展至 64 位；目标是 `H` 而非 `W`。 | [GS-MOV]；[GS-SYN]；[GS-REG]；[QS] |
| S10 | `MOVLQSX BX, AX` | D | `MOVW R1, R0` | 将源低 32 位按有符号数扩展至 64 位。 | [GS-MOV]；[GS-SYN]；[GS-REG]；[QS] |
| S11 | `MOVBQSX BL, AX` | D | `MOVB R1, R0` | 将源低 8 位按有符号数扩展至 64 位；不是部分写入。 | [GS-MOV]；[GS-SYN]；[GS-REG]；[QS] |
| S12 | `MOVWQSX BX, AX` | D | `MOVH R1, R0` | 将源低 16 位按有符号数扩展至 64 位。 | [GS-MOV]；[GS-SYN]；[GS-REG]；[QS] |
| S13 | `MOVBLZX BL, AX`；`MOVWLZX BX, AX` | D | 分别为 `MOVBU R1, R0`；`MOVHU R1, R0` | 零扩展到 32 位后清高 32 位，与直接零扩展到 64 位数值相同；两种来源位宽分别匹配。 | [GS-MOV]；[GS-REG]；[QS] |
| S14 | `MOVBLSX BL, AX`；`MOVWLSX BX, AX` | D | 分别为 `SXTBW R1, R0`；`SXTHW R1, R0` | 只覆盖寄存器源：符号扩展至 32 位后清高 32 位；不能直接符号扩展到 64 位。内存源需窄读取后再扩展，按 E 另作规则。 | [GS-MOV]；[GS-ARM]；[QS] |
| S15 | `MOVB BL, AL` | D | `BFI $0, R1, $8, R0` | 保留原 `AX` 的位 8–63；ARM64 `MOVB R1,R0` 不具有这个语义。 | [GS-MOV]；[GS-BF]；[QS] |
| S16 | `MOVW BX, AX` | D | `BFI $0, R1, $16, R0` | 只替换低 16 位，保留原 `AX` 的位 16–63；不改变 flags。 | [GS-MOV]；[GS-BF]；[QS] |
| S17 | `MOVB AH, BL` | E | `UBFX $8, R0, $8, R8`；`BFI $0, R8, $8, R1` | 先提取源高字节，再插入目标低字节；临时寄存器必须空闲。高字节不能按整个 `AX` 映射。 | [GS-MOV]；[GS-BF]；[GS-ARM]；[QS] |
| S18 | `MOVB (BX), AL`；`MOVW (BX), AX` | E | 分别用 `MOVBU (R1), R8` 或 `MOVHU (R1), R8` 读取，再用 `BFI $0, R8, $8, R0` 或 `BFI $0, R8, $16, R0` 插入 | 保持读取宽度并保留目标高位；若分析证明高位之后不再使用，可另行优化。 | [GS-MOV]；[GS-SYN]；[GS-BF]；[QS] |
| S19 | `MOVB AL, (BX)`；`MOVW AX, (BX)` | D | 分别为 `MOVB R0, (R1)`；`MOVH R0, (R1)` | 分别只写 1/2 字节普通内存；存储本身不修改源寄存器或 flags。 | [GS-MOV]；[GS-SYN]；[GS-ARM]；[QS] |
| S20 | `LEAQ 16(BX)(CX*4), AX` | E | `ADD R2<<2, R1, R0`；`ADD $16, R0, R0` | 仅计算地址，不能加载内存；按 64 位加法处理；两条非置标志指令保持 flags。带符号重定位或特殊寻址需另作规则。 | [GS-MOV]；[GS-SYN]；[GS-ARM]；[QS] |
| S21 | `LEAQ 16(BX), AX` | D | `ADD $16, R1, R0` | 普通 64 位基址加位移；不得用 `ADDS`；不涵盖 32 位地址截断或符号重定位。 | [GS-MOV]；[GS-ARM]；[QS] |
| S22 | `XCHGQ AX, BX` | E | `MOVD R0, R8`；`MOVD R1, R0`；`MOVD R8, R1` | 两个普通寄存器交换；临时寄存器空闲；内存形式另有隐含原子语义，不能套用。 | [GS-AMD]；[GS-SYN]；[QS] |
| S23 | `BSWAPQ AX` | D | `REV R0, R0` | 对全部 8 字节倒序；两端均不修改 flags。 字节交换访存另见 S77–S80。 | [GS-BIT]；[GS-ARM]；[QS] |
| S24 | `BSWAPL AX` | D | `REVW R0, R0` | 仅低 4 字节倒序，结果清高 32 位；两端均不修改 flags。 字节交换访存另见 S77–S80。 | [GS-BIT]；[GS-ARM]；[QS] |
| S25 | `ADDQ BX, AX` | D | `ADD R1, R0, R0` | 结果模 2^64；本次 ADD 产生的所有 x86 flags 均不再被读取。flags 仍活跃时按 S66/S67 的消费者条件判定；仅需可对应的 NZCV 时仍可为 D。 | [GS-ALU]；[GS-SYN]；[GS-ARM]；[QS] |
| S26 | `ADDL BX, AX` | D | `ADDW R1, R0, R0` | 32 位运算且清高 32 位；本次产生的 flags 均不再使用；不能改成 64 位 `ADD`。 | [GS-ALU]；[GS-ARM]；[QS] |
| S27 | `SUBQ BX, AX` | D | `SUB R1, R0, R0` | 计算旧 AX 减 BX；本次产生的 flags 均不再使用。Go ARM64 非交换运算的源顺序须保持。 | [GS-ALU]；[GS-SYN]；[GS-ARM]；[QS] |
| S28 | `SUBL BX, AX` | D | `SUBW R1, R0, R0` | 32 位减法且清高 32 位；本次产生的 flags 均不再使用。 | [GS-ALU]；[GS-ARM]；[QS] |
| S29 | `ADDB BL, AL`；`ADDW BX, AX` | E | 先计算低位结果，再以 `BFI` 插入低 8/16 位；若 flags 被使用，另按实际位宽生成所需 flags | 不能以 `ADDW` 的 32 位 NZCV 代表 8/16 位加法结果；必须保留目的其余位。 | [GS-ALU]；[GS-BF]；[QS] |
| S30 | `INCQ AX`；`DECQ AX` | D | 分别为 `ADD $1, R0, R0`；`SUB $1, R0, R0` | 源保留 CF；目标非置标志指令也不改现有 NZCV；源实际更新的 OF/SF/ZF/AF/PF 必须均不再使用。否则 E，并保留旧 CF。 | [GS-ALU]；[GS-ARM]；[QS] |
| S31 | `NEGQ AX` | D | `NEG R0, R0` | 64 位二补数取负；本次产生的全部 x86 flags 均不再使用。 | [GS-ALU]；[GS-REG]；[QS] |
| S32 | `ADCQ BX, AX` | E | 先把输入 x86 CF 建立为 ARM C，再按需求使用 `ADC R1, R0, R0` 或 `ADCS R1, R0, R0`；必要时补算 PF/AF | 依赖输入 CF，不能仅因输出 flags 不使用而省略输入状态。只有已证明 C=CF 且输出 flags 满足合同，才能局部简化为一条。 窄位宽形式见 S110–S113；ADX 独立进位链见 S68–S69。 | [GS-ALU]；[GS-ARM]；[QS] |
| S33 | `SBBQ BX, AX` | E | 先建立 ARM C=1−x86 CF，再用 `SBC R1, R0, R0` 或 `SBCS R1, R0, R0`；按需求转换结果 flags | ARM SBC 减去的是 1−C；不能把 SBB 直接替换为 SBC 并沿用加法后的 C。 窄位宽形式见 S110–S113；ADX 独立进位链见 S68–S69。 | [GS-ALU]；[GS-ARM]；[QS] |
| S34 | `CMPQ AX, BX` | D | `CMP R1, R0` | 两端计算 AX−BX。限后续条件已整体映射：ZF→Z、SF→N、OF→V，x86 CF=1−ARM C；不消费 PF/AF/完整 RFLAGS，也不能把结果交给未经转换的 ADC。 | [GS-ALU]；[GS-CMP]；[QS] |
| S35 | `CMPL AX, BX` | D | `CMPW R1, R0` | 只比较低 32 位；遵守 S34 的条件映射和 flags 消费限制；ARM64 `CMP` 本身是 64 位形式。 | [GS-ALU]；[GS-ARM]；[GS-CMP]；[QS] |
| S36 | `TESTQ BX, AX` | D | `TST R1, R0` | 限消费 ZF/SF 及已知为零的 CF/OF；ARM TST 令 C/V 为零，此时 C=CF，不使用比较后的借位反向约定。若消费 PF 或完整 flags 则 E。 | [GS-ALU]；[GS-ARM]；[QS] |
| S37 | `ANDQ BX, AX` | D | `AND R1, R0, R0` | 64 位按位与；本次产生的全部 x86 flags 均不再使用。需要 Z/S 等结果时必须重新选择置标志形式和条件合同。 | [GS-ALU]；[GS-ARM]；[QS] |
| S38 | `ORQ BX, AX` | D | `ORR R1, R0, R0` | 64 位按位或；本次产生的全部 x86 flags 均不再使用；Go ARM64 助记符为 `ORR`。 | [GS-ALU]；[GS-ARM]；[QS] |
| S39 | `XORQ BX, AX` | D | `EOR R1, R0, R0` | 64 位按位异或；本次产生的全部 x86 flags 均不再使用；Go ARM64 助记符为 `EOR`。 | [GS-ALU]；[GS-ARM]；[QS] |
| S40 | `NOTQ AX` | D | `MVN R0, R0` | 64 位逐位取反；两端均不修改 flags。 | [GS-ALU]；[GS-ARM]；[QS] |
| S41 | `ANDL BX, AX`；`ORL BX, AX`；`XORL BX, AX` | D | 分别为 `ANDW R1, R0, R0`；`ORRW R1, R0, R0`；`EORW R1, R0, R0` | 32 位结果清高 32 位；本次产生的全部 x86 flags 均不再使用。 | [GS-ALU]；[GS-ARM]；[QS] |
| S42 | `SHLQ $3, AX` | D | `LSL $3, R0, R0` | 本例移位数有效；一般立即数先按源的 6 位掩码规则规范化；本次产生的 flags 不再使用。移位数零时需保留原 flags。 双精度移位/冒号形式见 S94–S98；其他窄移位和旋转见 S139–S143。 | [GS-BIT]；[GS-ARM]；[QS] |
| S43 | `SHRQ $3, AX`；`SARQ $3, AX` | D | 分别为 `LSR $3, R0, R0`；`ASR $3, R0, R0` | 分别为逻辑/算术右移；遵守 64 位计数掩码；本次产生的 flags 不再使用。 双精度移位/冒号形式见 S94–S98；其他窄移位和旋转见 S139–S143。 | [GS-BIT]；[GS-ARM]；[QS] |
| S44 | `SHLQ CL, AX` | D | `LSL R2, R0, R0` | 源编码读取 CL，硬件只用其低 6 位；ARM64 可变 64 位移位也只取低 6 位；本次产生的 flags 不再使用。 双精度移位/冒号形式见 S94–S98；其他窄移位和旋转见 S139–S143。 | [GS-BIT]；[GS-ARM]；[QS] |
| S45 | `SHLL CL, AX` | D | `LSLW R2, R0, R0` | 两端计数均取低 5 位，32 位结果清高 32 位；本次产生的 flags 不再使用。 双精度移位/冒号形式见 S94–S98；其他窄移位和旋转见 S139–S143。 | [GS-BIT]；[GS-ARM]；[QS] |
| S46 | `ROLQ $3, AX`；`RORQ $3, AX` | D | 分别为 `ROR $61, R0, R0`；`ROR $3, R0, R0` | 本例只要求数据结果；源实际修改的 CF/OF 不再使用，其他源 flags 保持；一般计数先规范化，零计数不得错误更新 flags。 双精度移位/冒号形式见 S94–S98；其他窄移位和旋转见 S139–S143。 | [GS-BIT]；[GS-ARM]；[QS] |
| S47 | `SHLB CL, AL`；`SHLW CL, AX` | E | 计数先按 x86 的低 5 位规则处理，计算 8/16 位结果后 `BFI` 回写；需要时独立计算 CF/OF 等 | 不能按 8/16 位循环截断计数；如 8 位逻辑移位计数为 8，其结果为零而不是原值；保留目的高位。 双精度移位/冒号形式见 S94–S98；其他窄移位和旋转见 S139–S143。 | [GS-BIT]；[GS-BF]；[QS] |
| S48 | `RCLQ CL, AX`；`RCRQ CL, AX` | U | 本表未给出通用展开 | 输入包含 CF，数据与进位共同参与 65 位旋转；不能直接用 ROR。解锁需明确计数规约、零计数、输出 CF/OF 规则及携带 CF 的展开。 其他位宽的携带 CF 旋转限制见 S143。 | [GS-BIT]；[QS] |
| S49 | `BSFQ BX, AX` | E | 非零输入数据路径：`RBIT R1, R8`；`CLZ R8, R0`；另生成必要的零输入分支和 ZF | 非零输入时得到最低置位位置；零输入的目标在 x86 架构上未定义。若要复现 QEMU 所选行为，应明确该约定；不得声称无条件等价于 TZCNT。 W/L 位扫描与计数见 S123–S129。 | [GS-BIT]；[GS-ARM]；[QS] |
| S50 | `BSRQ BX, AX` | E | 非零输入数据路径：`CLZ R1, R8`；`EOR $63, R8, R0`；另处理 ZF 与零输入策略 | 非零时 63−CLZ 与异或 63 等值；零输入时不能直接套用结果，须明确源未定义结果的处理约定。 W/L 位扫描与计数见 S123–S129。 | [GS-BIT]；[GS-ARM]；[QS] |
| S51 | `TZCNTQ BX, AX` | E | `RBIT R1, R8`；`CLZ R8, R0`；输出 flags 仍被使用时补算 CF/ZF | 数据路径包含输入零→64；源 CF 表示输入为零，ZF 表示输出为零，两者不能照搬普通 CMP 的 flags。要求源 CPU 语义确认为 TZCNT。 W/L 位扫描与计数见 S123–S129。 | [GS-BIT]；[GS-ARM]；[QS] |
| S52 | `LZCNTQ BX, AX` | D | `CLZ R1, R0` | 输入零返回 64；源产生的 CF/ZF 不再被使用；要求源 CPU 语义确认为 LZCNT，而不是不支持扩展时的旧指令解释。 W/L 位扫描与计数见 S123–S129。 | [GS-BIT]；[GS-ARM]；[QS] |
| S53 | `POPCNTQ BX, AX` | E | 用掩码、移位、加法构成逐级位计数；或采用经过目标扩展检查的向量计数方案；必要时生成源 flags | 基线规则不假定可用某条新扩展的标量人口计数指令；x86 ZF 取决于输入为零，其他定义 flags 被清零。 W/L 位扫描与计数见 S123–S129。 | [GS-BIT]；[GS-ARM]；[QS] |
| S54 | `BTQ CX, AX` | E | 索引取模 64，提取所选位并写入逻辑 CF 状态；若后续已知，可把条件消费者一起改写 | BT 不写数据目的；通常不能把被测位直接放入 ARM C 而不处理其他仍活跃 flags。内存 BT 的跨字地址语义另行处理。 | [GS-BIT]；[QS] |
| S55 | `BTSQ CX, AX`；`BTRQ CX, AX`；`BTCQ CX, AX` | E | 先保存旧测试位供 CF，再构造 `1 << (index mod 64)`；分别 ORR、BIC、EOR 写回 | 这是寄存器形式；旧位必须在修改前提取。内存形式还涉及位串地址和可能的 LOCK 原子语义，不能直接套用。 | [GS-BIT]；[GS-ARM]；[QS] |
| S56 | `ANDNQ AX, BX, DX` | D | `BIC R1, R0, R3` | 结果为 AX 与 BX 逐位取反后的按位与；Go 源的第二操作数被取反。源产生的 flags 均不再使用；目标不得误用 `BIC R0,R1,R3`。 L 形式见 S130–S134；BLS/RORX 见 S72–S76。 | [GS-BMI]；[GS-SYN]；[GS-ARM]；[QS] |
| S57 | `SHLXQ CX, AX, DX`；`SHRXQ CX, AX, DX`；`SARXQ CX, AX, DX` | D | 分别为 `LSL R2, R0, R3`；`LSR R2, R0, R3`；`ASR R2, R0, R3` | Go BMI2 次序为计数、数据、目标；64 位计数按低 6 位；这些源指令不更新 flags，目标也不更新。 L 形式见 S130–S134；BLS/RORX 见 S72–S76。 | [GS-BMI]；[GS-ARM]；[QS] |
| S58 | `BEXTRQ CX, AX, DX` | E | 从 CX 取起始位与长度，检查起始位/长度边界，再用移位和掩码抽取；按需计算 ZF 等 | Go 次序为控制、数据、目标；ARM UBFX 的立即数字段不能替代任意运行时控制寄存器；超界结果和 flags 必须覆盖。 L 形式见 S130–S134；BLS/RORX 见 S72–S76。 | [GS-BMI]；[GS-BF]；[QS] |
| S59 | `BZHIQ CX, AX, DX` | E | 读取 CX 低 8 位作为索引；索引小于 64 时清高位，否则保留整个源；按需生成 CF/ZF/SF 等 | BZHI 的索引规则不是普通移位的模 64；索引≥64 时 CF=1，不能先把索引截成低 6 位。 L 形式见 S130–S134；BLS/RORX 见 S72–S76。 | [GS-BMI]；[QS] |
| S60 | `PEXTQ BX, AX, DX`；`PDEPQ BX, AX, DX` | U | 本表未提供任意掩码的通用展开 | Go 形式中第一操作数为掩码、第二为数据；需要有证明的逐位提取/散布循环或受约束的常量掩码特化。解锁还需验证别名、临时寄存器与 flags 保持。 L 形式见 S130–S134；BLS/RORX 见 S72–S76。 | [GS-BMI]；[QS] |
| S61 | `IMULQ BX, AX` | D | `MUL R1, R0, R0` | 只保留 64 位乘积低半，带符号/无符号低半相同；源定义的 CF/OF 不再使用，不能用于需要乘积高半的形式。 IMUL3 见 S91–S93；MULX 双目的规则见 S70–S71。 | [GS-MULDIV]；[GS-ARM]；[QS] |
| S62 | `MULQ BX`；`IMULQ BX` | E | 先 `MUL R1, R0, R8`；再分别 `UMULH R1, R0, R3` 或 `SMULH R1, R0, R3`；最后 `MOVD R8, R0`；按需计算 CF/OF | 一操作数源隐含读 AX 并写 DX:AX；必须在算高半前保存旧 AX；一般寄存器别名和内存源另行分析。 IMUL3 见 S91–S93；MULX 双目的规则见 S70–S71。 | [GS-MULDIV]；[GS-ARM]；[QS] |
| S63 | `DIVQ BX`；`IDIVQ BX` | U | 本表未给出保持完整语义的通用展开；不能直接改为 `UDIV`/`SDIV` | 源被除数为 128 位 DX:AX，输出 AX 商与 DX 余数；还含除零及商溢出异常。解锁需双宽除法规则，或证明 DX 高半满足收窄条件并明确异常约定。 | [GS-MULDIV]；[QS] |
| S64 | `CMOVQEQ BX, AX` | D | `CSEL EQ, R1, R0, R0` | 只覆盖寄存器源，已有 NZCV.Z 正确表示源 ZF；选择不修改 flags。内存源即使条件为假也有读取语义；完整条件、W/L/Q 及内存源规则见 S99–S105，特别注意 CMOVL 假条件也清高。 | [GS-ALU]；[GS-CSEL]；[QS] |
| S65 | `SETEQ AL` | E | `CSET EQ, R8`；`BFI $0, R8, $8, R0` | 已有 NZCV.Z 正确表示源 ZF；只写 AL，保留 AX 其余位；不能用 `CSET EQ,R0` 覆盖整个目标。 完整条件、内存目的及高字节目的见 S106–S109。 | [GS-AMD]；[GS-CSEL]；[GS-BF]；[QS] |
| S66 | `ADDQ BX, AX` | D | `ADDS R1, R0, R0` | 仅本次更新的 CF/ZF/SF/OF 可被后续读取，PF/AF 不再使用；64 位结果直接对应 ARM C/Z/N/V。后续条件、ADC 等必须知道此处 C=CF，不能沿用减法后的借位反向约定；中间不能未经处理地覆盖仍活跃的 NZCV。 | [GS-ALU]；[GS-ARM]；[QS] |
| S67 | `ADDQ BX, AX`；`SUBQ BX, AX`，且 PF/AF 仍被使用 | E | 保留原始 a=AX、b=BX，并计算按源位宽截断的 r；PF 为 r 低 8 位的偶校验，可用 EOR/LSR 逐级异或折叠后对最低位取反；AF=`((a xor b xor r) >> 4) & 1`，可用 EOR、LSR、AND 提取 | 此处公式针对普通 ADD/SUB；a、b、r 必须属于同一源位宽，不能拿覆盖后的 a 代替旧值。PF/AF 无对应 NZCV 位，需独立保存并改写其消费者；其他 flags 按需求同步生成，SUB 的 CF 与 ARM C 相反。跨指令按每个 flags 位追踪“写入/保留/未定义”，尤其不能因后续指令更新部分 flags 就丢弃仍活跃的旧位；8/16 位形式还需保留目的寄存器其余位。 | [GS-ALU]；[GS-ARM]；[QS] |

### 标量补充：扩展指令、条件结果与遗漏的宽度/操作数形式

以下续编号保留 S01–S67。沿用 `AX→R0`、`BX→R1`、`CX→R2`、`DX→R3`；`R8/R9` 是已分配的空闲临时寄存器。新增条目仍按限定形式分类，不能把一行的 D 扩大到任意寻址、flags 状态或位宽。表中的家族范围、`cc`、`c`、`w` 和公式是文档记号，不是可直接传给 Go 汇编器的操作数。

为避免把 8/16 位算术错误套成 ARM64 的 32 位算术，下文的“按 w 位生成算术 flags”指：先保存未被覆盖的源 a、b 和输入进位 c，并将 a、b 规范为 w 位；计算未截断的加减及截断结果 r。加法 CF 表示无符号和越过 2^w；减法 CF 表示借位，即 a 小于 b+c。对普通 ADD/ADC，OF 为 `~(a xor b) and (a xor r)` 的第 w−1 位；对 SUB/SBB 为 `(a xor b) and (a xor r)` 的该位；AF 为 `(a xor b xor r)` 的第 4 位；SF 为 r 的第 w−1 位，ZF 为 r=0，PF 为 r 低 8 位的偶校验。64 位的未截断进位须通过分步加法及进位合并实现，不能假定存在一个 65 位 Go 通用寄存器。INC/DEC 保留旧 CF；未定义的 flags 不建立特定数值承诺。计算 PF/AF 等软件表示时，必须保存仍活跃的其他 flags，再统一改写消费者。[QS]

条件组 **N14** 明确包含 `EQ,NE,LT,LE,GT,GE,CS,CC,HI,LS,MI,PL,OS,OC`；另两种是 `PS,PC`。若已有 NZCV 来自正确模拟源 flags 的减法/比较，且 N=SF、Z=ZF、V=OF、C=1−CF，则上述 N14 对应 ARM 条件依次为 `EQ,NE,LT,LE,GT,GE,LO,HS,HI,LS,MI,PL,VS,VC`。这与所搬运数据的宽度独立：例如 64 位比较之后可以使用 32 位 CMOV。若 flags 来自加法或 TEST，须重新确认 C 的含义；不能照搬此条件表。PS/PC 必须读取逻辑 PF。CMOV 和 SET 本身均不修改源 flags，临时比较若覆盖 NZCV，须保存并恢复或持续使用软件 flags 表示。[GS-CSEL]、[GS-ALU]、[QS]

| 编号 | Go amd64形式 | 类别 | Go arm64形式或展开 | 成立条件/不支持原因 | 证据 |
|---|---|---|---|---|---|
| S68 | `ADCXQ BX, AX`；`ADCXL BX, AX` | E | 读取旧 CF；按 64/32 位计算 a+b+CF，并合并两次加法的无符号进位；写数据结果及新 CF | 仅 CF 被更新，必须保留旧 OF/ZF/SF/PF/AF；L 写回清高 32 位。不能直接以 ADCS 覆盖整个 x86 flags 状态。 | [GSA-ADX]；[GS-ARM]；[QS] |
| S69 | `ADOXQ BX, AX`；`ADOXL BX, AX` | E | 读取旧 OF 作为 0/1 进位；计算 a+b+OF，把无符号进位写回逻辑 OF；其他 flags 保留 | 此处 OF 是独立进位链位，不能取普通 ADDS 的有符号溢出 V 代替；L 写回清高 32 位。可与 S68 交错，两个链状态不能相互覆盖。 | [GSA-ADX]；[GS-ARM]；[QS] |
| S70 | `MULXQ BX, AX, CX` | E | `MUL R1, R3, R8`；`UMULH R1, R3, R9`；`MOVD R8, R0`；`MOVD R9, R2` | 隐式乘数为旧 DX；Go 次序为显式乘数、低半目的、高半目的；不改 flags。通用别名规则必须在覆盖输入前得到两个乘积半部，先提交低半再高半；两个目的相同时最终保留高半。内存源先作等宽读取。 | [GSA-MULX]；[GS-ARM]；[GSA-QMULX]；[QS] |
| S71 | `MULXL BX, AX, CX` | E | `UMULL R1, R3, R8`；`MOVWU R8, R0`；`LSR $32, R8, R2` | 以 BX、隐式 DX 的低 32 位作无符号乘法；两个目标均清高 32 位；不改 flags。别名提交次序同 S70，不能用 MULW 丢掉高半。 | [GSA-MULX]；[GS-ARM]；[GSA-QMULX]；[QS] |
| S72 | `BLSIQ BX, AX`；`BLSIL BX, AX` | E | Q 数据路径 `NEG R1, R8`；`AND R1, R8, R0`；L 使用 NEGW、ANDW；活跃 flags 另生成 | 数据为 x and (−x)。CF=(x≠0)，ZF=(结果=0)，SF 取结果最高位，OF=0；AF/PF 未定义。L 结果清高 32 位；需要 flags 时先保存原 x。 | [GSA-BLS]；[GS-ARM]；[QS] |
| S73 | `BLSMSKQ BX, AX`；`BLSMSKL BX, AX` | E | Q 数据路径 `SUB $1, R1, R8`；`EOR R1, R8, R0`；L 使用 SUBW、EORW | 数据为 x xor (x−1)，零输入得到该位宽的全 1；CF=(x=0)，ZF=0，SF 取结果最高位，OF=0；AF/PF 未定义。不可把 ZF 误设为输入是否为零。 | [GSA-BLS]；[GS-ARM]；[QS] |
| S74 | `BLSRQ BX, AX`；`BLSRL BX, AX` | E | Q 数据路径 `SUB $1, R1, R8`；`AND R1, R8, R0`；L 使用 SUBW、ANDW | 数据为 x and (x−1)；CF=(x=0)，ZF=(结果=0)，SF 取结果最高位，OF=0；AF/PF 未定义。L 清高 32 位；若 flags 活跃须另外生成。 | [GSA-BLS]；[GS-ARM]；[QS] |
| S75 | `RORXQ $7, BX, AX` | D | `ROR $7, R1, R0` | 64 位寄存器源；源立即数先按低 6 位规范化；两端不修改 flags。内存源须先加载而升为 E。 | [GSA-RORX]；[GS-ARM]；[QS] |
| S76 | `RORXL $7, BX, AX` | D | `RORW $7, R1, R0` | 32 位结果清高 32 位；计数按低 5 位规范化；两端不修改 flags；内存源另加 4 字节读取。 | [GSA-RORX]；[GS-ARM]；[QS] |
| S77 | `MOVBEQ (BX), AX` | E | `MOVD (R1), R8`；`REV R8, R0` | 普通 8 字节读取后反转 8 字节顺序；目标寻址有效；不改 flags。不是仅对地址寄存器做 BSWAP。 | [GSA-MOVBE]；[GS-SYN]；[GS-ARM]；[QS] |
| S78 | `MOVBEQ AX, (BX)` | E | `REV R0, R8`；`MOVD R8, (R1)` | 反转临时值后写入 8 字节；保留源 AX；地址所依赖的寄存器不能被临时结果覆盖。 | [GSA-MOVBE]；[GS-SYN]；[GS-ARM]；[QS] |
| S79 | `MOVBEL (BX), AX`；`MOVBEL AX, (BX)` | E | 加载：`MOVWU (R1), R8`；`REVW R8, R0`；存储：`REVW R0, R8`；`MOVW R8, (R1)` | 只访问 4 字节；加载结果清高 32 位，存储不改变源寄存器；两端不改 flags。 | [GSA-MOVBE]；[GS-SYN]；[GS-ARM]；[QS] |
| S80 | `MOVBEW (BX), AX`；`MOVBEW AX, (BX)` | E | 加载：MOVHU 读入 R8，REV16W 交换其低 2 字节，再 `BFI $0, R8, $16, R0`；存储：`REV16W R0, R8`；`MOVH R8, (R1)` | 只访问 2 字节；加载必须保留 AX 高 48 位；存储不能改变源 AX。REVW 会交换 4 字节，不能直接代替 REV16W。 | [GSA-MOVBE]；[GS-BF]；[GS-ARM]；[QS] |
| S81 | `CBW` | E | `MOVB R0, R8`；`BFI $0, R8, $16, R0` | 将 AL 符号扩展到 AX 的低 16 位并保留高 48 位；不改 flags。不能把完整 R0 覆盖为 64 位符号扩展值。 | [GSA-EXT]；[GS-REG]；[GS-BF]；[QS] |
| S82 | `CWDE` | D | `SXTHW R0, R0` | AX 的低 16 位符号扩展到 32 位，随后清高 32 位；不改 flags。 | [GSA-EXT]；[GS-ARM]；[QS] |
| S83 | `CDQE` | D | `SXTW R0, R0` | AX 的低 32 位符号扩展到 64 位；不改 flags。 | [GSA-EXT]；[GS-ARM]；[QS] |
| S84 | `CWD` | E | `SBFX $15, R0, $1, R8`；`BFI $0, R8, $16, R3` | 将 AX 的第 15 位复制到 DX 的低 16 位，保留 DX 高 48 位及全部 AX；不改 flags。 | [GSA-EXT]；[GS-ARM]；[GS-BF]；[QS] |
| S85 | `CDQ` | D | `ASRW $31, R0, R3` | 将 AX 低 32 位的符号位复制到 DX 低 32 位，同时清 DX 高 32 位；AX 和 flags 不变。 | [GSA-EXT]；[GS-ARM]；[QS] |
| S86 | `CQO` | D | `ASR $63, R0, R3` | 将 AX 的符号位复制到整个 DX；AX 和 flags 不变。 | [GSA-EXT]；[GS-ARM]；[QS] |
| S87 | `CLC`；`STC` | E | 提取或物化当前逻辑 flags；只把 CF 写为 0 或 1，其余位原样保留；后续依 CF 极性约定恢复到 NZCV 或读取软件位 | 不能以任意 CMP/ADDS 代替而破坏 OF/ZF/SF/PF/AF；如果已有独立 CF 寄存器，可特化为单条常量写入，本行计完整状态处理路线。 | [GSA-FLAGS]；[QS] |
| S88 | `CMC` | E | 在逻辑 flags 表示中把 CF 与 1 异或，其余位保持；更新依赖 CF 的消费者 | 在减法状态中 ARM C=1−CF，在加法状态中可能 C=CF，均须跟踪当前约定；不能误翻转整个 NZCV。 | [GSA-FLAGS]；[QS] |
| S89 | `LAHF` | E | 取 SF/ZF/AF/PF/CF，构造 `(SF<<7)+(ZF<<6)+(AF<<4)+(PF<<2)+2+CF` 到 R8；`BFI $8, R8, $8, R0` | 只写 AH；位 1 固定为 1，位 3/5 为 0；AX 其余位与 flags 不变。AF/PF 必须已存在或可从源运算重建；源执行还须满足其 LAHF/SAHF CPU 能力前提。 | [GSA-FLAGS]；[GS-BF]；[QS] |
| S90 | `SAHF` | E | `UBFX $8, R0, $8, R8`；将其中位 0/2/4/6/7 分别写入逻辑 CF/PF/AF/ZF/SF | 保留 OF 及其他未受影响的 flags；AX 不变。不能把 AH 整体写到 NZCV；源 CPU 能力前提同 S89。 | [GSA-FLAGS]；[GS-BF]；[QS] |
| S91 | `IMUL3Q $7, BX, AX` | E | `MOVD $7, R8`；`MUL R8, R1, R0`；CF/OF 活跃时另外以符号高半与低半符号扩展的关系检测截断溢出 | Go 明确使用 IMUL3Q；任意立即数须按源编码的符号扩展规则处理；CF=OF=乘积不能以 64 位有符号数表示。其他源算术 flags 未定义。 | [GSA-IMUL3]；[GS-ARM]；[QS] |
| S92 | `IMUL3L $7, BX, AX` | E | 常量及 BX 低 32 位参与乘法，低 32 位写回并清高位；CF/OF 活跃时将两因子先符号扩展到 64 位，算完整乘积并检测是否等于其低 32 位的符号扩展 | 可用 MOVD 常量加 MULW 获取数据结果；不能把无符号 32×32 高半直接当作有符号溢出判定。 | [GSA-IMUL3]；[GS-ARM]；[QS] |
| S93 | `IMUL3W $7, BX, AX` | E | 将低 16 位源和立即数按有符号数扩展后相乘，以 `BFI $0, R8, $16, R0` 写低 16 位；需要时比较完整积与低 16 位的符号扩展以生成 CF/OF | 保留 AX 高 48 位；立即数按源编码解释；源内存形式先作 2 字节读取。 | [GSA-IMUL3]；[GS-BF]；[QS] |
| S94 | `SHLQ $7, DX, AX`；`SHLQ CL, DX, AX` | E | 本例常量数据路径：`LSL $7, R0, R8`；`LSR $57, R3, R9`；`ORR R9, R8, R0`；变量形式先规范计数并单独处理零 | 这是 SHLD 的 Go 形式：目标旧 AX 左移并从 DX 补入低位。计数取低 6 位；k=0 保留数据及 flags；k>0 时 CF=旧 AX 第 64−k 位，SF/ZF/PF 按结果，OF 仅 k=1 有定义，AF 未定义。必须在覆盖 AX 前取所需旧位。 | [GSA-SHIFTD]；[GS-ARM]；[QS] |
| S95 | `SHRQ $7, DX, AX`；`SHRQ CL, DX, AX` | E | 本例：`LSR $7, R0, R8`；`LSL $57, R3, R9`；`ORR R9, R8, R0`；变量形式先规范计数并处理零 | 对应 SHRD；k>0 时 CF=旧 AX 第 k−1 位，SF/ZF/PF 按结果；OF 仅 k=1 有定义。S94/S95 的 k=1 OF 均为旧/新目标符号位异或；不能把两源解释成普通单源移位。 | [GSA-SHIFTD]；[GS-ARM]；[QS] |
| S96 | `SHLL $7, DX, AX`；`SHRL $7, DX, AX`；对应 CL 计数形式 | E | 以 LSLW/LSRW 和 ORRW 拼接两个低 32 位值，互补计数为 32−k；结果清高 32 位；按 S94/S95 的 32 位版本维护 flags | 计数取低 5 位。有效计数 0 时仍须遵守 32 位目的的清高规则，同时保留旧 flags；不可执行互补计数为 32 的普通可变移位替代这个分支。 | [GSA-SHIFTD]；[GS-ARM]；[QS] |
| S97 | `SHLW $7, DX, AX`；`SHRW $7, DX, AX`；对应 CL 计数形式 | E | 截取两个低 16 位，按 16 位拼接公式计算，再 BFI 回写 AX 低 16 位；flags 按 w=16 处理 | 计数仍取低 5 位，不能先取模 16。此路线限定有效 k=0..16；k>16 时源结果未定义，本表不承诺重现特定 CPU/QEMU 的选择。保留 AX 高 48 位；k=0 保留 flags。 | [GSA-SHIFTD]；[GS-BF]；[QS] |
| S98 | 旧语法 `SHLL CX, R11:AX`；`SHLQ $7, AX:DX`；`SHRQ $7, AX:DX` | E | 先将冒号语法规范为 `SHLL CX, AX, R11`、`SHLQ $7, DX, AX`、`SHRQ $7, DX, AX`，再分别套用 S94–S97 | 冒号两侧必须交换位置才能得到三操作数顺序；这是输入语法归一化，不是新增机器指令。不得把 AX:DX 误判为 Go ARM64 寄存器对。 | [GSA-COLON]；[GSA-COLONEX]；[GSA-SHIFTD]；[QS] |
| S99 | `CMOVQEQ/CMOVQNE/CMOVQLT/CMOVQLE/CMOVQGT/CMOVQGE/CMOVQCS/CMOVQCC/CMOVQHI/CMOVQLS/CMOVQMI/CMOVQPL/CMOVQOS/CMOVQOC BX, AX` | D | 按 N14 表选择单条 CSEL；例如 `CMOVQCS BX, AX` 对应 `CSEL LO, R1, R0, R0` | 仅寄存器源；先证明已有 NZCV 符合 N14 的 flags 合同并且仍有效。CSEL 不修改 flags；其他 flags 来源需重新映射条件或升 E。斜杠列举的是 14 个真实助记符，非一条输入语句。 | [GSA-CMOV]；[GS-CSEL]；[GS-ARM]；[QS] |
| S100 | `CMOVLEQ/CMOVLNE/CMOVLLT/CMOVLLE/CMOVLGT/CMOVLGE/CMOVLCS/CMOVLCC/CMOVLHI/CMOVLLS/CMOVLMI/CMOVLPL/CMOVLOS/CMOVLOC BX, AX` | D | 按 N14 表选择 CSELW；例如 `CSELW EQ, R1, R0, R0` | 寄存器源；flags 合同同 S99。条件为真或假都清 AX 的高 32 位，CSELW 正好覆盖这一点；不能用只在真分支执行 MOVWU 的方式漏掉假分支清高。 | [GSA-CMOV]；[GS-CSEL]；[GSA-QCMOV]；[GSA-QSTORE]；[GSA-QWRITE]；[QS] |
| S101 | `CMOVWEQ/CMOVWNE/CMOVWLT/CMOVWLE/CMOVWGT/CMOVWGE/CMOVWCS/CMOVWCC/CMOVWHI/CMOVWLS/CMOVWMI/CMOVWPL/CMOVWOS/CMOVWOC BX, AX` | E | 按 N14 选择源/旧目的到 R8，例如 `CSEL EQ, R1, R0, R8`；再 `BFI $0, R8, $16, R0` | 寄存器源；保留 AX 高 48 位；两条非置标志语句保持 flags。已有 NZCV 必须满足对应条件，不要求 flags 生产指令与 CMOV 数据同宽。 | [GSA-CMOV]；[GS-CSEL]；[GS-BF]；[QS] |
| S102 | `CMOVQPS/CMOVQPC/CMOVLPS/CMOVLPC/CMOVWPS/CMOVWPC BX, AX` | E | 读取逻辑 PF；PS 取 PF=1、PC 取 PF=0；以布尔值进行条件选择，再按 Q 全写、L 清高、W BFI 部分写回 | ARM NZCV 没有 PF。可以由软件 PF 经临时 CMP 加 CSEL/CSELW 选择，但若原 flags 之后仍使用，必须保存/恢复或保持软件表示，不能把临时 CMP 当作新源 flags。 | [GSA-CMOV]；[GS-CSEL]；[QS] |
| S103 | Q 宽全部 16 条件的内存源，如 `CMOVQEQ (BX), AX`、`CMOVQPS (BX), AX` | E | 先 `MOVD (R1), R8`，再按 S99/S102 选择 R8 或旧 AX；必要时物化 PF | 覆盖 S99 的 14 名称及 CMOVQPS/CMOVQPC 的内存形式。即使条件为假仍先读取 8 字节；寻址计算和加载不能破坏条件所依赖的 flags。 | [GSA-CMOV]；[GSA-QCMOV]；[GSA-QSTORE]；[GSA-QWRITE]；[GS-SYN]；[QS] |
| S104 | L 宽全部 16 条件的内存源，如 `CMOVLEQ (BX), AX`、`CMOVLPC (BX), AX` | E | 先 `MOVWU (R1), R8`，再按条件用 CSELW 等选择并清目标高 32 位 | 条件为假也读取 4 字节并清目的高 32 位；PS/PC 使用逻辑 PF；两种效果均不能被“条件不成立就跳过整条”抹掉。 | [GSA-CMOV]；[GSA-QCMOV]；[GSA-QSTORE]；[GSA-QWRITE]；[GS-SYN]；[QS] |
| S105 | W 宽全部 16 条件的内存源，如 `CMOVWEQ (BX), AX`、`CMOVWPS (BX), AX` | E | 先 MOVHU 读取 2 字节，按条件选出低 16 位，再 BFI 回写 | 条件为假也读取；AX 高 48 位保持；PS/PC 另读 PF，其他条件按 N14 或相应 flags 来源重映射。 | [GSA-CMOV]；[GS-SYN]；[GS-BF]；[QS] |
| S106 | `SETEQ/SETNE/SETLT/SETLE/SETGT/SETGE/SETCS/SETCC/SETHI/SETLS/SETMI/SETPL/SETOS/SETOC AL` | E | 按 N14 用 CSET 生成 0/1 到 R8，再 `BFI $0, R8, $8, R0`；如 `SETCS AL` 使用 `CSET LO, R8` | 已有 NZCV 必须满足所选条件；只写低字节，其他寄存器位和源 flags 保持。所有 SETcc 都是字节结果，没有 SETL/SETQ。 | [GSA-SET]；[GS-CSEL]；[GS-BF]；[QS] |
| S107 | `SETPS AL`；`SETPC AL` | E | 取 PF 或 1−PF 的 0/1 值到 R8，再 `BFI $0, R8, $8, R0` | 必须已保存 PF 或能从其生产指令重建；不能以 ARM 条件 PL/MI 替代奇偶条件；保持源 flags。 | [GSA-SET]；[GS-BF]；[QS] |
| S108 | 全部 16 种 SETcc 的内存目的，如 `SETEQ (BX)`、`SETPC (BX)` | E | 按 S106/S107 得到 0/1 到 R8，再 `MOVB R8, (R1)` | 覆盖 S106 的 14 名称及 SETPS/SETPC 的内存形式；无论条件真/假都写入 1 字节（分别为 1/0）；保留源 flags，不可变成只在真条件下存储。 | [GSA-SET]；[GS-SYN]；[QS] |
| S109 | 全部 16 种 SETcc 的高字节目的，如 `SETEQ AH`、`SETPS AH` | E | 先按对应条件生成 R8=0/1，再 `BFI $8, R8, $8, R0` | 只覆盖源编码确实可用的 AH/BH/CH/DH；不能与要求 REX 的编码组合混用。不能把整个 AX 当作 SET 的目的；其他 flags 和寄存器位保持。 | [GSA-SET]；[GS-BF]；[GS-AMD]；[QS] |
| S110 | `ADCL BX, AX` | D | `ADCW R1, R0, R0` | 已证明输入 ARM C=x86 CF；本次产生的所有算术 flags 均不再使用；低 32 位加法且清高 32 位。若输出 flags 活跃，采用 S111 的算术 flags 路线并把 w 设为 32。 | [GSA-NARROW]；[GS-ARM]；[QS] |
| S111 | `ADCB BL, AL`；`ADCW BX, AX` | E | 提取低 8/16 位并读取旧 CF；计算 a+b+CF；按 w 位生成所需 flags；BFI 插回结果低位 | 不能用 ADCW 的 32 位 NZCV 冒充 8/16 位 flags。必须保留目标其他位，且输入 CF 无论输出 flags 是否失活都必须读取。 | [GSA-NARROW]；[GS-BF]；[QS] |
| S112 | `SBBL BX, AX` | D | `SBCW R1, R0, R0` | 已证明输入 ARM C=1−x86 CF；本次产生的所有算术 flags 均不再使用；32 位结果清高。输出 flags 活跃则按 S113 的 w=32 规则展开。 | [GSA-NARROW]；[GS-ARM]；[QS] |
| S113 | `SBBB BL, AL`；`SBBW BX, AX` | E | 提取低 8/16 位及旧 CF；计算 a−b−CF，按 w 位生成所需 flags；BFI 插回 | 源 CF 是借位；不能忽略输入状态或把 b+CF 在 w 位提前截断后再判断借位。目标高位保持。 | [GSA-NARROW]；[GS-BF]；[QS] |
| S114 | `INCL AX`；`DECL AX` | D | 分别 `ADDW $1, R0, R0`；`SUBW $1, R0, R0` | 源实际更新的 OF/SF/ZF/AF/PF 均不再使用；旧 CF 保留，目标非置标志指令也保持 NZCV；数据结果清高 32 位。 | [GSA-NARROW]；[GS-ARM]；[QS] |
| S115 | `INCB AL`；`INCW AX`；`DECB AL`；`DECW AX` | E | 提取低 8/16 位后加/减 1，以 BFI 写回；需要时按实际位宽算 OF/SF/ZF/AF/PF，同时保存旧 CF | 目的高位保持；不能因使用 ADDS/SUBS 而改变源本应保留的 CF。INCL/DECL 的活跃输出 flags 情形也使用该流程，但以 32 位写回清高。 | [GSA-NARROW]；[GS-BF]；[QS] |
| S116 | `NEGL AX` | D | `NEGW R0, R0` | 32 位取负并清高 32 位；本次产生的所有算术 flags 均不再使用。源 NEGL 与目标 NEGW 后缀不同。 | [GSA-NARROW]；[GS-REG]；[QS] |
| S117 | `NEGB AL`；`NEGW AX` | E | 取低 8/16 位算 0−a；BFI 插回；需要时按该位宽减法生成 flags，其中 CF=(a≠0)，OF=(a 为该位宽最小负数) | 保留高位；NEGL 的输出 flags 活跃时可使用相同算术方法并清高 32 位。不能把目标 NEGW 理解为 16 位写回。 | [GSA-NARROW]；[GS-BF]；[QS] |
| S118 | `NOTL AX` | D | `MVNW R0, R0` | 仅低 32 位取反，随后清高 32 位；源和目标均不修改 flags。 | [GSA-NARROW]；[GS-ARM]；[QS] |
| S119 | `NOTB AL`；`NOTW AX` | D | 分别 `EOR $255, R0, R0`；`EOR $65535, R0, R0` | 仅翻转低 8/16 位而保留其余位；两常量为目标合法逻辑立即数；目标不修改 flags。内存目的须另加读写，不能直接套 D。 | [GSA-NARROW]；[GS-ARM]；[QS] |
| S120 | `TESTL BX, AX` | D | `TSTW R1, R0` | 只消费本次 ZF/SF 和已知为零的 CF/OF；PF 不活跃，AF 未定义。这里 C=CF=0，与比较后的 C=1−CF 合同不同；无数据目的写回。 | [GSA-NARROW]；[GS-ARM]；[QS] |
| S121 | `TESTB BL, AL`；`TESTW BX, AX` | E | 对低 8/16 位作 AND；由结果位 7/15 生成 SF、零测试生成 ZF，CF/OF 写 0；若需要 PF，按低 8 位偶校验生成 | 不写数据目的；不能直接 TSTW 后把 N 当作 8/16 位 SF。可把截断结果左对齐后 TSTW 得 N/Z，再从未移位结果生成 PF。 | [GSA-NARROW]；[GS-ARM]；[QS] |
| S122 | `CMPB AL, BL`；`CMPW AX, BX` | E | B 形式先 `LSLW $24, R0, R8`、`LSLW $24, R1, R9`，再 `CMPW R9, R8`；W 形式改为左移 16；PF/AF 活跃时另由未左对齐的减法计算 | 这使 N/Z/V 与 8/16 位比较一致，C=1−源 CF；源 Go CMP 仍是第一减第二。只做零扩展后 CMPW 会丢失窄有符号溢出/符号位语义；没有目的写回。 | [GSA-NARROW]；[GS-CMP]；[GS-ARM]；[QS] |
| S123 | `BSFL BX, AX`；`BSFW BX, AX` | E | L 非零数据路径为 `RBITW R1, R8`；`CLZW R8, R0`；W 先 MOVHU 规范输入，再扫描并 BFI 回写低 16 位 | 按实际位宽判断输入是否为零并生成 ZF；零输入目标未定义，必须明确源未定义状态的处理约定。L 写回清高，W 保留高位。 | [GSA-COUNT]；[GS-ARM]；[GS-BF]；[QS] |
| S124 | `BSRL BX, AX`；`BSRW BX, AX` | E | L 非零路径：`CLZW R1, R8`；`EOR $31, R8, R0`；W 先 MOVHU 截取输入，以 31−CLZW 得到索引后 BFI 写回 | W 的索引范围为 0..15；不能把 64 位 CLZ 的结果直接套用。按输入零否生成 ZF，零输入目标约定同 S123。 | [GSA-COUNT]；[GS-ARM]；[GS-BF]；[QS] |
| S125 | `TZCNTL BX, AX` | E | `RBITW R1, R8`；`CLZW R8, R0`；需要时另生成 CF=(低 32 位输入=0)、ZF=(结果=0) | 输入零返回 32；结果清高 32 位；源 CPU 语义须确认为 TZCNT。不能误以输入零设置 ZF。 | [GSA-COUNT]；[GS-ARM]；[QS] |
| S126 | `TZCNTW BX, AX` | E | MOVHU 截取输入；在临时值位 16 设置哨兵 1，再 RBITW、CLZW 得 0..16；BFI 写目标低 16 位；活跃 CF/ZF 独立计算 | 哨兵保证输入低 16 位为零时返回 16，而不是 CLZW 的 32；CF 判断原始低 16 位，ZF 判断计数结果；保留目标高位。 | [GSA-COUNT]；[GS-ARM]；[GS-BF]；[QS] |
| S127 | `LZCNTL BX, AX` | D | `CLZW R1, R0` | 只看低 32 位，零输入返回 32且清目标高 32 位；源 CF/ZF 不再使用；源 CPU 语义确认为 LZCNT。 | [GSA-COUNT]；[GS-ARM]；[QS] |
| S128 | `LZCNTW BX, AX` | E | `MOVHU R1, R8`；`CLZW R8, R8`；`SUB $16, R8, R8`；`BFI $0, R8, $16, R0`；按需补 CF/ZF | 结果为 0..16，零输入返回 16；CF=(低 16 位输入=0)，ZF=(结果=0)；目标高 48 位保持。 | [GSA-COUNT]；[GS-ARM]；[GS-BF]；[QS] |
| S129 | `POPCNTL BX, AX`；`POPCNTW BX, AX` | E | 先 MOVWU/MOVHU 规范输入，按 S53 的位计数路线计算；L 清高写回，W 通过 BFI 写低 16 位；按需生成源 flags | ZF 判断规范后的源输入是否为零；CF/OF/SF/AF/PF 清零。不能对包含目标位宽以外脏高位的 64 位值直接计数。 | [GSA-COUNT]；[GS-ARM]；[GS-BF]；[QS] |
| S130 | `ANDNL AX, BX, DX` | D | `BICW R1, R0, R3` | 第二源 BX 逐位取反，再与 AX 低 32 位相与，结果清高；本次产生的 flags 均不再使用。活跃 flags 时另算 SF/ZF，清 CF/OF；AF/PF 未定义。 | [GSA-BMIL]；[GS-ARM]；[QS] |
| S131 | `SHLXL CX, AX, DX`；`SHRXL CX, AX, DX`；`SARXL CX, AX, DX` | D | 分别 `LSLW R2, R0, R3`；`LSRW R2, R0, R3`；`ASRW R2, R0, R3` | Go 次序为计数、数据、目标；计数取低 5 位；结果清高 32 位；源和目标均不改变 flags。 | [GSA-BMIL]；[GS-ARM]；[QS] |
| S132 | `BEXTRL CX, AX, DX` | E | 从 CX 低字节取起点、次低字节取长度；起点≥32 则结果为零，否则截取不超出 32 位的位域；MOVWU 清高写回 | 动态起点/长度不能直接套立即数 UBFX；需要时 ZF 按结果设置，CF/OF 清零，AF/SF/PF 未定义。须单独处理长度零与跨边界情况。 | [GSA-BMIL]；[GS-BF]；[QS] |
| S133 | `BZHIL CX, AX, DX` | E | 从 CX 低 8 位取索引；小于 32 时保留低索引位，否则保留 AX 低 32 位；清目标高 32 位 | CF=(索引≥32)，ZF/SF 来自 32 位结果，OF=0，AF/PF 未定义；不能把索引先模 32。索引零结果为零。 | [GSA-BMIL]；[QS] |
| S134 | `PEXTL BX, AX, DX`；`PDEPL BX, AX, DX` | U | 本表尚无任意 32 位掩码的通用安全展开，沿用 S60 的限制 | 第一操作数为掩码、第二为数据；需补有证明的提取/散布循环或常量掩码特化，并验证输入快照、别名、清高 32 位与 flags 保持。不是把现有 Q 形式截短就自动得到规则。 | [GSA-PEXT]；[QS] |
| S135 | `LEAL 16(BX), AX` | D | `ADDW $16, R1, R0` | 普通基址加位移后取低 32 位并清高；不改 flags；不包含符号重定位或特殊地址空间。复杂基址/索引形式先按源有效地址规则计算再截断，通常 E。 | [GSA-LEA]；[GS-ARM]；[QS] |
| S136 | `LEAW 16(BX), AX` | E | `ADD $16, R1, R8`；`BFI $0, R8, $16, R0` | 取计算地址低 16 位写 AX，保留高 48 位；不访问内存且不改 flags；源寻址必须在 64 位模式中合法。 | [GSA-LEA]；[GS-BF]；[QS] |
| S137 | `SUBB BL, AL`；`SUBW BX, AX` | E | 计算规范低 8/16 位的 a−b，BFI 回写；若 flags 活跃，按本节 w 位算术规则生成并保留必要旧输入 | 目的高位保持；源 SUBW 是 16 位，目标 SUBW 是 32 位，不能机械改名；flags 失活可省去 flags 生成步骤。 | [GS-AMD]；[GS-BF]；[QS] |
| S138 | `ANDB BL, AL`；`ANDW BX, AX`；`ORB BL, AL`；`ORW BX, AX`；`XORB BL, AL`；`XORW BX, AX` | E | 截取低 8/16 位计算 AND/ORR/EOR，再 BFI 写回；活跃 SF/ZF/PF 按实际位宽生成，CF/OF 清零 | 源高位保持；AF 未定义。不能直接全寄存器 AND 破坏目标高位，也不能把 ARM 32 位 N 当成窄 SF。 | [GS-AMD]；[GS-ARM]；[GS-BF]；[QS] |
| S139 | `SHRL $3, AX`；`SARL $3, AX`；对应 CL 计数形式 | D | 常量分别 `LSRW $3, R0, R0`、`ASRW $3, R0, R0`；变量把计数位置换为 R2 | 计数取低 5 位；本次实际生成的 flags 不再使用，零计数保留旧 flags；结果清高 32 位；不覆盖三操作数双精度移位。 | [GS-BIT]；[GS-ARM]；[QS] |
| S140 | `ROLL $3, AX`；`RORL $3, AX` | D | 分别 `RORW $29, R0, R0`；`RORW $3, R0, R0` | 计数规范为低 5 位；本次实际改变的 CF/OF 不再使用，其他 flags 保持；数据结果清高 32 位。变量 ROLL 还需将计数取负或互补，应升 E。 | [GS-BIT]；[GS-ARM]；[QS] |
| S141 | `SHRB CL, AL`；`SHRW CL, AX`；`SARB CL, AL`；`SARW CL, AX` | E | 提取低 8/16 位，SAR 先符号扩展；计数按低 5 位；逻辑右移超位宽得到零，算术右移得到符号填充，再 BFI 写回 | 计数零保留 flags；非零按源定义生成最后移出位 CF、SF/ZF/PF，OF 只在规定计数有定义，AF 未定义。不得把计数先模 8/16；超位宽时未定义的源 flags 不承诺固定值。 | [GS-BIT]；[GS-ARM]；[GS-BF]；[QS] |
| S142 | `ROLB $3, AL`；`ROLW $3, AX`；`RORB $3, AL`；`RORW $3, AX`；对应 CL 计数形式 | E | 取低 8/16 位，依方向用两次移位/ORR 在该位宽内旋转并 BFI 写回；按源掩码后的计数及旋转余数分别处理 flags | 旋转数据计数需要模 8/16，但不能只保存余数：掩码后非零、旋转余数为零时仍可能更新 CF；OF 只对规定计数有定义。保留源不修改的 SF/ZF/PF/AF，不能套一般移位 flags。 | [GS-BIT]；[GS-ARM]；[GS-BF]；[QS] |
| S143 | `RCLB/RCLW/RCLL`；`RCRB/RCRW/RCRL` 的立即数或 CL 形式 | U | 本表未建立各宽度携带 CF 的完整旋转规则，沿用 S48 的未支持边界 | 需区分 8/16 位含 CF 的 9/17 位循环与 32 位计数掩码，并处理 CF/OF、零计数以及 B/W 部分写、L 清高。解锁需证明每个宽度的数据/flags 状态机，不能照搬 ROL/ROR。 | [GS-BIT]；[QS] |
| S144 | 非原子普通内存源：如 `ADCQ (BX), AX`、`SBBL (BX), AX`、`IMULQ (BX), AX`、`TESTW (BX), AX`、`CMPB AL, (BX)` | E | 按源操作数位置和实际宽度用 MOVD/MOVWU/MOVHU/MOVBU 先读取临时值，再执行相应寄存器规则；CMP 保持源第一操作数减第二操作数 | 这条只统一普通内存源的读取步骤，不改变各 opcode 的 flags、隐含操作数或写回规则。地址必须在破坏基址之前求得；不包含 MMIO、原子、条件访存或精确异常重启。 | [GS-AMD]；[GS-SYN]；[GS-CMP]；[QS] |
| S145 | 非 LOCK 普通内存目的：如 `ADCB AL, (BX)`、`ADCW AX, (BX)`、`SBBL AX, (BX)`、`ADDL $1, (BX)`、`INCL (BX)`、`INCQ (BX)`、`NEGW (BX)`、`NOTB (BX)` | E | 先以精确位宽读取旧值，计算对应 opcode 的结果及所需 flags，再以 MOVB/MOVH/MOVW/MOVD 只写该位宽 | 这是普通读改写路线；不得依赖隐含原子性或 x86 的共享内存顺序。必须把地址与源快照在覆盖寄存器前保存，不能扩大读取/写入宽度；LOCK 及内存 XCHG 仍走原子章节。 | [GS-AMD]；[GS-SYN]；[QS] |

### 标量补充证据

新增语法来源仍固定 Go 1.26.10 的提交 `4e8c85f5319d999bfd7617fdc191631e5634e3c5`。以下索引列明已只读核对的官方编码/解析来源；沿用的 GS-*、QS 见前文。所有例子均未执行汇编、构建或语义差分测试。

- **GSA-ADX**：`amd64enc.s` 87–102 的 ADCXL/Q、231–246 的 ADOXL/Q；独立 CF/OF 语义参照原 QEMU 文档 ADCX/ADOX 行。
- **GSA-MULX**：`amd64enc.s` 2914–2929，Go 三操作数次序由 VEX 编码与 QEMU 的低/高结果位置交叉核对。
- **GSA-BLS**：`amd64enc.s` 471–494，BLSI/BLSMSK/BLSR 的 L/Q 形式。
- **GSA-RORX**：`amd64enc.s` 5023–5038，立即数、源、目标顺序。
- **GSA-MOVBE**：`amd64enc.s` 2498–2521，W/L/Q 的双向内存形式。
- **GSA-EXT**：`amd64enc.s` 766–768、1332、1557–1558，CBW/CDQ/CDQE/CQO/CWD/CWDE。
- **GSA-FLAGS**：`amd64enc.s` 770、778、2126、5088、5603，CLC/CMC/LAHF/SAHF/STC。
- **GSA-IMUL3**：`amd64enc.s` 1955–1970、1979–1994、2003–2018，IMUL3W/L/Q。
- **GSA-SHIFTD**：`amd64enc.s` 5352–5399、5464–5511，SHL/SHR W/L/Q 的三操作数双精度移位。
- **GSA-COLON / GSA-COLONEX**：`parse.go` 240–267 的冒号操作数交换规则及 `amd64.s` 96 行官方编码样例。
- **GSA-CMOV**：`amd64enc.s` 779–1162，共 3 种宽度×16 条件的 48 个 CMOV 名称，每种均有寄存器/内存源编码。
- **GSA-SET**：`amd64enc.s` 5237–5300，16 种 SET 条件的字节寄存器/内存目的编码；高字节寄存器及 REX 限制按 x86 字节寄存器编码规则处理。
- **GSA-NARROW**：`amd64enc.s` 的 ADCB/W/L（7–9 起）、CMPB/W（1163–1164 起）、DEC（1559 起）、INC（2025 起）、NEG（2931 起）、NOT（2955 起）、SBB（5153 起）、TEST（5743 起）。
- **GSA-COUNT**：`amd64enc.s` 的 BSFW/L（543/551）、BSRW/L（567/575）、LZCNTW/L（2254/2262）、POPCNTW/L（4148/4156）、TZCNTW/L（5795/5803）。
- **GSA-BMIL**：`amd64enc.s` 的 ANDNL（375）、BEXTRL（423）、BZHIL（739）、SARXL（5137）、SHLXL（5400）、SHRXL（5512）。
- **GSA-PEXT**：`amd64enc.s` 3556–3563、3572–3579 的 PDEPL/PEXTL。
- **GSA-LEA**：`amd64enc.s` 2157–2164 的 LEAW/LEAL。
- **GSA-QMULX**：QEMU 固定快照 `emit.c.inc` 2861 起，将低半先写 VEX.vvvv、再经通用写回提交高半；用于确认隐含输入和结果别名提交顺序。
- **GSA-QCMOV / GSA-QSTORE / GSA-QWRITE**：QEMU 同一快照中 `emit.c.inc` 1660 的 `gen_CMOVcc`、`decode-new.c.inc` 3719 的通用写回及 `translate.c` 436 的 `gen_op_deposit_reg_v` 联读：即使条件为假，MO_32 写回仍零扩展；内存源在条件选择之前取得。这里引用的是传统 CMOV，不包含 APX CFCMOV 的条件访存语义。

[GSA-ADX]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L87
[GSA-MULX]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2914
[GSA-BLS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L471
[GSA-RORX]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L5023
[GSA-MOVBE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2498
[GSA-EXT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L766
[GSA-FLAGS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L770
[GSA-IMUL3]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1955
[GSA-SHIFTD]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L5352
[GSA-COLON]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/parse.go#L240
[GSA-CMOV]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L779
[GSA-SET]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L5237
[GSA-NARROW]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L7
[GSA-COUNT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L543
[GSA-BMIL]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L375
[GSA-PEXT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L3556
[GSA-LEA]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2157
[GSA-QMULX]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/tcg/emit.c.inc#L2861
[GSA-QWRITE]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/tcg/translate.c#L436

[GSA-COLONEX]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64.s#L96
[GSA-QCMOV]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/tcg/emit.c.inc#L1660
[GSA-QSTORE]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/tcg/decode-new.c.inc#L3719

### 标量证据索引

以下 Go 来源固定为 **Go 1.26.10**。已只读核对本机同版本源码与编码样例；表内候选组合没有运行汇编器、链接器或执行测试。编码样例证明助记符与操作数形态，语义归纳仍需同时阅读 QEMU 前端与 flags 说明；表格不是完整的等价性证明。

- **QS**：[既有 QEMU 映射文档](plan9-corpus-integration.md#missing-qemu)的“标量整数与条件运算：65 条指令/形式索引”“标志位不能当作同名寄存器直接对应”及其中固定版本的 QEMU 源码链接。
- **GS-SYN**：[Go ARM64 汇编语法说明 `doc.go`](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/doc.go#L10)，说明目的在后、`MOVB/MOVBU/MOVH/MOVHU/MOVW/MOVWU/MOVD` 及移位记法；另参见 [Go 汇编总说明](https://go.dev/doc/asm)。
- **GS-AMD**：[AMD64 官方编码样例全集 `amd64enc.s`](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s)，用于查所列源助记符与 Go 操作数次序。
- **GS-MOV**：[AMD64 MOV/扩展编码样例](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2346)，尤其 2746–2785 的符号扩展、2826–2857 的零扩展；地址计算及普通 MOV 可在同文件按助记符查找。
- **GS-ALU**：[AMD64 算术及条件编码样例](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L795)，包含 CMOV；1164–1235 的 CMP 编码用于核对其“第一操作数减第二操作数”的 Go 顺序；其他算术可在同文件查找。
- **GS-BIT**：[AMD64 位操作编码样例](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L559)，BSF/BSR/BSWAP 位于 559–594，LZCNT 位于 2270–2277，POPCNT 位于 4164–4171，TZCNT 位于 5811–5818；移位、旋转和 BT 家族见同文件。
- **GS-BMI**：[AMD64 BMI 编码样例](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L383)，ANDNQ 位于 383–390，BEXTRQ 位于 431–438，BZHIQ 位于 747–754，PDEPQ/PEXTQ 位于 3564–3587，SARXQ/SHLXQ/SHRXQ 位于 5145–5152、5408–5415、5520–5527。
- **GS-MULDIV**：[AMD64 乘除编码样例](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1583)，DIVQ 位于 1583–1586，IDIVQ 位于 1923–1926，IMULQ 单操作数与双操作数形式分别位于 1939–1942、1995–2002；MULQ 见同文件。
- **GS-ARM**：[ARM64 官方编码样例 `arm64enc.s`](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s)，包含 ADC/ADCS/SBC/SBCS、逻辑、移位、CLZ/RBIT/REV、MUL/SMULH/UMULH 与窄内存读写；394/396 行给出 SXTBW/SXTHW；另参见 [常量与寻址样例 `arm64.s`](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L28)。
- **GS-REG**：[ARM64 汇编器寄存器形式表 `asm7.go`](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/asm7.go#L404)，404–406 明列 MOVB/MOVBU、MOVH/MOVHU、MOVW/MOVWU 的寄存器形式；同文件 304–305 明列 NEG。
- **GS-CMP**：[ARM64 CMP 样例](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L84)，与 AMD64 CMP 编码合读验证 `CMPQ AX,BX → CMP R1,R0`，避免把两种 Go 架构的比较操作数顺序混为一谈。
- **GS-CSEL**：[ARM64 CSET/CSEL 样例](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L725)，条件在首、目的在末。
- **GS-BF**：[ARM64 BFI/UBFIZ 样例](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L1096)，并参见 [`arm64enc.s` 的 UBFX](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s#L412)，证明 `BFI $lsb, Rsrc, $width, Rdst` / `UBFX $lsb, Rsrc, $width, Rdst` 的 Go 操作数顺序。

[QS]: plan9-corpus-integration.md#missing-qemu
[GS-SYN]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/doc.go#L10
[GS-AMD]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s
[GS-MOV]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2346
[GS-ALU]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L795
[GS-BIT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L559
[GS-BMI]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L383
[GS-MULDIV]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1583
[GS-ARM]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s
[GS-REG]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/asm7.go#L404
[GS-CMP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L84
[GS-CSEL]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L725
[GS-BF]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L1096

<a id="simd"></a>

## SIMD、浮点与密码学映射（125 项）

下表保留原基线分类。针对鲲鹏支持 SVE 的目标型号，另按[57组向量路线](#kunpeng-vector-routes)选择 SVE2、SVE 或 NEON；CSV 的追加字段保存每条 V 记录的分路线类别，不能只读原 `category` 判断 SVE 适用性。

本节以 Go 1.26.10 的汇编器源码和汇编测试确认拼写，以[已有 QEMU 映射文档]、[GV-Q]确认 x86 语义边界，再推导适合独立源代码转换工具的候选规则。它不表示 QEMU 本身输出这些 Go 汇编。表中 **D/E/U 是本表规则的完备程度，与现有转换工具是否已实现分开**；U 表示尚未给出安全通用规则，并非 ARM64 无法实现。

以下例子以 `X0 → V0`、`X1 → V1` 表示已经完成的寄存器分配，`V30/V31` 是已经保留且不与输入重叠的临时寄存器；这不是实际工具可以直接采用的全局寄存器分配方案。`(AX) → (R0)` 表示有效地址已经计算完毕。D 行默认普通有效内存、源指令所需对齐已经证明、主文档的 ABI 和 flags 约束已满足。地址计算、内存源加载、保存临时寄存器等附加工作会使具体实例成为 E。

**涉及 legacy XMM 写回的 D 行均有共同前提：**按各行指定范围维护完整的 128 位 XMM 状态，部分写回保留未写元素；原有更高向量状态存放在独立位置并保持不变；没有 MMX/x87 别名状态。VEX/EVEX 形式不能仅因助记符多了 `V` 就沿用 D：还要处理高位清零、三操作数、标量合并或掩码规则。对每个 128 位分片使用独立 ARM V 寄存器，是一种表示方案，不保证寄存器数量足够。[GV-Q]

Go 的旧式整数助记符存在历史拼写：`PADDL`、`PSUBL`、`PCMPEQL`、`PCMPGTL` 的 `L` 对应 32 位元素；`PSLLL/PSRLL/PSRAL` 同理。`PADDD` 是汇编器明确接受的别名；`PSLLO/PSRLO` 的别名是 `PSLLDQ/PSRLDQ`。表中使用已核实的 Go 拼写，不能由这些例子推断所有 Intel 名称都是 Go 别名。[GV-XN]、[GV-XA]

| 编号 | Go amd64 形式 | 类别 | Go arm64 形式或展开 | 成立条件/不支持原因 | 证据 |
| --- | --- | --- | --- | --- | --- |
| V01 | `MOVOU X1, X0`；`MOVUPS/MOVO/MOVAPS` 的 XMM→XMM 形式 | D | `VMOV V1.B16, V0.B16`。 | 纯 128 位位模式复制；整数/浮点名称不改变复制语义；legacy 高位保留见共同前提。 其他局部搬运/插取及 PD 形式见 V54–V60、V64–V65、V70–V71。 | [GV-XENC]、[GV-ATMOVE]、[GV-Q] |
| V02 | `MOVOU (AX), X0`；`MOVUPS`；满足对齐条件的 `MOVO/MOVAPS` 加载 | D | `VLD1 (R0), [V0.B16]`。 | 恰好读取 16 字节。`MOVO/MOVAPS` 的地址须已证明符合 x86 对齐要求；否则检查和异常适配另展开，不能把对齐故障静默消除。 | [GV-XENC]、[GV-ATMEM]、[GV-Q] |
| V03 | `MOVOU X0, (AX)`；相同条件下的 `MOVUPS/MOVO/MOVAPS` 存储 | D | `VST1 [V0.B16], (R0)`。 | 恰好写入 16 字节，不更新向量寄存器；有效地址和对齐同 V02。这里不承诺额外的原子性或非临时存储语义。 | [GV-XENC]、[GV-ATMEM]、[GV-Q] |
| V04 | `VMOVDQU X1, X0`、`VMOVDQU Y1, Y0`；相应 `VMOVUPS/VMOVDQA` | E | XMM：一条 `VMOV` 后处理较高状态清零；YMM：复制两个 128 位分片；内存形式分片 `VLD1/VST1`。 | VEX 写回与 legacy 不同；`VMOVDQA` 还须证明对齐。若高位已经为零且经数据流证明不可观察，可以消去额外清零；不能默认如此。完整 ZMM 状态见 V37。 | [GV-XENC]、[GV-ATMOVE]、[GV-Q] |
| V05 | `MOVSS X1, X0`、`MOVSD X1, X0` 及相应内存/VEX 形式 | E | 寄存器 legacy 可用 `VMOV V1.S[0], V0.S[0]` / `VMOV V1.D[0], V0.D[0]`；按具体内存/VEX 形式补元素合并与清零。 | 单列族为 E，因为寄存器源和内存源的 XMM 高元素行为不同；VEX 标量形式还有合并源。不得一律替换为会清高位的标量 `FMOVS/FMOVD`。 | [GV-XENC]、[GV-ATMOVE]、[GV-Q] |
| V06 | `MOVQ AX, X0`、`MOVQ X0, AX`、`MOVQ X1, X0`；`VMOVQ` | E | XMM→GPR 的限定形式可直接 `VMOV V0.D[0], R0`；写 XMM 时先清 128 位，再插入低 64 位；VEX 再处理高状态。 | 写 XMM 的 `MOVQ` 会清 XMM 的高 64 位，不等于保留该部分的 `MOVSD X1, X0`。GPR 的 32/64 位形式、内存宽度须分别解码。 | [GV-XENC]、[GV-ATMOVE]、[GV-LOCAL-L]、[GV-Q] |
| V07 | `PXOR X1, X0`、`XORPS X1, X0`、`XORPD X1, X0` | D | `VEOR V1.B16, V0.B16, V0.B16`。 | 相同位模式异或；不触发浮点计算或修改 x86 算术 flags。只有本行 legacy 形式满足共同高位前提。 | [GV-XN]、[GV-ATV]、[GV-Q] |
| V08 | `PAND X1, X0`、`POR X1, X0`；相应 `ANDPS/ANDPD/ORPS/ORPD` | D | 分别 `VAND V1.B16, V0.B16, V0.B16`、`VORR V1.B16, V0.B16, V0.B16`。 | 位逻辑而非浮点运算；保持 x86 flags。 | [GV-XN]、[GV-ATV]、[GV-Q] |
| V09 | `PANDN X1, X0`；`ANDNPS/ANDNPD` | E | 构造全 1 临时向量；`VEOR` 取反旧 `V0`；`VAND` 与 `V1` 相与。 | 结果是 `(~旧X0) & X1`，必须保留源次序。Go 1.26.10 的命名向量指令表没有可直接照写的 `VBIC`，本表不虚构该拼写。 | [GV-XN]、[GV-AN]、[GV-ATV]、[GV-Q] |
| V10 | `PADDB/PADDW/PADDL/PADDQ X1, X0`；`PSUBB/PSUBW/PSUBL/PSUBQ X1, X0` | D | 32 位元素示例：`VADD V1.S4, V0.S4, V0.S4` / `VSUB V1.S4, V0.S4, V0.S4`；其他元素宽度对应 `.B16/.H8/.D2`。 | 逐元素模加减、不饱和、不写 x86 flags；所有操作数使用同一种排列。 | [GV-XN]、[GV-XA]、[GV-ATV]、[GV-Q] |
| V11 | `VPADDD Y1, Y0, Y2`、`VPADDQ/VPSUBQ/VPXOR/VPAND/VPOR` 等逐元素 VEX 运算 | E | YMM 用两个 128 位分片分别套用对应 `VADD/VSUB/VEOR/VAND/VORR`；源与目的可能重叠时保留尚未读取的分片。 | 只适用于分片相互独立的运算。VEX.128 的额外高位清零不可漏；跨 lane 排列见 V24。512 位的相同思路也需先逐编码解决 V37 的状态规则。 | [GV-XENC]、[GV-ATV]、[GV-LOCAL-V]、[GV-Q] |
| V12 | `PMINUB/PMINUW/PMINUD X1, X0`；`PMAXUB/PMAXUW/PMAXUD` | D | byte 示例：VUMIN V1.B16, V0.B16, V0.B16 / VUMAX V1.B16, V0.B16, V0.B16；word/dword 对应 .H8/.S4。 D 只适用于实际项目汇编器接受相应指令及元素形式时。未支持时按 E 展开：先保存双方的待用元素，再以 VMOV 提取零扩展值、CMP 第二源, 第一源、CSEL LO（min）或 HI（max）选择第一/第二源，并按原元素位宽写回。 | 无符号最小/最大，且仅 legacy XMM 寄存器形式；不能用这些指令处理 signed 版本。 以项目实际汇编器逐项探测 VUMIN/VUMAX 所需的 .B16/.H8/.S4 形式，按探测结果选择原生指令或等价展开。不修改项目 Go 版本；旧工具链采用上述组合或其已支持的同义实现。CSEL 方案的 CMP 会修改 NZCV，必须证明原 x86 flags 已死或单独保留逻辑 flags；不能破坏源/目的别名。 | [GV-XN]、[GV-ATMIN]、[GV-Q] |
| V13 | `PCMPGTB/PCMPGTW/PCMPGTL/PCMPGTQ`；`PMINSB/PMINSW/PMINSD/PMAXSB/PMAXSW/PMAXSD` | E | 用 `VMOV` 取 lane，按宽度符号扩展；`CMP/CMPW` 后 `CSET` 与取负生成全 1/0 比较掩码，或 `CSEL` 选择 min/max；最后插回。 | Go 1.26.10 未收录通用 `VCMGT` 或 signed 向量 min/max 助记符；标量展开可实现。比较临时使用 NZCV 时必须保留仍活跃的 x86 flags 表示；这些 SSE 指令本身不改 flags。 | [GV-XN]、[GV-AN]、[GV-ATMOVE]、[GV-ATCOND]、[GV-LOCAL-V]、[GV-Q] |
| V14 | `PCMPEQB/PCMPEQW/PCMPEQL/PCMPEQQ X1, X0` | D | byte 示例：`VCMEQ V1.B16, V0.B16, V0.B16`；其他元素宽度对应 `.H8/.S4/.D2`。 | 每 lane 结果全 1 或全 0；不是标量布尔值 1；不更新 x86 flags。 | [GV-XN]、[GV-ATV]、[GV-LOCAL-L]、[GV-Q] |
| V15 | `PAVGB X1, X0`、`PAVGW X1, X0`；VEX 对应形式 | E | 使用恒等式 `ceil((a+b)/2)=(a OR b)-((a XOR b)>>1)`：`VEOR`、`VUSHR $1`、`VORR`、`VSUB`，排列分别 `.B16/.H8`；宽向量逐片处理。 | 防止先在原位宽相加产生溢出。ARM ISA 有相关平均指令不代表 Go 1.26.10 接受 `VURHADD`；该名称未列入此版本汇编器。 | [GV-AN]、[GV-ATV]、[GV-ATSHIFT]、[GV-LOCAL-V]、[GV-Q] |
| V16 | `PADDSB/PADDSW/PADDUSB/PADDUSW`、相应饱和减；`PACKSSWB/PACKSSLW/PACKUSWB/PACKUSDW` | E | 逐 lane 取值、按输入 signed/unsigned 扩宽；执行标量加减或取输入，比较并夹到目标范围，再 `VMOV` 插入目标 lane；打包时拼接两源。 | Go 1.26.10 命名表不提供完整饱和向量助记符；不写未经核实的 `VSQADD/VUQADD` 等。`PACKUSWB/PACKUSDW` 的输入仍按对应 signed 宽值解释；需要保留两源顺序、lane 边界和 x86 flags。 | [GV-XN]、[GV-AN]、[GV-ATMOVE]、[GV-ATCOND]、[GV-Q] |
| V17 | `PMULLW/PMULLD/PMULHW/PMULHUW/PMULULQ/PMULDQ`、`PMADDWL/PMADDUBSW` | E | 取 lane 后按符号扩展，用标量乘法计算足够宽的乘积；选择低/高部分或成对求和，再按具体指令截断、饱和和插回。 | 各成员需不同宽度与源 lane 选择；`PMADDWL` 是 Go 的成对 word 乘加名称，`PMULULQ` 对应无符号 dword→qword 乘积。Go 1.26.10 未提供可泛用的 `VMUL` 名称；不能替换成浮点乘法。 | [GV-XN]、[GV-AN]、[GV-ATMOVE]、[GV-Q] |
| V18 | `PABSB/PABSW/PABSD`；相应 `VPABS*` | E | 逐 lane 符号扩展，构造符号掩码后用异或、减法计算绝对值，并只写回原 lane 位宽。 | 最小负数的结果位模式仍为该宽度的最高位 1，不是饱和到最大正数；Go 1.26.10 不提供可直接照写的 `VABS`。标量路线和 VEX 高位处理均可展开。 | [GV-XN]、[GV-AN]、[GV-ATMOVE]、[GV-Q] |
| V19 | `PUNPCKLBW/LWL/LLQ/LQDQ X1, X0`；对应 `PUNPCKHBW/HWL/HLQ/HQDQ` | D | byte low 示例：`VZIP1 V1.B16, V0.B16, V0.B16`，high 用 `VZIP2`；word/dword/qword 对应 `.H8/.S4/.D2`。 | 仅 legacy XMM、源次序为先旧 X0 后 X1。YMM 的 unpack 通常在每个 128 位 lane 内独立交织，需两次执行，不能当作全 256 位交织。 | [GV-XN]、[GV-ATZIP]、[GV-Q] |
| V20 | `PMOVZXBW/PMOVZXWD/PMOVZXDQ`、`PMOVZXBD/...`；signed `PMOVSX*` | E | 单级 unsigned 扩展可用 `VUXTL V1.B8, V0.H8` / `.H4→.S4` / `.S2→.D2`；跨多级可继续扩展；signed 形式可逐 lane 符号扩展再插回。 | 按输入实际使用的低元素数读取；内存形式不得为了方便多读至 16 字节。此族包含多级、signed、VEX 清零等情形，统一列 E；限定单级 unsigned 寄存器实例可降成一条语句。 | [GV-XN]、[GV-ATZIP]、[GV-ATMOVE]、[GV-Q] |
| V21 | `PSHUFB X1, X0`；`VPSHUFB` | E | `VMOVI $143, V30.B16`；`VAND V30.B16, V1.B16, V31.B16`；`VTBL V31.B16, [V0.B16], V0.B16`。YMM 两片各自执行。 | `143=0x8f`：保留控制字节 bit7 和低 nibble，忽略 bit4–6；bit7=1 的索引超出 16 项表，`VTBL` 返回 0。直接用未经处理的原控制字会错；不能跨 128 位 lane 取字节。 受限E子规则见[V96](#kr28)；仅在各子规则条件成立时适用。 | [GV-ATV]、[GV-ATTBL]、[GV-LOCAL-V]、[GV-Q] |
| V22 | `PSHUFD/PSHUFL/PSHUFLW/PSHUFHW`、`SHUFPS/SHUFPD` 的立即数形式 | E | 从 imm8 推导字节索引，装载索引向量后 `VTBL`；多源时使用合适表列表或分步拼接。固定模式也可用已核实的 `VZIP1/VZIP2/VUZP1/VUZP2/VTRN1/VTRN2/VMOV` 专门展开。 | 控制位含义按具体指令解释；word 半区 shuffle 必须保留另一半；不要把所有 shuffle 归成同一种 lane 排列。 | [GV-XN]、[GV-XENC]、[GV-ATTBL]、[GV-AN]、[GV-Q] |
| V23 | `PALIGNR $n, X1, X0`；`VPALIGNR` | E | 拼接次序按 x86 定义处理。对 `0<n<16`，可用 `VEXT $n, V0.B16, V1.B16, V0.B16`；其余计数分别复制、结合零向量提取或全清零。 | 低 16 字节来自 X1，高 16 字节来自旧 X0；`n=16` 不可直接编码成上述 `VEXT`；`n≥32` 为零。YMM 在各 128 位 lane 内独立处理。 | [GV-XENC]、[GV-ATSHIFT]、[GV-Q] |
| V24 | `VPERMD/VPERMQ/VPERM2I128/VPERM2F128/VPERMILPS/VPERMILPD` | E | 依据真实粒度建立分片选择和元素选择；可用跨分片 `VMOV`、多表 `VTBL`，或逐 lane 提取/插入。 | 有些允许跨 128 位 lane，有些不允许；`VPERM2*128` 还含立即数清零位。表列表需满足 ARM 编码/Go 汇编器对连续寄存器的要求；不能盲目逐片复制同一规则。 | [GV-XN]、[GV-ATTBL]、[GV-ATMOVE]、[GV-Q] |
| V25 | `PBLENDW/BLENDPS/BLENDPD`；`PBLENDVB X0, X1, X2`、`VPBLENDVB/VBLENDVPS/VBLENDVPD` | E | 把立即数或每元素符号位展开为每 bit 全 1/0 掩码，放入临时目的 M。Go Plan 9 的 VBSL A.B16, B.B16, M.B16 计算 M=(旧M AND B) OR ((NOT 旧M) AND A)：掩码为 1 选择第二个显式源 B，为 0 选择第一个显式源 A。最后将 M 写回逻辑目的。 | VBSL 读取旧目的作为掩码；Go 操作数次序须据此安排。可变 blend 依据每元素最高位，而不是逐 bit 原掩码。legacy PBLENDVB 的 X0 是固定掩码源，不能当普通任意源。 例：逻辑结果为 sign(mask)?B:A 时，先从 mask 的每元素最高位生成临时 M，再发 VBSL A.B16, B.B16, M.B16；不要按常见 GNU/Arm 文本顺序交换 A/B。M 不得提前覆盖仍需读取的 A/B 或原 mask，目的别名时先快照。 | [GV-XENC]、[GV-ATZIP]、[GV-Q] |
| V26 | `PMOVMSKB X0, AX`；`MOVMSKPS/MOVMSKPD`；VEX 对应形式 | E | 提取各元素的最高位，按元素序号聚合到 GPR；`PMOVMSKB` 可用 `VUSHR $7` 加分层移位/加法，再提取两个聚合字节；其他形式按 32/64 位元素处理。 | 位 i 对应源 lane i；结果按 x86 目标规则零扩展。`PMOVMSKB` 必须适用于任意字节值，不只是比较生成的 0/255 掩码；YMM 结果应合并两片位域。 | [GV-XN]、[GV-ATSHIFT]、[GV-ATMOVE]、[GV-LOCAL-L]、[GV-Q] |
| V27 | `PTEST/VPTEST`；`VTESTPS/VTESTPD` | E | 用 `VAND`、取反与归约计算零测试；在软件 flags 表示中分别产生 CF/ZF，并按指令规定清其他标志。 | `PTEST` 的 ZF 来自 `(dst & src)==0`，CF 来自 `(~dst & src)==0`；`VTESTPS/PD` 只测试相应元素符号位。不要把二者都当一个 `CMP` 或完整向量相等判断。 | [GV-XN]、[GV-ATV]、[GV-ATMOVE]、[GV-Q] |
| V28 | `PSLLW/PSLLL/PSLLQ $n, X0`；`PSRLW/PSRLL/PSRLQ $n, X0`，限定 `0<n<元素位宽` | D | 32 位元素左移 3 位示例：`VSHL $3, V0.S4, V0.S4`；右移用 `VUSHR`；word/qword 对应 `.H8/.D2`，立即数按输入替换。 | 仅即时计数在所列范围内且 legacy XMM；`n=0` 可消去或复制，`n≥位宽` 必须清零。不能借用普通标量移位的取模计数规则。 | [GV-XN]、[GV-XENC]、[GV-ATSHIFT]、[GV-Q] |
| V29 | `PSRAW/PSRAL`；`PSLL*/PSRL*/PSRA*` 的共用寄存器计数形式 | E | 读取计数源规定的低 64 位，先做全宽超界判断；逐 lane 用标量 `LSL/LSR/ASR`，按宽度插回。signed 右移超界应生成符号填充。 | 共用计数不同于每 lane 独立计数。Go 1.26.10 命名表没有可直接照写的 `VSSHR` 或完整向量 signed/variable shift 族；可用标量路线，无需归为不可实现。 | [GV-XN]、[GV-AN]、[GV-ATMOVE]、[GV-Q] |
| V30 | `VPSLLVD/VPSLLVQ/VPSRLVD/VPSRLVQ/VPSRAVD` | E | 每 lane 提取全宽无符号计数，先与 lane 位宽比较，再选择移位结果或 0/符号填充；最后重新组合。 | 不得先取计数低 5/6 位，也不得直接按 ARM 向量移位计数的低字节 signed 解释。`CMP` 的 NZCV 临时结果需与仍活跃的 x86 flags 分离。 | [GV-XN]、[GV-AN]、[GV-LOCAL-V]、[GV-Q] |
| V31 | `PSLLO/PSRLO $n, X0`（别名 `PSLLDQ/PSRLDQ`）；`VPSLLDQ/VPSRLDQ` | E | 先构造零向量；`0<n<16` 时结合 `VEXT` 实现 16 字节 lane 内位移；0 时保留，`n≥16` 清零。 | 这是整 lane 的字节移位，不是逐 qword 移位；YMM 两片独立。不要直接用一条可循环跨片的提取代替补零语义。 | [GV-XN]、[GV-XA]、[GV-ATSHIFT]、[GV-LOCAL-V]、[GV-Q] |
| V32 | `PEXTRB/PEXTRW/PEXTRD/PEXTRQ`；`PINSRB/PINSRW/PINSRD/PINSRQ`，含 VEX 形式 | E | 根据立即数有效低位定位 lane，使用 `VMOV V0.D[1], R0`、`VMOV R0, V1.S[0]` 等已核实形式；其他宽度对应 `.B/.H/.S/.D`。 | 限定 `PEXTRQ $1, X0, AX` 可是一条 `VMOV`；整个族还需处理目标 GPR 零扩展、精确内存宽度、插入时其余元素保留和 VEX 合并/高位清零。 | [GV-XENC]、[GV-ATMOVE]、[GV-Q] |
| V33 | `VPBROADCASTB/VPBROADCASTW/VPBROADCASTD/VPBROADCASTQ` | E | 对已经取得的元素用 `VDUP`，例如 `VDUP V1.S[0], V0.S4`；内存源可用 `VLD1R` 对应排列；YMM 分别生成两片。 | 只读标量源宽度，不能多读整向量；VEX.128 仍须清较高状态。选择寄存器源形式时区分 XMM 低元素与 EVEX 的 GPR 源；后者按编码单列。 | [GV-XENC]、[GV-ATMIN]、[GV-ATMEM]、[GV-Q] |
| V34 | `VPGATHERDD X2, (BP)(X7*2), X1`；相应 YMM gather | E | 逐 lane 测 mask 最高位；只对激活项计算 `base + signExtend(index32)*scale + displacement`、精确宽度加载并插入；按 x86 规则更新 mask。 | 本行限完成访问不会故障的普通内存合同。被屏蔽项不能产生访存；源索引不能在尚未读取前被覆盖。若需异常中断后的部分完成状态和重启语义，还须单独适配，不能把此展开当完整系统仿真。 更多 VEX gather 的索引、数据宽度及项数见 V76。 | [GV-XEXTRA]、[GV-ATMOVE]、[GV-LOCAL-V]、[GV-Q] |
| V35 | `MASKMOVOU`；`VPMASKMOVD/VPMASKMOVQ` 的 masked load/store | E | 按元素 mask 条件分支，只有激活 lane 才执行相应宽度加载/存储；按指令规则为未加载元素填零或保留规定状态。 | 不可先全宽访存再 blend。`MASKMOVOU` 还有隐式目的地址与逐 byte mask，不能套成普通显式向量存储；非临时提示、内存顺序以及严格故障行为需要另行证明。 浮点元素 mask load/store 形式见 V75。 | [GV-XN]、[GV-XA]、[GV-ATMEM]、[GV-Q] |
| V36 | `VZEROUPPER`、`VZEROALL` | E | 对受影响寄存器状态的对应分片分别使用 `VEOR Vn.B16, Vn.B16, Vn.B16`，或将状态标记为已知零并在使用点正确物化。 | 本行先限 AVX/YMM 状态模型：前者保留低 128 位，后者还清低半区。只能在全局数据流证明不可观察时删除；完整 AVX-512 环境的架构清零范围需另核实，不能从 YMM 模型外推。 | [GV-XN]、[GV-ATV]、[GV-LOCAL-V]、[GV-Q] |
| V37 | 通用 EVEX/AVX-512，例如 `VMOVDQU32 Z6, K7, Z9`、`.Z`、broadcast、SAE/rounding 组合 | U | 尚未给出覆盖整个 EVEX 编码族的命名汇编规则。无掩码且 lane 独立的 512 位整数运算可研究四个 128 位分片；限定掩码形式可进一步显式展开。 | 需要逐编码规定 K mask、merge/zero、元素宽度、较高状态清零、被屏蔽访存和 FP 控制。本项 U 不否定现有项目的受限 AVX-512 实现，见下文状态说明。 子族的受限规则与具体缺口见 V77–V95。 受限E子规则见[V116](#kr48)；仅在各子规则条件成立时适用。 | [GV-X512]、[GV-LOCAL-512]、[GV-Q] |
| V38 | `ADDPS/ADDPD/ADDSS/ADDSD`，相应减/乘/除、sqrt、近似倒数；FMA 族 | U | ARM 的 `FADDS/FADDD`、`VFMLA` 等是真实候选；本表未给出保留全部 x86 FP 状态与结果的通用展开。 | 要处理 MXCSR 的舍入、DAZ/FTZ、NaN/非正规数、异常标志和标量合并；FMA 还须保留 132/213/231 源次序与一次舍入。有限值、固定舍入且不观察 FP 状态等受限合同经证明后可另列 D/E；近似指令不能仅凭精度近似即判等价。 交替加减、水平运算与点积另见 V66–V68。 受限E子规则见[V105](#kr37)、[V106](#kr38)；仅在各子规则条件成立时适用。 | [GV-XN]、[GV-ATV]、[GV-ATMIN]、[GV-Q] |
| V39 | `MINPS/MINPD/MINSS/MINSD`、`MAX*`；`CMPPS/CMPPD/CMPSS/CMPSD`；`COMISS/COMISD/UCOMISS/UCOMISD` | U | 可研究逐 lane 分类、比较和选择，再分别构造向量掩码或 x86 flags；未给出覆盖所有谓词、NaN 和异常的已核实规则。 | min/max 的第二源选择、±0、quiet/signaling NaN 不等同一般 ARM min/max；`COMI/UCOMI` 写 EFLAGS，普通向量 compare 写掩码。只排除 NaN 仍不自动解决 ±0 和副作用。 受限E子规则见[V107](#kr39)、[V108](#kr40)、[V109](#kr41)；仅在各子规则条件成立时适用。 | [GV-XN]、[GV-Q] |
| V40 | `CVT*/CVTT*` 浮点/整数转换、`ROUNDPS/ROUNDPD/ROUNDSS/ROUNDSD`；`LDMXCSR/STMXCSR` | U | 在明确数值范围、舍入规则与状态可观察性后，可另设计标量转换、夹界/特殊值分支和软件状态保存；本表不提供泛化一条替换。 | x86 无效转换结果、超界/NaN、当前 MXCSR 舍入、截断和异常更新均需定义；MXCSR 与 FPCR/FPSR 不可按同一位图直接拷贝。 受限E子规则见[V110](#kr42)、[V111](#kr43)、[V112](#kr44)；仅在各子规则条件成立时适用。 | [GV-XN]、[GV-XENC]、[GV-Q] |
| V41 | x87：`FADDD F2, F0`、`FADDDP F0, F2`、`FSQRT`、`FSIN`、`FLDCW` 等 | U | 需要软件维护 x87 栈、80 位扩展精度、标签/控制/状态；未给出完整运行时方案。 | amd64 中的 `FADDD` 在此是 x87 指令，不能因 arm64 也有 `FADDD` 就文本替换；精度与寄存器模型不同。MMX 与 x87 共享状态也不在前述 XMM D 行范围内。 | [GV-XENC]、[GV-ATMIN]、[GV-Q] |
| V42 | `AESENC/AESENCLAST/AESDEC/AESDECLAST X1, X0`；`AESIMC` | E | AESENC：准备零向量，`AESE V30.B16, V0.B16`；`AESMC V0.B16, V0.B16`；`VEOR V1.B16, V0.B16, V0.B16`。AESDEC 用 `AESD`+`AESIMC`+异或；末轮省去列混合。单独 legacy `AESIMC` 可用同名 Go ARM 语句。 | 需目标 AES 扩展且 V30 已为零，密钥/旧状态别名时先保存；ARM 与 x86 加轮密钥的位置不同，不能直接 `AESENC→AESE`。VEX 还需高位处理；`AESKEYGENASSIST` 的独立展开见 V69。 受限E子规则见[V98](#kr30)；仅在各子规则条件成立时适用。 | [GV-XENC]、[GV-AES]、[GV-Q] |
| V43 | `SHA256RNDS2 X0, X1, X2`、`SHA1RNDS4 $n, X1, X2`，相关 message schedule 指令 | U | Go ARM 的 `SHA256H/H2/SU0/SU1`、`SHA1C/M/P/H/SU0/SU1` 已确认存在；本表尚未逐一核实 x86 布局到这些语句的完整状态重排。 | 需要比较轮数、状态字顺序、x86 隐式 X0 和立即数选择。可用软件轮函数实现，或追加已证明的多指令规则后改列 E；U 并非 ARM 没有 SHA 硬件。 受限E子规则见[V100](#kr32)；仅在各子规则条件成立时适用。 | [GV-XEXTRA]、[GV-ATCRYPTO]、[GV-Q] |
| V44 | `PCLMULQDQ $n, X1, X0`；`VPCLMULQDQ` | E | 按 imm8 的 bit0 选旧 X0 的 qword、bit4 选 X1 的 qword，必要时移到低 lane，再 `VPMULL`；`n=0` 的限定 legacy 实例可用 `VPMULL V1.D1, V0.D1, V0.Q1`，高×高可用 `VPMULL2`。 | 需 PMULL 扩展；其余立即数位不改变选择；cross half 需重排，不能做普通整数带进位乘法。VEX 及宽向量按对应写回和 lane 规则处理。 受限E子规则见[V97](#kr29)；仅在各子规则条件成立时适用。 | [GV-XENC]、[GV-ATCRYPTO]、[GV-Q] |
| V45 | 寄存器源 `CRC32B BL, AX`；`CRC32W/CRC32L/CRC32Q BX, AX` | D | 分别 `CRC32CB R1, R0`、`CRC32CH R1, R0`、`CRC32CW R1, R0`、`CRC32CX R1, R0`。 | 需目标 CRC 扩展；读取旧 CRC 低 32 位，结果零扩展，保持 x86 flags。必须用 Castagnoli 的带 C 版本；无扩展时用软件多语句为 E，内存源还需精确宽度加载。 | [GV-XENC]、[GV-CRC]、[GV-LOCAL-L]、[GV-Q] |

### 补充：水平运算、特殊搬运和 AVX 形式（V46–V76）

以下行承接 V01–V45 的寄存器、地址、别名及有效普通内存前提。除明确列出的 flags 生产者外，这些向量指令不改变 x86 算术 flags；**标量展开临时使用 `CMP/CSET/CSEL` 等操作时，必须先保护仍活跃的 x86 flags 表示/NZCV**。所有 E 行同时包含操作数别名保护、legacy 高位保留、VEX 高位清零，以及对应编码要求的标量合并；不能只实现低 128 位的数值计算。

这里“第一逻辑源/第二逻辑源”采用运算语义的顺序：普通 legacy `OP X1, X0` 中分别为旧 X0 与 X1；普通三操作数 `VOP X1, X0, X2` 中分别为 X0 与 X1。立即数不改变这个顺序。例如 `MPSADBW $n, X1, X0` 中 `a=旧X0`、`b=X1`；`VPBLENDD $n, X1, X0, X2` 中选择位 1 取 X1、0 取 X0。特殊指令依各行说明，不把此约定推广到所有 Go 助记符。

| 编号 | Go amd64 形式 | 类别 | Go arm64 形式或展开 | 成立条件/不支持原因 | 证据 |
| --- | --- | --- | --- | --- | --- |
| V46 | `PHADDW/PHADDD` 的 XMM 形式；`VPHADDW/VPHADDD` | E | 对每个 128 位 lane，分别对第一逻辑源和第二逻辑源的相邻元素相加，按原元素位宽截断，依源顺序拼接。限定 `PHADDD X1, X0` 可特化为 `VADDP V1.S4, V0.S4, V0.S4`；宽向量再逐片执行。 | 无符号/有符号位模式的模加结果一致，本行不饱和；不能将水平配对误写成 V10 的逐元素加。YMM 不跨 128 位 lane 配对；MMX 状态不在本行范围内。 | [GVA-XHORIZ]、[GV-ATV]、[GVA-QHORIZ] |
| V47 | `PHSUBW/PHSUBD` 的 XMM 形式；`VPHSUBW/VPHSUBD` | E | `VMOV` 取相邻元素，以每对的偶数项减奇数项；按原位宽截断并插回；先输出第一逻辑源的各对，再输出第二源的各对。 | 使用已核实标量 `SUB` 即可；不假设 Go 有命名向量 pairwise subtract。须先保存重叠源，且不能调换每对被减数/减数。 | [GVA-XHORIZ]、[GV-ATMOVE]、[GVA-QHORIZ] |
| V48 | `PHADDSW/PHSUBSW`；`VPHADDSW/VPHSUBSW` | E | 相邻 signed 16 位元素扩到 32/64 位后加/减，夹到 `[-32768,32767]`，按 V46/V47 的顺序组合。 | 是每次配对后饱和，不是整组求和后饱和。用标量比较/选择可避免依赖未核实的 Go 饱和向量助记符；保留 x86 flags。 | [GVA-XHORIZ]、[GV-ATCOND]、[GVA-QHORIZ] |
| V49 | `PHMINPOSUW X1, X0`；`VPHMINPOSUW` | E | 顺序读取源的 8 个 unsigned word，仅在发现严格更小值时更新最小值与索引；清目标向量，再把最小值写 word 0、索引写 word 1。 | 相等时取最小索引；目标位 31:19 以及更高位都必须为零；不能只写低值而保留旧高元素。VEX 另清架构规定的较高状态。 | [GVA-XHORIZ]、[GV-ATMOVE]、[GVA-QMINPOS] |
| V50 | `PSADBW X1, X0`；`VPSADBW` | E | 每个连续 8-byte 组逐 byte 取 unsigned 差的绝对值并累加，写入对应 qword；可用 `VMOV`、标量减法/绝对值和加法展开。 | 每组最大和为 2040；qword 除低结果位外清零。XMM 得两个和，YMM 得四个；不是单个整向量和。 | [GVA-XSAD]、[GV-ATMOVE]、[GV-Q] |
| V51 | `MPSADBW $n, X1, X0`；`VMPSADBW` | E | 对每个 128 位 lane，令 `a=第一逻辑源`、`b=第二逻辑源`；结果 word `j` 为 `a[4*((n>>2)&1)+j ... +j+3]` 与 `b[4*(n&3) ... +3]` 四个 unsigned byte 绝对差之和，`j=0..7`。 | 每个结果至多 1020。YMM 的两个 128 位 lane 使用各自 3-bit 控制组；不能对两片重复只使用 imm8 的低三位。需要别名安全的暂存输出。 | [GVA-XMPSAD]、[GV-ATMOVE]、[GVA-QMPSAD] |
| V52 | `PSIGNB/PSIGNW/PSIGND`；`VPSIGNB/VPSIGNW/VPSIGND` | E | 逐 lane 读取有符号控制值：负数取数据的模负值，零则写零，正数保留数据；用标量比较、取负、选择和 `VMOV` 插回。 | `PSIGNB X1, X0` 以旧 X0 为数据、X1 为控制；三操作数形式以第一逻辑源为数据、第二源为控制。最小负数取负仍保持原位宽的最高位 1，不做 signed 饱和。 | [GVA-XSIGN]、[GV-ATMOVE]、[GV-ATCOND]、[GVA-QMULSIGN] |
| V53 | `PMULHRSW`；`VPMULHRSW` | E | 逐 word 符号扩展后计算 `((a*b+0x4000)>>15)`，取其低 16 位并插回；ARM 可用标量 `MUL/ADD/ASR`。 | **不作一般 signed 饱和。** `-32768 × -32768` 得到的 word 位模式是 `0x8000`；错误使用饱和舍入乘法会得到不同值。 | [GVA-XMULHRS]、[GVA-ARMINT]、[GVA-QMULSIGN] |
| V54 | legacy `MOVHLPS X1, X0`、`MOVLHPS X1, X0` | D | 分别 `VMOV V1.D[1], V0.D[0]`、`VMOV V1.D[0], V0.D[1]`。 | 只覆盖所选 64 位，目标另一半及独立保存的更高状态不变；只是位复制，不进行浮点运算。VEX 三操作数/高位行为需按 E 另处理。 | [GVA-XHALF]、[GV-ATMOVE] |
| V55 | `MOVHPS/MOVHPD/MOVLPS/MOVLPD` 的内存形式；相应 `VMOVHPS/VMOVHPD/VMOVLPS/VMOVLPD` 与 `VMOVHLPS/VMOVLHPS` | E | legacy 64 位高半加载可用 `VLD1 (R0), V0.D[1]`，存储用 `VST1 V0.D[1], (R0)`；低半选择 `.D[0]`。VEX 加载/寄存器合并先形成另一源保留部分，再写目标半区和清较高状态。 | 内存宽度恰好 8 字节；不得扩大为 16 字节。每个助记符的合法寄存器/内存方向不同；不是所有组合都能套用同一模板。 | [GVA-XHALF]、[GV-ATMEM]、[GV-ATMOVE] |
| V56 | `MOVDDUP/MOVSHDUP/MOVSLDUP`；对应 `VMOVDDUP/VMOVSHDUP/VMOVSLDUP` | E | `MOVDDUP` 的 XMM 寄存器实例可用 `VDUP V1.D[0], V0.D2`；另两种分别复制每对 dword 的奇数/偶数元素，可用常量 `VTBL` 或 lane `VMOV` 组合；YMM 分片处理。 | legacy `MOVDDUP` 内存源读取 8 字节；其他形式的内存宽度/对齐按实际编码确定，不能把所有 YMM 形式也当成 8 字节读取。无需 FP 计算，但须保留编码相应的高位状态。 | [GVA-XDUP]、[GV-ATMOVE]、[GV-ATTBL] |
| V57 | legacy `UNPCKLPS/UNPCKHPS/UNPCKLPD/UNPCKHPD X1, X0` | D | low PS：`VZIP1 V1.S4, V0.S4, V0.S4`；high PS 用 `VZIP2`；PD 对应 `.D2`。 | 纯位交织、无浮点异常；首先取旧 X0 的元素，再取 X1。VEX 对应形式需额外高位处理，YMM 在两个 128 位 lane 内分别交织。 | [GVA-XUNPACK]、[GV-ATZIP] |
| V58 | `INSERTPS $n, X1, X0`；内存形式及 `VINSERTPS` | E | 用 imm8 的位 7:6 选择寄存器源 dword、位 5:4 选择目标 dword，`VMOV` 插入后再按低四位清零各目标元素；VEX 使用规定的合并源。 | 内存源只读 4 字节，并不按位 7:6 选择内存中的第几个元素；零掩码在插入后生效。先快照别名源，避免插入/清零破坏尚需读取的值。 | [GVA-XINSERTPS]、[GV-ATMOVE] |
| V59 | `EXTRACTPS $n, X0, AX`、`EXTRACTPS $n, X0, (BX)`；`VEXTRACTPS` | E | 取 `n&3` 对应 dword，例如 `VMOV V0.S[1], R0`；内存目标再用 `MOVW` 精确写 4 字节。 | GPR 目标按 32 位结果写入并清高 32 位；内存目标仅写 4 字节。读取向量不会修改该向量高位，VEX 前缀不意味着给源寄存器清零。限定寄存器目标可特化为一条 `VMOV`。 | [GVA-XEXTRACTPS]、[GV-ATMOVE] |
| V60 | `LDDQU (AX), X0`；`VLDDQU` | E | 在本表普通有效内存合同下，使用按实际宽度的 `VLD1`；VEX 形式分片并维护高位清零。legacy XMM 的限定实例可特化为一条 16-byte 加载。 | 不能把本规则用于 MMIO、需要复现微架构读取次数的地址或额外原子性合同；保留输入规定的访问范围/有效性，不能把“适于未对齐读取”扩展成任意无效地址可读。 | [GVA-XLDDQU]、[GV-ATMEM] |
| V61 | `MOVNTO`（别名 `MOVNTDQ`）、`MOVNTPD/MOVNTPS/MOVNTDQA/MOVNTQ`、`MOVNTIL/MOVNTIQ`；相应 VEX 形式 | U | 候选值路径是 `VST1/VLD1` 或标量 `MOVW/MOVD`；尚未给出适用于这些非临时访问及其内存类型、排序约束的通用方案。 | 必须分别定义 streaming store、streaming load、MMX 形式以及与 fence 的关系。若合同只观察普通私有内存的最终值且同步另已适配，可再建立限定 D/E；不能把所有形式直接改名成普通访问并宣称语义完整。 受限E子规则见[V117](#kr49)；仅在各子规则条件成立时适用。 | [GVA-XNT]、[GV-XA]、[GV-ATMEM] |
| V62 | `PCMPESTRI/PCMPESTRM`；`VPCMPESTRI/VPCMPESTRM` | U | 可按显式长度、元素有效性、比较矩阵、聚合/极性选择及输出选择做软件展开；本表尚未给出完整控制字真值表。 | 需核实 AX/DX 长度的宽度、绝对值与截断；byte/word 与 signed/unsigned、equal-any/ranges/equal-each/equal-ordered；索引写 CX 或掩码写 X0；CF/ZF/SF/OF 等状态。内存源不是按长度逐字节扫描的 C 字符串。 受限E子规则见[V101](#kr33)；仅在各子规则条件成立时适用。 | [GVA-XPCMP]、[GVA-QPCMP] |
| V63 | `PCMPISTRI/PCMPISTRM`；`VPCMPISTRI/VPCMPISTRM` | U | 在固定 128 位操作数中定位首个零元素，形成隐式有效长度，再执行受控字符串比较；尚未核实全部聚合/极性/结果和 flags 组合。 | 不得与 V62 的显式长度规则混用；0 终止规则不允许省略指令本应进行的固定宽度内存读取。结果仍可能写 CX 或 X0，且影响专门定义的 flags。 受限E子规则见[V102](#kr34)；仅在各子规则条件成立时适用。 | [GVA-XPCMP]、[GVA-QPCMP] |
| V64 | `VEXTRACTF128/VEXTRACTI128 $n, Y1, X0` 或 16-byte 内存目标 | E | 选 `n&1` 对应的源 128 位分片，寄存器目标用 `VMOV` 并按编码清较高状态；内存目标用 `VST1` 写 16 字节。 | 目标是 128 位子向量，不是 V32 的一个元素；内存目标不意味着修改源 YMM 状态。浮点名称只改变类型解释，不发生浮点计算。 | [GVA-XEXTRACT128]、[GV-ATMOVE]、[GV-ATMEM] |
| V65 | `VINSERTF128/VINSERTI128 $n, X1, Y0, Y2`，含允许的内存源 | E | 从 Y0 的两个分片建立结果，以 X1 或精确 16-byte 内存值替换 `n&1` 所选分片；写回 Y2 并按编码清更高状态。 | 未选分片取自合并源 Y0；不能默认来自旧 Y2。寄存器别名时先保存仍需读取的分片。 | [GVA-XINSERT128]、[GV-ATMOVE]、[GV-ATMEM] |
| V66 | `ADDSUBPS/ADDSUBPD`；`VADDSUBPS/VADDSUBPD` | U | 数值布局为偶数 lane 相减、奇数 lane 相加；受限合同下可逐 lane 使用标量浮点操作后重组。 | 本表未给出完整 MXCSR/FP 状态兼容层；每 lane 的 NaN、非正规数、舍入和异常都需一致，不能仅用一次普通全向量 add/sub 替代。 受限E子规则见[V113](#kr45)；仅在各子规则条件成立时适用。 | [GVA-XADDSUB]、[GVA-QADDSUB]、[GV-ATMIN] |
| V67 | `HADDPS/HADDPD/HSUBPS/HSUBPD`；相应 VEX 形式 | U | 先分别对两源的相邻浮点元素执行加/减，再按源顺序拼接；可研究标量浮点运算加 lane 组合。 | 尚未完成每次运算的 FP 环境和异常规则；减法方向、两源拼接次序及 YMM 的 128 位 lane 边界均需保持，不能改成任意顺序全向量归约。 受限E子规则见[V114](#kr46)；仅在各子规则条件成立时适用。 | [GVA-XFPHORIZ]、[GV-Q]、[GV-ATMIN] |
| V68 | `DPPS/DPPD`；`VDPPS/VDPPD` 的合法形式 | U | imm8 选择参与乘法的项及哪些输出 lane 接收结果；可按规定的乘法、加法树与零填充软件展开。 | 未选择的乘法不能先计算再丢弃，以免错误产生异常；DPPS 的加法树必须保持 `(p0+p1)+(p2+p3)`，不能任意结合或改成 FMA。NaN、舍入、异常传播仍缺完整规则。 受限E子规则见[V115](#kr47)；仅在各子规则条件成立时适用。 | [GVA-XDOT]、[GVA-QDOT] |
| V69 | `AESKEYGENASSIST $n, X1, X0`；`VAESKEYGENASSIST` | E | 取源 dword 1、3 分别做 AES `SubWord` 得 `u/v`，结果四个 dword 为 `u`、`ROR32(u,8) XOR imm8`、`v`、`ROR32(v,8) XOR imm8`。目标有 AES 扩展时，可用零密钥 `AESE` 后以固定 `VTBL` 排列撤销 ShiftRows，再用 `VMOV/RORW/EOR` 组合。 | `imm8` 零扩展为 Rcon，异或在对应 word 低 byte；先保护源别名，并维护 legacy/VEX 上部状态。无 AES 扩展时需另实现软件 S-box；若要求常数时间，应使用不以秘密数据访问表索引的方案。它不是一次 AESENC/AESE 的直接改名。 受限E子规则见[V99](#kr31)；仅在各子规则条件成立时适用。 | [GVA-XKEYGEN]、[GV-AES]、[GV-ATTBL]、[GVA-ARMINT]、[GVA-QKEYGEN] |
| V70 | legacy `MOVAPD/MOVUPD` 的 XMM→XMM、内存加载/存储 | D | 根据形式选一条 `VMOV V1.B16, V0.B16`、`VLD1 (R0), [V0.B16]` 或 `VST1 [V0.B16], (R0)`。 | 纯 128 位位复制；`MOVAPD` 内存地址须满足原指令对齐要求，普通有效内存与 legacy 高位保留同 V01–V03。 | [GVA-XMOVPD]、[GV-ATMOVE]、[GV-ATMEM] |
| V71 | `VMOVAPD/VMOVAPS/VMOVUPD` 的合法 XMM/YMM 形式 | E | 按 V04 处理 128/256 位复制、精确宽度加载/存储，以及寄存器目的的较高状态清零。 | aligned 名称仍要求原编码规定的对齐；VEX 内存存储不清源向量。EVEX 带掩码形式须另采用逐 lane mask 规则，不能由本行无条件推出。 | [GVA-XVMOV]、[GV-ATMOVE]、[GV-ATMEM] |
| V72 | `VPBLENDD $n, X1, X0, X2`；对应 YMM 形式 | E | 把每个有效 imm8 bit 展开为一个 dword 的全 1/0 掩码，使用 `VBSL` 或逐 lane `VMOV` 选择第一/第二逻辑源；YMM 分片使用相应四个控制位。 | 128 位只用低四个选择位，256 位使用八位；选中项取第二逻辑源，未选项取第一源，不是按 bit 混合原始值。VEX 高位和别名规则仍适用。 | [GVA-XBLENDD]、[GV-ATZIP]、[GV-ATMOVE] |
| V73 | VEX.256 `VPERMPD $n, Y1, Y0`、`VPERMPS Y1, Y2, Y0` | E | PD 按 imm8 的四个 2-bit 字段从四个 qword 选取；PS 按各索引 dword 的低三位从八个 dword 选取；示例 `VPERMPS Y1, Y2, Y0` 中 Y1 是数据源，Y2 是索引源。跨两个 128 位分片读取，用 `VMOV` 或适当多表 `VTBL` 重排。 | 允许跨 128 位 lane；结果来源与索引来源按 Go 编码顺序解析。此行不覆盖 EVEX 新增的变量 PD/掩码/广播形式；不能把 V24 的 lane 内排列模板直接复制过来。 | [GVA-XPERMFP]、[GV-ATTBL]、[GV-ATMOVE] |
| V74 | `VBROADCASTSS/VBROADCASTSD/VBROADCASTF128` 的合法 VEX 形式 | E | SS/SD 取得 32/64 位元素后用 `VDUP`，或用 `VLD1R` 从标量内存广播；F128 将精确读取的 16-byte 块复制到两个 YMM 分片。 | 源/目标合法组合按编码判断：不能假造 `VBROADCASTF128` 的寄存器源形式，也不能把所有 SD 形式当成可写 XMM。精确源读取宽度为对应 4、8 或 16 字节；处理 VEX 高位清零。 | [GVA-XBROADCAST]、[GV-ATMEM]、[GV-ATMOVE] |
| V75 | `VMASKMOVPS/VMASKMOVPD` 的 VEX masked load/store | E | 逐 dword/qword 检查 mask 符号位；只对激活项做对应宽度访问。load 未激活项填零；store 未激活项保持内存原值。 | 只覆盖活动访问能成功完成的普通内存。不能全宽读写后再 blend；mask 源不按 gather 规则清零。加载寄存器目标按 VEX 规则处理更高状态。 | [GVA-XMASKMOVFP]、[GV-ATMEM]、[GV-ATMOVE] |
| V76 | `VPGATHERDQ/VPGATHERQD/VPGATHERQQ`；`VGATHERDPS/VGATHERDPD/VGATHERQPS/VGATHERQPD` 的 VEX 形式 | E | 扩展 V34 的逐项受控加载：分别按指令确定 signed 32/64 位索引与 32/64 位数据宽度；仅激活项产生地址/访存，成功后按规定清 mask，合成目的。 | 本行限活动读取均成功。除 DD/DPS 的 4/8 项外，所列其他组合在 VEX.L=0/1 时为 2/4 项；32-bit 数据配 64-bit 索引在 VEX.L=0 时只产生两个结果；VEX.L=1 时索引用 YMM，但目的与 mask 仍为 XMM，共四项；目标未使用部分按架构规则清零。mask 位宽按数据元素确定；不能把索引宽度误当结果宽度。精确故障/重启状态仍需另建规则。 | [GVA-XGATHER]、[GV-ATMOVE]、[GV-ATMEM] |

### 补充：opmask 与 AVX-512 子族（V77–V95）

以下不宣称泛用 EVEX 支持。向量 E 行默认只覆盖所列指令的合法**寄存器操作数**；内存、广播或特殊形式只有行内明确允许时才纳入。普通逐 lane 运算需先快照源和旧目的：写掩码为 1 时写新值，为 0 时按编码 merge/zero；指令规定的 VL 以上状态另外清零。128/256/512 位值可以存为 1/2/4 个 128 位分片，但跨分片选择仍需显式处理。K0 在“无 writemask”编码中的含义与作为普通 K 操作数的值不同；不能混淆。

compress/expand 的 mask 控制压缩/展开的位置，其尾部或未选位置的行为按各自专门规则处理，**不套用普通逐 lane 写掩码模板**。本节每条 E 都仍需满足源/目的别名保护和前述 flags 保护，不能因为下方算法简短就省略它们。[GVA-X512N]、[GVA-SDM]

| 编号 | Go amd64 形式 | 类别 | Go arm64 形式或展开 | 成立条件/不支持原因 | 证据 |
| --- | --- | --- | --- | --- | --- |
| V77 | `KMOVB/W/D/Q`、`KADDB/W/D/Q`、`KAND/KANDN/KOR/KXOR/KXNOR/KNOT` 的合法宽度形式；`KSHIFTL* / KSHIFTR*`、`KUNPCKBW/WD/DQ` | E | 在 GPR 或软件槽中表示 K 值；用对应标量位操作、加法、移位并截断至有效位宽，清其余位。`KMOV` 按实际 B/W/D/Q 宽度访存；`KUNPCKBW K1,K2,K3` 的低 byte 来自 K1、高 byte 来自 K2，其余宽度类推。 `KANDNW K1, K2, K3` 取 `(~K2) AND K1` 的低 16 位。 | 非 test 形式保持 x86 flags。移位计数达到有效宽度时清零，不取模；KMOVB/W/D 写 GPR 时把所取低位零扩展到目标，不保留原 GPR 高位。K0 作为这里的操作数是普通寄存器值，不等于全 1。此行不包含任意向量→mask 变换。 | [GVA-XMASK]、[GVA-XKTEST]、[GVA-ARMINT]、[GVA-SDM-KMASK] |
| V78 | `KTESTB/W/D/Q`、`KORTESTB/W/D/Q` | E | 用有效位宽计算 CF/ZF：`KTESTW K1,K2` 的 ZF 来自 `(K2 AND K1)==0`，CF 来自 `((NOT K2) AND K1)==0`；`KORTEST` 的 ZF 来自 OR 结果为零，CF 来自 OR 结果在有效位宽内全 1。软件写回规定的其余 flags。 | OF/SF/AF/PF 按指令规定清零；不要直接把一次 ARM 比较的 NZCV 当作全部 x86 状态，也不要把两个 test 的 CF 表达式混用。超出该 K 指令有效宽度的位不参与测试。 | [GVA-XMASK]、[GVA-XKTEST]、[GVA-SDM-KTEST]、[GVA-SDM-KMASK] |
| V79 | `VPCOMPRESSB/W/D/Q`、`VCOMPRESSPS/PD` 的合法寄存器/内存目标形式 | E | 按源 lane 递增顺序，把 mask=1 的元素依次写入结果的低位置。寄存器目标剩余尾部按 merge/zero 处理；内存目标只写 `popcount(mask) × 元素字节数` 的紧凑连续区间。 | 内存形式仅限所有实际写入都有效且成功的普通内存；不是对原 lane 地址分散存储。寄存器 merge 的尾部取旧目的相应位置；只有所需数目的元素被写出。FP 名称只移动位，不执行 FP 运算。 | [GVA-XCOMPRESS]、[GVA-XVBMI2]、[GV-ATMOVE]、[GV-ATMEM]、[GVA-SDM-COMPRESS] |
| V80 | `VPEXPANDB/W/D/Q`、`VEXPANDPS/PD` 的合法寄存器/内存源形式 | E | 顺序消耗紧凑源的前 `popcount(mask)` 个元素，依次填到 mask=1 的目标 lane；其余目标 lane 按 merge/zero 处理。内存源只读取相同数量的连续元素。 | 不得先全 VL 加载再丢弃未使用部分；本行内存形式限实际读取均成功。展开位置由 mask 决定，源读取位置由之前已消费元素数决定；FP 名称仍只是位复制。 | [GVA-XEXPAND]、[GVA-XVBMI2]、[GV-ATMOVE]、[GV-ATMEM]、[GVA-SDM-EXPAND] |
| V81 | `VPSCATTERDD/DQ/QD/QQ`、`VSCATTERDPS/DPD/QPS/QPD` | U | 候选为按掩码逐项计算 VSIB 地址并执行相应宽度的标量存储；尚未给出完整可重启的 scatter 状态与故障方案。 | 需确定重复/部分重叠地址的许可顺序、mask 更新、部分完成状态及故障恢复。只有在活动地址有效、访问不故障且不重叠等额外合同下，才能另立简单逐项 E；不能根据 gather 行推定 scatter 已安全支持。 受限E子规则见[V118](#kr50)；仅在各子规则条件成立时适用。 | [GVA-XSCATTER]、[GVA-X512N] |
| V82 | `VPTERNLOGD/VPTERNLOGQ` 的寄存器形式 | E | 对每个 bit 用三个输入构造 imm8 的 3-bit 索引，再以 `VAND/VEOR/VORR` 等实现相应布尔表达式；可在翻译期把真值表分解为至多八个 minterm。 | 对 Go `VPTERNLOGD $n, X1, X2, K1, X0`，真值表输入次序为旧 X0、X2、X1，索引为 `4*a+2*b+c`。旧目的也是输入，必须先保护；mask 的 merge 值仍是旧目的。不同 D/Q 形式决定 mask 粒度。 | [GVA-XTERNLOG]、[GV-ATV]、[GVA-SDM-TERNLOG] |
| V83 | `VPCONFLICTD/VPCONFLICTQ` 的寄存器形式 | E | 对目标 lane i，将其源值与源 lane `j<i` 逐一比较；相等就在结果元素的 bit j 置 1，其余位清零。用 `VMOV`、`CMP/CSET`、移位/OR 生成各元素，再处理目的写掩码。 | 比较范围跨 128 位分片；不能逐片独立计算。目的 mask 不会从比较历史中删除那些 mask=0 的源 lane；输入未改变前需保存完整源。 | [GVA-XCONFLICT]、[GV-ATMOVE]、[GV-ATCOND]、[GVA-SDM-CONFLICT] |
| V84 | `VPOPCNTB/W/D/Q`、`VPLZCNTD/Q` 的寄存器形式 | E | 逐 lane 提取后计数；popcount 可固定循环逐 bit 或用标量位逻辑归约；dword/qword 前导零分别用真实 Go `CLZW/CLZ`，再插回。 | 零输入的前导零数为元素位宽。结果是每元素一个计数，不是整向量总数；寄存器写掩码/zero 和高位清零仍须执行。无需虚构 Go `VPOPCNT` 或 `VCLZ` 目标助记符。 | [GVA-XPOPCNT]、[GVA-XLZCNT]、[GVA-XBITALG]、[GVA-ARMINT]、[GV-ATMOVE]、[GVA-SDM-LZCNT]、[GVA-SDM-POPCNT] |
| V85 | `VPMULTISHIFTQB` 的寄存器形式 | E | 对每个目标 byte，以对应控制 byte 的低六位为计数，从对应数据 qword 中循环选取连续八个 bit；可提取 qword 后用标量 `ROR` 再取低 byte，重复八次并组合。 | 选择在同一个 64 位块内按模 64 回绕，不是对完整 128/256/512 位向量移位。控制源与数据源按编码方向区分；mask 以 byte 为粒度，独立于数据 qword 分组。 | [GVA-XMULTISHIFT]、[GVA-ARMINT]、[GV-ATMOVE]、[GVA-SDM-MULTISHIFT] |
| V86 | `VPDPBUSD/VPDPBUSDS/VPDPWSSD/VPDPWSSDS` 的 EVEX 寄存器形式 | E | byte 族每组四对元素按规定的 unsigned×signed 扩展后乘加；word 族每组两对 signed 元素乘加；用足够宽的标量中间值加旧目的 dword，再按指令做模 32 位截断或 signed 32 位饱和。 | 例如 Go `VPDPBUSD X1,X2,K1,X0` 中 X2 提供 unsigned byte、X1 提供 signed byte。带末尾 S 的饱和形式不能在中间步骤随意截断；本行不自动覆盖 `VP4DPWSSD*` 或其他新 VNNI 编码。 | [GVA-XVNNI]、[GVA-ARMINT]、[GV-ATMOVE]、[GV-ATCOND]、[GVA-SDM-VNNI] |
| V87 | `VPMADD52HUQ/VPMADD52LUQ` 的 EVEX 寄存器形式 | E | 两个源 qword 都先取低 52 位，以标量 `MUL` 与 `UMULH` 组成乘积；LUQ 取乘积位 51:0，HUQ 取位 103:52，再加旧目的 qword 并模 64 位截断。 | 不做普通完整 64×64 乘加，也不把 HUQ 误认成乘积位 127:64。可由高/低 64 位组合得到所需 52 位；逐 qword mask 与旧目的输入需一起维护。 | [GVA-XIFMA]、[GVA-ARMINT]、[GV-ATMOVE]、[GVA-SDM-IFMA] |
| V88 | `VGF2P8MULB` 的已核实 EVEX 寄存器形式 | E | 每对 byte 在 GF(2^8) 中做无进位多项式乘法，并按 `x^8+x^4+x^3+x+1` 约简；可固定八轮用标量移位、AND、EOR 实现，再插回各 byte。 | 不是普通 byte 整数乘法，也不是未约简的 `VPMULL`。固定轮数与无秘密索引的实现可避免额外表索引；还须按 byte 处理 mask/zero。此行不自动覆盖 affine 系列。 | [GVA-XGFNI]、[GVA-ARMINT]、[GV-ATMOVE]、[GVA-SDM-GFMUL] |
| V89 | `VGF2P8AFFINEQB/VGF2P8AFFINEINVQB` | U | 可研究 GF 逆元、8×8 bit 矩阵变换及 imm8 异或；本表未给出完整核实的矩阵装配与 byte 输出序列。 | 尚需逐条明确矩阵位序/行列方向、每组 8-byte 的矩阵复用、零值逆元约定、affine 与 inverse 的先后及源次序。不能因同属 GFNI 就沿用 V88，也不能把 AES 列混合直接当成任意 affine。 受限E子规则见[V103](#kr35)、[V104](#kr36)；仅在各子规则条件成立时适用。 | [GVA-XGFNI] |
| V90 | `VFPCLASSPSX/Y/Z`、`VFPCLASSPDX/Y/Z`、`VFPCLASSSS/SD` 等 Go 分类形式 | U | packed寄存器的8类imm8分类与已知DAZ规则已在V119给出E；本项保留标量、未列访存/广播及未建立源DAZ状态等通用边界。 | 必须区分 qNaN/sNaN、±0、±∞、非正规数和负有限值等类别；核实 DAZ 等环境影响、源 mask 与目的 K 高位清零。不能把输出当普通每 lane 全 1 的向量比较结果。 受限E子规则见[V119](#kr51)；仅在各子规则条件成立时适用。 | [GVA-XFPCLASS]、[GVA-X512N] |
| V91 | `VFIXUPIMMPS/PD/SS/SD` | U | 需要按输入浮点分类查每 lane 控制表，再选择替换值或保留值，并处理立即数控制的异常；未给出完整软件状态机。 | 每 lane 控制 dword 的选择字段、旧目的/两源关系、特殊常量、sign 注入、异常及 SAE 都需核实；不能把它概括为一次 clamp 或 min/max。 受限E子规则见[V120](#kr52)；仅在各子规则条件成立时适用。 | [GVA-XFIXUP]、[GVA-X512N] |
| V92 | `VGETEXPPS/PD/SS/SD` | U | 可研究指数解码/规范化后生成浮点结果；完整特殊值与异常处理未展开。 | 结果不是整数指数位域；零、非正规数、无穷和 NaN 的规定结果、DAZ、signaling 行为以及标量合并源需分别处理，不能只提取指数位后减 bias。 受限E子规则见[V121](#kr53)；仅在各子规则条件成立时适用。 | [GVA-XGETEXP]、[GVA-X512N] |
| V93 | `VGETMANTPS/PD/SS/SD` | U | 可按 imm8 选择的区间与符号控制对尾数规范化；尚未给出全部区间/特殊值组合。 | 需核实不同 normalization interval、sign 控制、零/负数/∞/NaN、DAZ/异常与 SAE；不是统一清指数后拼一个常量。 受限E子规则见[V122](#kr54)；仅在各子规则条件成立时适用。 | [GVA-XGETMANT]、[GVA-X512N] |
| V94 | `VRANGEPS/PD/SS/SD` | U | 根据 imm8 选择 min/max 或绝对值比较及结果符号；未给出所有输入类别与选择路径的完整规则。 | 比较选择与符号选择是两部分；必须处理相等、±0、NaN 及异常优先级，不能直接重用 V39 的普通 min/max 候选。 受限E子规则见[V123](#kr55)；仅在各子规则条件成立时适用。 | [GVA-XRANGE]、[GVA-X512N] |
| V95 | `VREDUCEPS/PD/SS/SD`、`VRNDSCALEPS/PD/SS/SD` | U | 可研究按 imm8 缩放、选择舍入、缩放还原，以及 REDUCE 额外的余量计算；本表未提供完整逐 bit 方案。 | 需保留缩放因子、当前/立即舍入模式、异常抑制、特殊值以及各阶段舍入；不能直接由 V40 的 ROUND 行推出，也不能随意改写成数学实数表达式。 受限E子规则见[V124](#kr56)、[V125](#kr57)；仅在各子规则条件成立时适用。 | [GVA-XREDUCE]、[GVA-XRNDSCALE]、[GVA-X512N] |

补充表共 **50 项（V46–V95）：D 3、E 33、U 14**。D/E 仍是有条件的文档候选；新增 U 已按子族列出待完成事项。它们不表示当前工具已经实现或完全没有实现相应指令，也不表示所有 AMD64 扩展已被穷尽。

<a id="vector-u-expansions"></a>

### “暂不支持”向量条目的受限展开规则

本轮复查原表20个基线 U 指令族，以及仅在 SVE/SVE2 路线标为 U 的4个既有 E 指令族。下面新增的是**有明确适用条件的 E 子规则**；原 U 总览保留，用于表示整个指令族及未列出的形式尚没有通用规则。选择时先匹配子规则的源形式和值域/状态合同，匹配失败就回到父项 U，不能只看到同名指令已有 E 就放宽条件。CSV 的 `parent_id` 将这些子规则关联到原条目。

三类条件必须分清：

- **位模式或整数算法展开**：如 shuffle、无进位乘、GF 仿射和浮点分类，使用整数/逻辑操作维护规定结果；仍需明确源宽度、掩码、高位和 flags，但不必借助同名目标专用指令。
- **限定浮点合同的展开**：只在所列值域、舍入及环境条件已经证明时成立。“异常状态不观察”需要沿函数和后继调用证明，包括之后的 `STMXCSR` 等读取；不能为了套用规则而静默忽略原程序的异常、NaN、次正规数或舍入要求。以整数位运算实现浮点选择/分类时，是否需要模拟源异常仍由各行规定。
- **限定访存合同的展开**：必须只访问源实际激活的字节，维护源输出掩码；非临时访问退化成普通访问还需明确允许缓存策略变化。无故障、无重叠等前提不是运行平台自动提供的保证。

下表 E 表示给出了可实现的算法，不代表已经写出、汇编或执行了转换器。SVE2/SVE 列中的“混合”表示宽向量状态与 NEON/标量辅助配合，不能据此宣称存在纯 SVE 快路；涉及这种搬运时仍遵守 V/Z 别名、线程 VL 和 Go 调用边界。所有临时状态、常量、地址和 flags 保存均计入展开。具体分路线和源码依据随相同编号一并列出。

除各行另有定义外，A/B表示Intel语义的数据源顺序：legacy二操作数一般为旧目的/显式源，VEX须按实际编码还原，不能仅按Go文本从左到右绑定。COMI/UCOMI的比较方向在子规则中单独明确。

所有新规则继续使用原 Go 1.26.10 源语法快照及 openEuler Go 1.24.6 目标扩展快照；没有为缺失指令虚构命名语法，也没有将未核对的 `WORD` 编码计为可用路径。该目标扩展快照对应的分支已放弃，这里仅作这些规则的出处；后续新规则不再以它为目标，SVE 落码方式见[鲲鹏向量路线](#kunpeng-vector-routes)。

| 编号 | Go amd64 形式 | 类别 | Go arm64 形式或展开 | 成立条件/不支持原因 | 证据 |
| --- | --- | --- | --- | --- | --- |
| V96 | PSHUFB X1, X0；VPSHUFB 的寄存器源128/256位形式，按128位组展开 | E | 保留组内16字节数据D和控制C；令T=C AND 0x8f，结果R初始为零。固定遍历j=0..15：广播D[j]，产生(T==j)的逐byte谓词，用选择操作把该字节写入R的命中位置。C.bit7为1时T≥128，永不命中；bit4–6已清除。每个128位组单独完成，再按源编码清零/保留高部。 | 父项 V21；仅本行列出的受限形式。源和目的重叠时先快照。每组D放一个Z的低16字节，P只激活16个byte；VL≥128即可。SVE宽度增加不自动把不同128位组的数据混为同一表。这里给出固定16轮E，不宣称比NEON VTBL快。寄存器形式无新增源访存；内存形式另保持源的完整读取范围。 | [GUE-OE-SVE]；[GUE-SDM-PSHUFB]；[GUE-GO-TBL]；[GV-ATV]；[GV-ATTBL]；[GV-LOCAL-V]；[GV-Q] |
| V97 | PCLMULQDQ $imm8, X1, X0；VPCLMULQDQ 的寄存器形式，逐128位组 | E | 先还原Intel语义SRC1/SRC2（legacy为旧X0/X1）；按imm8.bit0选SRC1的qword，bit4选SRC2的qword，得a,b；初始化lo=hi=0。固定64轮i=0..63，m=0−((b>>i)&1)，lo XOR= (a<<i)&m，hi XOR= (i==0 ? 0 : a>>(64−i))&m；全部中间值截为64位。最后按低lo、高hi构造128位结果。这是GF(2)多项式乘积，不做域约简，也不使用普通整数乘加。 | 父项 V44；仅本行列出的受限形式。标量ARM移位会对计数取模，i=0的高半必须单列为0，不能执行a>>64后误取a。输入/输出别名先保护，源flags保持；宽源逐128位组独立，VEX/EVEX高位及掩码按已明确子合同维护。本子规则不要求PMULL硬件。 | [GUE-OE-SVE]；[GUE-GO-INT]；[GUE-SDM-CLMUL]；[GV-XENC]；[GV-ATCRYPTO]；[GV-Q] |
| V98 | AESENC/AESENCLAST/AESDEC/AESDECLAST X1, X0；AESIMC X1, X0 的寄存器形式，软件轮子规则 | E | 按AES的16-byte状态布局处理：加密轮做ShiftRows、S-box、MixColumns、最后异或轮密钥；末轮省MixColumns。解密轮做InvShiftRows、inverse S-box、InvMixColumns、最后异或轮密钥；末轮省InvMixColumns；AESIMC仅做InvMixColumns。可用固定256次扫描：对每个j广播公开S-box[j]（或inverse S-box[j]），按输入byte==j选择，避免以秘密输入索引内存。行置换按state[r,c]=byte[4c+r]，加密取源(r,(c+r) mod4)，解密取源(r,(c−r) mod4)。列混合使用0x11B域中的固定矩阵[02,03,01,01]，后续各行依次向右循环移动1位；逆矩阵首行为[0e,0b,0d,09]，后续各行同样向右循环移动1位，域乘由8轮shift/XOR展开。 | 父项 V42；仅本行列出的受限形式。这是单轮指令效果，不能调用完整AES加密并额外添加初始轮密钥。必须保留状态字节布局与密钥异或位置；输入/目的别名先快照。仅数据语义E：固定扫描避免秘密相关查表地址，但不据此宣称完整侧信道安全或性能优势。无AES扩展也可执行；普通内存源形式另维持完整读取范围。 | [GUE-OE-SVE]；[GUE-GO-INT]；[GUE-SDM-AESENC]；[GUE-SDM-AESDEC]；[GUE-GO-SBOX]；[GUE-FIPS-AES]；[GV-XENC]；[GV-AES]；[GV-Q] |
| V99 | AESKEYGENASSIST $imm8, X1, X0；VAESKEYGENASSIST 的寄存器形式，软件S-box子规则 | E | 对输入dword1、dword3的每个byte应用前述固定扫描S-box，得到u、v；低到高四个dword输出u、ROR32(u,8) XOR zeroExtend(imm8)、v、ROR32(v,8) XOR zeroExtend(imm8)。按32位位模式解释ROR，不照抄采用大端word表示的Go AES rotw方向。 | 父项 V69；仅本行列出的受限形式。无需AES扩展；只读取这两个word的值，但若源为内存仍不能缩减指令规定的完整128位源读取。源别名、legacy高部保留/VEX清高部按原规则；固定扫描的成本和侧信道合同需单独评估。 | [GUE-OE-SVE]；[GUE-GO-INT]；[GUE-SDM-KEYGEN]；[GUE-GO-SBOX]；[GVA-XKEYGEN]；[GV-AES]；[GV-ATTBL]；[GVA-ARMINT]；[GVA-QKEYGEN] |
| V100 | SHA256RNDS2 X0, X1, X2 的寄存器形式 | E | 先快照全部输入；按dword低到高取X1=(F,E,B,A)、旧X2=(H,G,D,C)，X0低两个dword为WK0、WK1。连续两轮模2^32：T1=H+Σ1(E)+Ch(E,F,G)+WK；T2=Σ0(A)+Maj(A,B,C)，其中Σ1=ROR6 XOR ROR11 XOR ROR25，Σ0=ROR2 XOR ROR13 XOR ROR22，Ch=(E&F) XOR (~E&G)，Maj=(A&B) XOR (A&C) XOR (B&C)。同时更新(A,B,C,D,E,F,G,H)=(T1+T2,A,B,C,D+T1,E,F,G)。两轮后X2低到高写(F2,E2,B2,A2)，其他源保持。 | 父项 V43；仅本行列出的受限形式。这里WK已经包含轮常量与消息之和，不能再添加常量；两次更新须同时语义，不能覆盖尚未读取状态。仅此SHA256两轮子形式升级E；SHA1RNDS4、消息调度等父族形式仍需独立规则。源指令不改x86算术flags，目标使用非置标志运算或保存状态；不新增SHA硬件要求。 | [GUE-OE-SVE]；[GUE-GO-INT]；[GUE-X-EXTRA]；[GUE-SDM-SHA256]；[GUE-GO-SHA256]；[GV-XEXTRA]；[GV-ATCRYPTO]；[GV-Q] |
| V101 | PCMPESTRI/PCMPESTRM $imm, X1, X2，imm为0或64；对应VEX.128形式 | E | 限unsigned-byte、equal-any、positive polarity。Go第二个向量X2为A，X1为B；普通编码长度分别来自signed EAX/EDX。先符号扩展到64位再取绝对值并截到16，得LA/LB（避免INT32_MIN取绝对值溢出）。对j=0..15令r[j]=(j<LB) AND OR_{i<LA}(A[i]==B[j])。I形式把r最小置位位置（imm0）或最大置位位置（imm64）写ECX，无位则16，清RCX高32位；M形式imm0把16位r零扩至XMM0，imm64把每bit扩为0xff/0x00 byte。CF=(r!=0)，ZF=(LB<16)，SF=(LA<16)，OF=r[0]，AF=PF=0。 | 父项 V62；仅本行列出的受限形式。只列0/64控制字、普通32位长度编码和寄存器源；REX.W长度、word/ranges/equal-each/equal-ordered/负极性仍属父U。长度0不代表源内存无需读取；若另扩内存子形式须读完整16字节并处理故障合同。输入X0别名要先快照；legacy/VEX的XMM0高部行为不同。专用flags不能直接使用目标最后一次CMP的NZCV。 | [GUE-SDM-PCMP]；[GUE-SDM-PCMPESTR]；[GUE-GO-PCMP]；[GUE-X-EXTRA]；[GUE-OE-SVE]；[GUE-GO-INT]；[GVA-XPCMP]；[GVA-QPCMP] |
| V102 | PCMPISTRI/PCMPISTRM $imm, X1, X2，imm为0或64；对应VEX.128形式 | E | 输入顺序仍A=X2、B=X1；分别找最低零byte位置作为LA/LB，无零则16，零byte自身无效。之后采用前述positive equal-any的r与索引/掩码输出。CF=(r!=0)，ZF=(B中存在零byte)，SF=(A中存在零byte)，OF=r[0]，AF=PF=0。 | 父项 V63；仅本行列出的受限形式。只列unsigned-byte、equal-any、positive的0/64子集。不能用EAX/EDX长度；不能把固定128位操作改成遇零即停止访存的C字符串扫描。源寄存器快照、XMM0/RCX写回、VEX高部和专用flags按显式规则。其他控制字仍留父U。 | [GUE-SDM-PCMP]；[GUE-SDM-PCMPISTR]；[GUE-GO-PCMPISTR]；[GUE-X-EXTRA]；[GUE-OE-SVE]；[GUE-GO-INT]；[GVA-XPCMP]；[GVA-QPCMP] |
| V103 | VGF2P8AFFINEQB $imm8, Zmatrix, Zdata, Kmask, Zdst 的EVEX寄存器形式；相应X/Y形式 | E | 按每8个数据byte复用对应matrix qword。对每个数据byte x和每个输出位i=0..7，y.bit[i]=parity(matrix.byte[7−i] AND x) XOR imm8.bit[i]；parity是8位popcount的低bit。明确是matrix.byte[7−i]，不是byte[i]或矩阵转置。为每组广播该矩阵byte，按byteAND、逐byte位计数/异或折叠、取低bit、左移i并OR累计，最后合并源K掩码与旧目的。 | 父项 V89；仅本行列出的受限形式。Go第一向量源为矩阵，第二向量源为数据；寄存器源输入按位快照。Kmask每bit对应一个输出byte，未激活按实际merge/zero编码维护，高VL之外按EVEX清零。只列寄存器形式；该族内存形式不提供普通EVEX故障抑制，不能按mask缩减矩阵读取，也不能盲套gather规则。 | [GUE-SDM-AFFINE]；[GUE-GO-GFNI]；[GUE-OE-SVE]；[GUE-GO-INT]；[GVA-XGFNI] |
| V104 | VGF2P8AFFINEINVQB $imm8, Zmatrix, Zdata, Kmask, Zdst 的EVEX寄存器形式；相应X/Y形式 | E | 先对每个数据byte x在约简多项式0x11B的GF(2^8)内求x^254：重复平方得到x^2,x^4,...,x^128，再乘这7项，乘法采用V88的固定8轮shift/XOR域算法；因为指数为正，x=0自然得0。再对求逆结果执行前述affine的matrix.byte[7−i] parity和imm8异或；不是先affine再求逆。 | 父项 V89；仅本行列出的受限形式。复用affine寄存器子规则的K掩码、alias和高部合同。逆元0明确为0；此数据语义展开不要求GFNI/AES扩展，开销较大。所有中间值截为byte，约简必须是0x11B，不可使用普通整数模除或无约简PMUL。内存fault suppression、广播形式不在此子规则内。 | [GUE-SDM-AFFINEINV]；[GUE-SDM-AFFINE]；[GUE-GO-GFNI]；[GUE-OE-SVE]；[GUE-GO-INT]；[GVA-XGFNI] |
| V105 | ADDPS/ADDPD/ADDSS/ADDSD及SUB*/MUL*/DIV*/SQRT*的寄存器源legacy/合法VEX形式；有限正常数合同 | E | 逐lane以原32/64位精度执行FADDS/FADDD、FSUBS/FSUBD、FMULS/FMULD、FDIVS/FDIVD、FSQRTS/FSQRTD，再重建源写回范围。Go非交换形式为FSUBS F右,F左,F结果和FDIVS F除数,F被除数,F结果；不能反转来源。标量只计算低元素并保留/合并其余元素。 | 父项 V38；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 除法分母非零；sqrt参数非负，允许-0并保留其符号。近似倒数/近似rsqrt不在此条内。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-ADD]；[GUF-AARITH]；[GV-XN]；[GV-ATV]；[GV-ATMIN]；[GV-Q] |
| V106 | VFMADD132/213/231PS/PD/SS/SD 的无掩码VEX寄存器形式；有限正常数合同 | E | 解码后令A=旧目的，B=Intel SRC2，C=SRC3；132为A*C+B，213为B*A+C，231为B*C+A。每lane用一次FMADDS/FMADDD的fused操作只舍入一次；Go形式FMADDS F乘数2,F加数,F乘数1,F结果。不能拆为FMUL加FADD，也不把原加法/乘法合并成FMA。 | 父项 V38；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 保留旧目的在计算中的输入角色及标量形式未写元素；此条不包含负乘加、交替加减FMA或AVX-512变体。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-FMA]；[GUF-AFMA]；[GUF-AFMATEST]；[GV-XN]；[GV-ATV]；[GV-ATMIN]；[GV-Q] |
| V107 | MINPS/MINPD/MINSS/MINSD、MAX* 的legacy/合法VEX寄存器形式；值结果合同 | E | 以32/64位整数读取IEEE位模式；绝对值位abs=x&~signMask，abs>InfBits判NaN，abs==0判±0；非NaN顺序键key(x)=负号时~x，否则x xor signMask，按无符号比较。 对MIN：仅在两源均非NaN、不是一对±0且A<B时选A，否则逐位选B；MAX将条件改为A>B。等值、任一NaN、±0平手都选第二逻辑源B，连B的SNaN payload和signaling位也原样保留。 | 父项 V39；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 输入不含次正规数；允许±0、无穷大与QNaN/SNaN。源异常屏蔽且MXCSR异常状态不被观察；不实现未屏蔽NaN异常。该整数选择不会新增FP异常，也不能据此认为原异常副作用已保留。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-MIN]；[GUF-I-MAX]；[GV-XN]；[GV-Q] |
| V108 | CMPPS/CMPPD/CMPSS/CMPSD；合法VEX对应形式的imm=0…7寄存器形式 | E | 以32/64位整数读取IEEE位模式；绝对值位abs=x&~signMask，abs>InfBits判NaN，abs==0判±0；非NaN顺序键key(x)=负号时~x，否则x xor signMask，按无符号比较。 u=任一NaN；eq=非u且(位模式相等或两源都是零)；lt=非u且非双零且key(A)<key(B)。imm0…7依次为eq、lt、lt或eq、u、非eq、非lt、非(lt或eq)、非u，结果按元素生成全1或全0，再按标量/向量写回。 | 父项 V39；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 源DAZ=0，所有源FP异常屏蔽且MXCSR异常标志不被观察；可包含次正规数、NaN和±0。signaling/quiet谓词的异常差别未模拟，VEX imm8…31及EVEX输出K形式另立规则。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-CMP]；[GV-XN]；[GV-Q] |
| V109 | COMISS/COMISD/UCOMISS/UCOMISD 的寄存器形式；屏蔽异常的flags结果合同 | E | 明确源序：COMISS X1, X2 比较X2.low与X1.low，令A=第二Go源、B=第一Go源；UCOMI/SD同理。以32/64位整数读取IEEE位模式；绝对值位abs=x&~signMask，abs>InfBits判NaN，abs==0判±0；非NaN顺序键key(x)=负号时~x，否则x xor signMask，按无符号比较。 只比较源低标量，得到u/eq/lt。显式写软件x86 flags：ZF=u或eq，PF=u，CF=u或lt，OF=SF=AF=0，其他flags保持；有序大于时ZF/PF/CF全0。不要把ARM FCMP的NZCV逐位当成这三个x86 flags。 | 父项 V39；仅本行列出的受限形式。源DAZ=0，invalid/denormal等源异常均屏蔽且MXCSR异常标志不被观察；允许NaN及次正规数。源若产生未屏蔽异常不会更新EFLAGS，故不在本条合同；所有后续flags消费者须使用同一软件表示。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-COMI]；[GUF-I-UCOMI]；[GUF-GO-COMI-ORDER]；[GV-XN]；[GV-Q] |
| V110 | CVTTPS2PL/CVTTPD2PL、CVTTSS2SL/SQ、CVTTSD2SL/SQ及合法VEX对应形式；有效整数范围 | E | 逐lane提取FP位模式至F临时寄存器，32位整数目标用FCVTZSSW/FCVTZSDW，64位目标用FCVTZSS/FCVTZSD，分别表示single/double输入。结果向零截断；按packed整数、GPR32位清高或64位写回，并补源规定的目标剩余部分。 | 父项 V40；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 每个输入为有限正常数或±0，且在[-2^(n-1),2^(n-1))内，n为目标有符号整数宽度；该充分条件避免x86 indefinite与ARM饱和值差异。两端异常屏蔽、FP状态不观察；不处理NaN/无穷/溢出或AVX-512无符号转换。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-CVTT]；[GUF-I-CVTTSD]；[GUF-ACVT]；[GV-XN]；[GV-XENC]；[GV-Q] |
| V111 | CVTPL2PS/CVTPL2PD、CVTSL2SS/SD、CVTSQ2SS/SD及合法VEX对应形式；signed integer→FP | E | 先按源32/64位有符号数读取。int32→float32/64用SCVTFWS/SCVTFWD；int64→float32/64用SCVTFS/SCVTFD，再按源目标lane布局插回。不要把源位模式直接FMOV当成数值转换。 | 父项 V40；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 两端固定round-to-nearest ties-to-even且精度异常屏蔽、FP状态不观察；32/64位整数可任意取值（均不导致float32/64数值溢出）。此条不覆盖unsigned转换、MMX源及受动态MXCSR舍入影响的其他合同。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-I2F]；[GUF-AI2F]；[GV-XN]；[GV-XENC]；[GV-Q] |
| V112 | ROUNDPS/ROUNDPD/ROUNDSS/ROUNDSD及VEX对应形式；imm[2]=0、有限正常输入 | E | 逐lane按imm[1:0]选择00 FRINTNS/ND（最近偶数），01 FRINTMS/MD（负无穷），10 FRINTPS/PD（正无穷），11 FRINTZS/ZD（向零）。结果仍是同精度浮点数；保留负零、标量合并和高部状态。 | 父项 V40；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 输入为有限正常数或有符号零；所有FP异常屏蔽且状态不观察，所以imm[3]的precision报告差异不可观察。imm[2]=1读取MXCSR当前舍入、NaN quieting和DAZ次正规输入不在本条合同。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-ROUND]；[GUF-AROUND]；[GV-XN]；[GV-XENC]；[GV-Q] |
| V113 | ADDSUBPS/ADDSUBPD、VADDSUBPS/VADDSUBPD 的寄存器形式；有限正常数合同 | E | 以逻辑元素下标从0起，偶数元素执行A[i]-B[i]，奇数元素执行A[i]+B[i]；用FSUBS/D与FADDS/D逐lane展开并写回。每个128位源块保留同一分组与来源，不能交换被减数或只按目标VL重新安排。 | 父项 V66；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-ADDSUB]；[GUF-AARITH]；[GVA-XADDSUB]；[GVA-QADDSUB]；[GV-ATMIN] |
| V114 | HADDPS/HADDPD/HSUBPS/HSUBPD及对应VEX形式；有限正常数合同 | E | 每个128位块独立，PS输出[A0±A1,A2±A3,B0±B1,B2±B3]，PD输出[A0±A1,B0±B1]，+为HADD，-为HSUB。用固定索引提取、FADD/FSUB和插入；VEX256重复两块，不能改成全VL归约。 | 父项 V67；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 每个pair只做原指令规定的一次运算；不重新结合其他块或其他源。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-HADD]；[GUF-I-HSUB]；[GVA-XFPHORIZ]；[GV-Q]；[GV-ATMIN] |
| V115 | DPPS/DPPD、VDPPS/VDPPD 的合法寄存器形式；有限正常数合同 | E | 每128位块按imm高位选择乘积；未选乘积直接置+0，不执行该乘法。PS依次舍入各p0…p3，再固定求t01=round(p0+p1)、t23=round(p2+p3)、r=round(t01+t23)；PD为round(p0+p1)。按imm低位把r或+0写入目标lane。用FMUL+FADD，禁止合并FMA或改变归约树；VDPPS256每块独立。 | 父项 V68；仅本行列出的受限形式。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 DPPD只有2个有效乘积选择位和2个结果选择位；保留立即数的实际有效位。NaN传播、非正规数、异常状态与未屏蔽陷阱仍属父U范围。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-DPPD]；[GUF-I-DPPS]；[GVA-XDOT]；[GVA-QDOT] |
| V116 | EVEX VMOVDQU32/VMOVDQU64 的寄存器复制及普通内存load/store，含合法merge/zero形式 | E | 先按32/64位元素把K的bit i映射为有效lane；寄存器复制用选择源/旧目的/零，load只读active lane后选择旧目的或零，store只写active lane；最后清除寄存器目的的逻辑VL以上状态。源与目的别名时先保存所需输入。 | 父项 V37；仅本行列出的受限形式。有效地址和active元素访问均不故障，无MMIO/并发可观察中间过程；store不支持零掩码写0、也不改变源寄存器。K0无mask语义须按编码解析，不能当普通全零K。不能全宽load后blend。只覆盖32/64位move，不涵盖通用EVEX算术、SAE或rounding。 | [GUX-EVEX-MOVE]；[GUX-EVEX-MOVE-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GV-X512]；[GV-LOCAL-512]；[GV-Q] |
| V117 | MOVNTO/MOVNTPD/MOVNTPS、MOVNTDQA 及相应已解码VEX形式；普通私有RAM的值合同 | E | 先保留源所需对齐检查前提，再按逻辑16/32字节范围普通load/store；load维护legacy保留或VEX清高位；store不修改输入。宽向量分片及状态维护使整族为E。 | 父项 V61；仅本行列出的受限形式。部署合同明确允许放弃non-temporal缓存提示，仅观察私有、普通可缓存RAM最终值；无WC/UC/MMIO/持久化要求、无并发观察及依赖该访问的特殊排序。不能因此删除原fence；同步/发布必须另按整体合同适配。排除MMX MOVNTQ和未逐编码核对的EVEX形式；未满足此合同则仍U。 | [GUX-NONTEMP]；[GUX-NONTEMP-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GVA-XNT]；[GV-XA]；[GV-ATMEM] |
| V118 | VPSCATTERDD/DQ/QD/QQ 的合法K1–K7形式；无故障、不重叠的普通内存 | E | 保存完整源向量、索引和初始K；按j递增，对active bit j计算base+signExtend(index_j)×scale+disp，精确写4或8字节；每次完成清该mask bit，正常完成后整个K清0。DQ使用32位索引配64位数据；QD使用64位索引配32位数据，lane数按索引/数据较宽一方决定。 | 父项 V81；仅本行列出的受限形式。所有active地址有效且写入不故障，目标之间不重叠、无并发/MMIO/代码自修改；地址规模、溢出与源寻址模式已证明。禁止K0和EVEX.Z。不承诺异常发生时的部分完成/重启。仅整数scatter；浮点scatter位拷贝形式可再逐编码补，不能直接视为本行覆盖。 | [GUX-SCATTER]；[GUX-SCATTER-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GVA-XSCATTER]；[GVA-X512N] |
| V119 | VFPCLASSPSX/Y/Z、VFPCLASSPDX/Y/Z 的寄存器源和目的K形式 | E | 按原始IEEE位模式提取sign、exp、fraction及quiet位。imm8 bits0..7依次选择qNaN、+0、−0、+Inf、−Inf、subnormal、负有限非零、sNaN；任一被选类别命中则置结果bit i。已知DAZ=1时exp=0的fraction按0分类且保留sign；DAZ=0时负subnormal同时命中bit5与bit6。结果再与输入writemask相与，inactive及KL以上K位均清0。全程整数操作，无FP异常。 | 父项 V90；仅本行列出的受限形式。使用已维护的源DAZ常量/状态，不读取或猜测目标FPCR替代它。PS quiet位22，PD quiet位51；目的不是全1/0向量。只覆盖packed寄存器；需要维护输入K与输出K别名先读后写。其余共用写回与flags合同。 | [GUX-FPCLASS]；[GUX-FPCLASS-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-FPCLASS-DP]；[GVA-XFPCLASS]；[GVA-X512N] |
| V120 | VFIXUPIMMPS 的packed寄存器形式，imm8=0且active response属于受限集合 | E | Go源序为 VFIXUPIMMPS $0, T, X, K, D：第一向量源T是控制表，第二向量源X是分类输入，D是读改写目的。先保存旧目的D、输入X与每lane控制dword T。DAZ=0时按优先级把X分类为qNaN、sNaN、零、+1、−Inf、+Inf、负数、其余正数，索引j=0..7；取r=(T>>(4j)) AND 15。支持r=0保留D、1返回X、4/5返回−/+Inf、6按X.sign返回Inf、7/8返回−/+0、9/10返回−/+1、11返回0.5、12返回90.0、14/15返回±最大有限float32；用常量位模式选择，不执行FP算术。 | 父项 V91；仅本行列出的受限形式。限定imm8=0，不请求IE/ZE报告；DAZ明确为0；每个active lane选出的r必须属于{0,1,4,5,6,7,8,9,10,11,12,14,15}。r=2/3的NaN构造及r=13的PI/2常量未在此规则闭环，PD/SS/SD也不外推。inactive按merge/zero，高部清零，旧目的和输入别名先保存。 | [GUX-FIXUP]；[GUX-FIXUP-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GVA-XFIXUP]；[GVA-X512N] |
| V121 | VGETEXPPS/VGETEXPPD 的packed寄存器形式；active输入为有限非零正规数 | E | PS取exp=(u>>23) AND 255并算n=exp−127；PD取exp=(u>>52) AND 2047并算n=exp−1023。输出是n的IEEE浮点编码而非整数位模式：n=0输出+0；否则a=abs(n)、k=floor(log2(a))，结果sign来自n，指数k+bias，fraction=(a−2^k)<<(F−k)，F=23/52。n范围小，转换精确，无舍入/浮点状态依赖。 | 父项 V92；仅本行列出的受限形式。仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 active必须exp既非0也非全1；零、subnormal、Inf/NaN以及IE/DE传播仍在父U范围。 | [GUX-GETEXP]；[GUX-GETEXP-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-GETEXP-DP]；[GVA-XGETEXP]；[GVA-X512N] |
| V122 | VGETMANTPS/VGETMANTPD 的packed寄存器形式；正规数，imm8低4位且bit3=0 | E | F=23/52，B=127/1023，保留fraction f。sign=(imm8.bit2?0:source.sign)。interval=imm8 AND 3：0用指数B；1在(source.exp−B)为奇数时用B−1否则B；2用B−1；3在f最高位为1时用B−1否则B。拼接sign、所选指数和原f，得到[1,2)、相应奇偶区间、[0.5,1)或[0.75,1.5)的规范化结果。 | 父项 V93；仅本行列出的受限形式。仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 active输入有限非零正规数，imm8.bit3=0避免负数触发invalid；允许bit2选择正号/原符号。非正规归一化、特殊值和bit3=1负数异常仍U。 | [GUX-GETMANT]；[GUX-GETMANT-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-GETMANT-DP]；[GVA-XGETMANT]；[GVA-X512N] |
| V123 | VRANGEPS/VRANGEPD 的packed寄存器形式；有限非零正规数且两源绝对值不等 | E | Go源序为 VRANGEPS/PD $imm, B, A, K, D：A为Intel SRC1，B为SRC2，符号控制00取A的符号。把原IEEE位模式u映射成无符号有序键key：负数取按元素位宽NOT(u)，非负取u XOR signMask。imm8低2位0/1按key选数值min/max，2/3按清sign的位模式选abs-min/abs-max。随后imm8 bits3:2=0取语义SRC1的sign、1取所选值sign、2清sign、3置sign；与所选幅度组合。无需FP比较。 | 父项 V94；仅本行列出的受限形式。仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 imm8高4位为0；两源绝对值不同排除零/等幅反号特殊表；源码中Go两个向量源须先还原Intel SRC1/SRC2关系。NaN、非正规、等幅特例与异常优先级仍U。 | [GUX-RANGE]；[GUX-RANGE-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GVA-XRANGE]；[GVA-X512N] |
| V124 | VRNDSCALEPS/VRNDSCALEPD 的packed寄存器形式；imm8.bit2=0、bit3=1，正规数或±0 | E | 令signBit为源符号位，数值符号s=(-1)^signBit。将非零输入写为s×m×2^(e−F)，F=23/52，m=2^F+fraction，e=exp−bias，M=imm8>>4。令d=F−e−M。d≤0说明已在2^(−M)网格上，原位返回（避免FP先乘2^M溢出）；d>0求q=floor(m/2^d)、r=m mod 2^d。按imm低2位决定是否q加1：RNE为r>半格或等半格且q奇；RD为负且r非0；RU为正且r非0；RZ不加。把s×(q+inc)×2^(−M)精确编码，结果零保留输入sign。d>F+1单独处理q=0，不执行超寄存器宽度的移位；输入±0原样返回。 | 父项 V95；仅本行列出的受限形式。仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 M=0..15，源无NaN/Inf/subnormal；SPE=1使精度异常不需补报，RS=0不依赖未知MXCSR.RC。若RS=1、SPE=0或要求特殊值异常，继续父U。整数编码保持无界指数缩放定义，不可普通FP乘法替代。 | [GUX-RNDSCALE]；[GUX-RNDSCALE-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-RNDSCALE-DP]；[GVA-XREDUCE]；[GVA-XRNDSCALE]；[GVA-X512N] |
| V125 | VREDUCEPS/VREDUCEPD 的packed寄存器形式；imm8=(M<<4)+8，RNE且SPE=1 | E | 令signBit为源符号位，数值符号s=(-1)^signBit。输入有限正规数写为s×m×2^(e−F)，F=23/52，M=0..15，d=F−e−M。d≤0时已在网格上，结果+0；d>F+1时abs(x)<半格，结果原x；其余令q=m>>d、r=m AND (2^d−1)，b=(r>2^(d−1))或(r=半格且q奇)。计算有符号整数h=s×(r−b×2^d)，结果精确为h×2^(e−F)，用CLZ正规化并拼IEEE位模式；h=0及输入±0一律+0。中间h至多F+1位，非零结果在此合同内可精确表示，无需FP缩放或减法。 | 父项 V95；仅本行列出的受限形式。仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 只覆盖RNE、立即控制RS=0和SPE=1；输入限正规数或±0。其他舍入、subnormal、NaN/Inf及需要异常报告仍U。+0规则来自REDUCE的Table5-27，与RNDSCALE保留零sign不同。 残差分支e≥−M−1，非零PS/PD结果分别至少为2^-39/2^-68，均为正规数，因此本合同无需subnormal结果编码。 | [GUX-REDUCE]；[GUX-REDUCE-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-REDUCE-ZERO]；[GVA-XREDUCE]；[GVA-XRNDSCALE]；[GVA-X512N] |

以下原 U 范围仍保留；子规则给出的 E 不等于该指令族所有编码都已覆盖。

| 原条目 | 新增受限规则 | 继续保留的边界 |
| --- | --- | --- |
| 父项 V21 | [V96](#kr28) | 补齐命名SVE展开；仍按128位组和所列寄存器形式匹配，不据此获得全VL表查找或性能保证。 |
| 父项 V37 | [V116](#kr48) | 通用EVEX算术、所有广播/异常/舍入组合仍未闭环。 |
| 父项 V38 | [V105](#kr37)、[V106](#kr38) | 近似倒数/rsqrt、任意特殊值、全部FMA变体及可观察异常/动态环境仍U。 |
| 父项 V39 | [V107](#kr39)、[V108](#kr40)、[V109](#kr41) | 未屏蔽异常、异常标志可观察、未列谓词及EVEX形式仍U。 |
| 父项 V40 | [V110](#kr42)、[V111](#kr43)、[V112](#kr44) | 无效/超界转换、未列类型转换、动态MXCSR以及LDMXCSR/STMXCSR整体状态迁移仍U。 |
| 父项 V41 | 无；保留U | 本轮未给x87子规则：80位扩展精度、寄存器栈、控制字/状态字及MMX别名不能降成普通64位浮点。 |
| 父项 V42 | [V98](#kr30) | 补齐不依赖AES扩展的软件轮；不承诺自动保留任意额外时序或侧信道合同。 |
| 父项 V43 | [V100](#kr32) | 仅SHA256RNDS2；SHA1轮和消息调度等其他形式仍U。 |
| 父项 V44 | [V97](#kr29) | 补齐不依赖PMULL的移位异或算法；未解析的EVEX状态/内存形式不能直接套用。 |
| 父项 V61 | [V117](#kr49) | 未获允许的缓存策略降级、特殊内存、并发/排序、MMX及未列EVEX形式仍U。 |
| 父项 V62 | [V101](#kr33) | 除unsigned-byte、positive equal-any、imm=0/64以外的模式和REX.W长度仍U。 |
| 父项 V63 | [V102](#kr34) | 除所列implicit-length equal-any子集以外的模式仍U。 |
| 父项 V66 | [V113](#kr45) | 未满足浮点值域/舍入/异常合同的交替加减仍U。 |
| 父项 V67 | [V114](#kr46) | 未满足合同的水平浮点操作、任意重结合仍U。 |
| 父项 V68 | [V115](#kr47) | NaN传播、次正规数、异常状态及改变原求值树不由受限点积规则覆盖。 |
| 父项 V69 | [V99](#kr31) | 补齐软件SubWord；按源形式维护完整读取与高位写回。 |
| 父项 V81 | [V118](#kr50) | 重叠地址、故障部分完成/重启、浮点scatter及未列编码仍U。 |
| 父项 V89 | [V103](#kr35)、[V104](#kr36) | 此处仅寄存器形式；内存读取、广播及故障语义仍需另列。 |
| 父项 V90 | [V119](#kr51) | 已给packed寄存器分类；标量合并、内存/broadcast等未列形式仍U。 |
| 父项 V91 | [V120](#kr52) | 仅PS、imm=0和已列response；其余response、PD/SS/SD、异常控制仍U。 |
| 父项 V92 | [V121](#kr53) | 零、次正规数、Inf/NaN、标量合并和未列访存/异常形式仍U。 |
| 父项 V93 | [V122](#kr54) | 特殊输入、bit3=1负数异常、标量合并和未列形式仍U。 |
| 父项 V94 | [V123](#kr55) | NaN、次正规数、等幅/零特例及未列异常/标量形式仍U。 |
| 父项 V95 | [V124](#kr56)、[V125](#kr57) | 动态舍入、未列特殊值/异常、标量形式及REDUCE其他舍入模式仍U。 |

### 本轮受限展开证据

Intel链接沿用2024-12固定版SDM，页号为物理PDF页；这些算法依据所引Operation推导，Go源码负责确认命名、操作数和布局。源码/手册核对与执行等价验证分开，本轮未运行新汇编。

[GUE-OE-SVE]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/internal/obj/arm64/sve.md "已读取：固定openEuler源码，ZDUP/ZCMPEQ/ZSEL/ZCNT及整数逻辑移位"
[GUE-SDM-PSHUFB]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1157 "已读取：PSHUFB/VPSHUFB，PDF1157–1159页"
[GUE-GO-TBL]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L162 "已读取原文档引用：NEON VTBL编码样例"
[GUE-GO-INT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/anames.go#L25 "已读取：Go ARM64标量整数与NEON命名表"
[GUE-SDM-CLMUL]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=982 "已读取：PCLMULQDQ选半与无进位乘法Operation，PDF982–985页"
[GUE-SDM-AESENC]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=165 "已读取：AESENC，PDF165–166页；AESENCLAST171–172页"
[GUE-SDM-AESDEC]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=153 "已读取：AESDEC，PDF153–154页；AESDECLAST159–160页；AESIMC177页"
[GUE-GO-SBOX]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/crypto/internal/fips140/aes/const.go#L39 "已读取：sbox0/sbox1的公开固定表"
[GUE-FIPS-AES]: https://nvlpubs.nist.gov/nistpubs/FIPS/NIST.FIPS.197-upd1.pdf "已读取：NIST FIPS197 2023更新，State/ShiftRows/MixColumns/S-box规范"
[GUE-SDM-KEYGEN]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=178 "已读取：AESKEYGENASSIST/VEX写回，PDF178–179页"
[GUE-X-EXTRA]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc_extra.s#L239 "已读取：SHA256RNDS2/PCMP VEX编码形式"
[GUE-SDM-SHA256]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1371 "已读取：SHA256RNDS2完整输入布局与两轮Operation，PDF1371–1372页"
[GUE-GO-SHA256]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/crypto/internal/fips140/sha256/sha256block.go#L102 "已读取：Go SHA256轮函数，作为布尔函数/旋转的交叉依据；不替代Intel指令布局"
[GUE-SDM-PCMP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=738 "已读取：Intel SDM 2024-12，PCMPESTR/PCMPISTR控制字、比较有效性和输出选择，PDF738–742页"
[GUE-SDM-PCMPESTR]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=994 "已读取：PCMPESTRI/M长度、结果及flags，PDF994–997页"
[GUE-GO-PCMP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L3468 "已读取：Go PCMPESTR*源序及无REX.W编码"
[GUE-SDM-PCMPISTR]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1007 "已读取：PCMPISTRI/M隐式有效性与flags，PDF1007–1010页"
[GUE-GO-PCMPISTR]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L3540 "已读取：Go PCMPISTR*源序和编码"
[GUE-SDM-AFFINE]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=591 "已读取：GF2P8AFFINEQB位序、qword复用及不抑制内存故障，PDF591–592页"
[GUE-GO-GFNI]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/gfni_avx512f.s#L202 "已读取：Go EVEX GFNI操作数顺序"
[GUE-SDM-AFFINEINV]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=588 "已读取：GF2P8AFFINEINVQB，0x11B、多项式逆元0与位序，PDF588–590页"
[GUF-ANAMES]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/anames.go#L136 "Go 1.26.10 scalar FP命名"
[GUF-AENC]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s#L534 "转换/舍入/位模式搬运的编码样例"
[GUF-OENAMES]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/internal/obj/arm64/anames.go "openEuler同名标量FP及SVE整数命名"
[GUF-XNAMES]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/anames.go#L172 "Go amd64转换等源拼写"
[GUF-I-ADD]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=139 "Intel ADDPS，PDF139–141页；正常数逐元素与写回"
[GUF-AARITH]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/asm7.go#L4427 "Go FP算术源次序编码"
[GUF-I-FMA]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1716 "Intel VFMADD132/213/231PS，PDF1716–1723页"
[GUF-AFMA]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/asm7.go#L3718 "Go FMA Rm,Ra,Rn,Rd编码顺序"
[GUF-AFMATEST]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L262 "Go FMADDS/FMADDD编码例"
[GUF-I-MIN]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=763 "Intel MINPS，PDF763–765页：第二源NaN/零优先与Operation"
[GUF-I-MAX]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=752 "Intel MAXPS，PDF752–754页：第二源选择"
[GUF-I-CMP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=295 "Intel CMPPS，PDF295–303页：8个legacy谓词、32个VEX谓词及Operation"
[GUF-I-COMI]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=322 "Intel COMISS，PDF322–324页：ZF/PF/CF与OF/AF/SF"
[GUF-I-UCOMI]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1464 "Intel UCOMISS，PDF1464–1466页：masked invalid与flags写回"
[GUF-GO-COMI-ORDER]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1326 "Go COMISS源序：ModRM.reg对应第二Go源；UCOMISS另见同文件5830行"
[GUF-I-CVTT]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=418 "Intel CVTTPS2DQ，PDF418–420页：截断与invalid indefinite"
[GUF-I-CVTTSD]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=422 "Intel CVTTSD2SI，PDF422–424页：32/64位结果"
[GUF-ACVT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/asm7.go#L6172 "FCVTZSS/SD与W目标的编码区别"
[GUF-I-I2F]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=379 "Intel CVTDQ2PS，PDF379–381页：整数数值转换与舍入"
[GUF-AI2F]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/asm7.go#L6196 "SCVTF输入宽度与目标精度编码"
[GUF-I-ROUND]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1320 "Intel ROUNDPS/ROUNDSD，PDF1320–1323页：imm位和返回FP数值"
[GUF-AROUND]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s#L620 "FRINTN/M/P/Z的single/double具体编码"
[GUF-I-ADDSUB]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=146 "Intel ADDSUBPD/PS，PDF146–150页：偶减奇加Operation"
[GUF-I-HADD]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=598 "Intel HADDPS，PDF598–602页：两源结果布局"
[GUF-I-HSUB]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=607 "Intel HSUBPS，PDF607–610页：pair相减与布局"
[GUF-I-DPPD]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=446 "Intel DPPD，PDF446–447页：两乘积与输出mask"
[GUF-I-DPPS]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=448 "Intel DPPS，PDF448–450页：固定二级相加树和乘积抑制"
[GUX-EVEX-MOVE]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=791 "Intel SDM 2024-12，物理PDF 791–795页，VMOVDQU32/64 Operation"
[GUX-EVEX-MOVE-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L2542 "Go1.26.10源指令编码样例"
[GUX-ARM-INT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/anames.go "Go1.26.10整数逻辑/移位/CLZ/选择助记符"
[GUX-ARM-LANE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L702 "Go1.26.10 VMOV逐元素提取与插入"
[GUX-OE-BITS]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/internal/obj/arm64/sve.md#L22 "固定openEuler SVE逻辑、比较、移位、ZCLZ与ZSEL；仅所列形式"
[GUX-NONTEMP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=833 "Intel SDM 2024-12，物理PDF 833–842页，MOVNTDQ/DQA/I/PD/PS"
[GUX-NONTEMP-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2638 "Go1.26.10源指令编码样例"
[GUX-SCATTER]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2116 "Intel SDM 2024-12，物理PDF 2116–2119页，VPSCATTER说明与Operation"
[GUX-SCATTER-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L4393 "Go1.26.10源指令编码样例"
[GUX-FPCLASS]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1847 "Intel SDM 2024-12，物理PDF 1847–1848页；PD同规则见1841–1843页"
[GUX-FPCLASS-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512dq.s#L1230 "Go1.26.10源指令编码样例"
[GUX-FPCLASS-DP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1842 "FPCLASS分类位、DAZ与负非正规重叠"
[GUX-FIXUP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1691 "Intel SDM 2024-12，物理PDF 1691–1693页，FIXUPIMM_SP token/response与异常控制"
[GUX-FIXUP-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L893 "Go1.26.10源指令编码样例"
[GUX-GETEXP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1875 "Intel SDM 2024-12，物理PDF 1875–1877页；PD1868–1870页"
[GUX-GETEXP-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L2132 "Go1.26.10源指令编码样例"
[GUX-GETEXP-DP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1869 "PD指数提取、normal范围和结果float转换"
[GUX-GETMANT]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1893 "Intel SDM 2024-12，物理PDF 1893–1895页；PD1885–1888页"
[GUX-GETMANT-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L2176 "Go1.26.10源指令编码样例"
[GUX-GETMANT-DP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1887 "PD各normalization_interval的指数选择"
[GUX-RANGE]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2163 "Intel SDM 2024-12，物理PDF 2163–2165页；PD2159–2162页"
[GUX-RANGE-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512dq.s#L1988 "Go1.26.10源指令编码样例"
[GUX-RNDSCALE]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2204 "Intel SDM 2024-12，物理PDF 2204–2205页；PD2198–2200页，缩放不得overflow"
[GUX-RNDSCALE-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L5136 "Go1.26.10源指令编码样例"
[GUX-RNDSCALE-DP]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2199 "PD四种舍入、SPE和正负零"
[GUX-REDUCE]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2190 "Intel SDM 2024-12，物理PDF 2190–2191页；PD2184–2186页"
[GUX-REDUCE-GO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512dq.s#L2279 "Go1.26.10源指令编码样例"
[GUX-REDUCE-ZERO]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2185 "Table5-27：RNE零结果为+0，round/subtract合同"

### 补充证据索引

新增 Go 语法/编码证据固定为 Go 1.26.10 提交 `4e8c85f5319d999bfd7617fdc191631e5634e3c5`。QEMU 辅助函数证据沿用基础文档的提交 `29760efaf96bbe5928f8111881eddbf5ac06439e`；它们说明语义，不能当作 Go 输出模板。EVEX 子族的数据运算核心另对照 Intel SDM Volume 2（325383-086US，2024 年 12 月）的相关 Operation 章节；下列 GVA-SDM-* 指向实际读取的章节，页码是从 PDF 首页起算的 1 基页号。此次核对覆盖所列限定规则的运算、写回和掩码核心，不代表全部编码、异常、权限与执行环境组合已穷尽；U 行仍未给出完整目标规则。本次没有生成汇编文件、构建或执行差分测试。

[GVA-XHORIZ]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L3632
[GVA-XSAD]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L4212
[GVA-XMPSAD]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2858
[GVA-XSIGN]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L4284
[GVA-XMULHRS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L4048
[GVA-XHALF]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2590
[GVA-XDUP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2554
[GVA-XUNPACK]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L5837
[GVA-XINSERTPS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2043
[GVA-XEXTRACTPS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1641
[GVA-XLDDQU]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2151
[GVA-XNT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2638
[GVA-XPCMP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L3468
[GVA-XEXTRACT128]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L6573
[GVA-XINSERT128]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L7429
[GVA-XADDSUB]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L215
[GVA-XFPHORIZ]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1881
[GVA-XDOT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1623
[GVA-XKEYGEN]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L287
[GVA-XMOVPD]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2474
[GVA-XVMOV]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L7595
[GVA-XBLENDD]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L8351
[GVA-XPERMFP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L8719
[GVA-XBROADCAST]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L6125
[GVA-XMASKMOVFP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L7467
[GVA-XGATHER]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc_extra.s#L12
[GVA-XMASK]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/anames.go#L390
[GVA-XKTEST]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512bw.s#L142
[GVA-X512N]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/anames.go#L1044
[GVA-XCOMPRESS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L3233
[GVA-XEXPAND]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L3599
[GVA-XVBMI2]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512_vbmi2.s#L6
[GVA-XSCATTER]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L4393
[GVA-XTERNLOG]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L4814
[GVA-XCONFLICT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512cd.s#L38
[GVA-XLZCNT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512cd.s#L114
[GVA-XPOPCNT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512_vpopcntdq.s#L6
[GVA-XBITALG]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512_bitalg.s#L6
[GVA-XMULTISHIFT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512_vbmi.s#L324
[GVA-XVNNI]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512_vnni.s#L6
[GVA-XIFMA]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512_ifma.s#L6
[GVA-XGFNI]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/gfni_avx512f.s#L6
[GVA-XFPCLASS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512dq.s#L1210
[GVA-XFIXUP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L893
[GVA-XGETEXP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L2150
[GVA-XGETMANT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L2192
[GVA-XRANGE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512dq.s#L1988
[GVA-XREDUCE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512dq.s#L2279
[GVA-XRNDSCALE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L5154
[GVA-ARMINT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/anames.go#L85
[GVA-QHORIZ]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/ops_sse.h#L1476
[GVA-QMULSIGN]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/ops_sse.h#L1531
[GVA-QMINPOS]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/ops_sse.h#L1682
[GVA-QMPSAD]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/ops_sse.h#L1881
[GVA-QPCMP]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/ops_sse.h#L1906
[GVA-QADDSUB]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/ops_sse.h#L982
[GVA-QDOT]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/ops_sse.h#L1816
[GVA-QKEYGEN]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/ops_sse.h#L2197
[GVA-SDM]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf "Intel SDM Volume 2，325383-086US，December 2024；具体已读章节见 GVA-SDM-*"
[GVA-SDM-KMASK]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=674 "Intel SDM 2024-12：K 掩码运算、KMOV、KSHIFT、KUNPCK；PDF 674–692 页"
[GVA-SDM-KTEST]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=688 "Intel SDM 2024-12：KTEST；PDF 688–689 页；KORTEST 另见 681–682 页"
[GVA-SDM-COMPRESS]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1965 "Intel SDM 2024-12：VPCOMPRESS B/W/D/Q；PDF 1965–1971 页；FP 形式另见 1519–1522 页"
[GVA-SDM-EXPAND]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2038 "Intel SDM 2024-12：VPEXPAND B/W/D/Q；PDF 2038–2044 页；FP 形式另见 1660–1663 页"
[GVA-SDM-TERNLOG]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2149 "Intel SDM 2024-12：VPTERNLOGD/Q；PDF 2149–2151 页"
[GVA-SDM-CONFLICT]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1972 "Intel SDM 2024-12：VPCONFLICTD/Q；PDF 1972–1973 页"
[GVA-SDM-LZCNT]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2059 "Intel SDM 2024-12：VPLZCNTD/Q；PDF 2059–2061 页"
[GVA-SDM-POPCNT]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2104 "Intel SDM 2024-12：VPOPCNT B/W/D/Q；PDF 2104–2106 页"
[GVA-SDM-MULTISHIFT]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2102 "Intel SDM 2024-12：VPMULTISHIFTQB；PDF 2102–2103 页"
[GVA-SDM-VNNI]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=1978 "Intel SDM 2024-12：VPDPBUSD/S 与 VPDPWSSD/S；PDF 1978–1987 页"
[GVA-SDM-IFMA]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=2062 "Intel SDM 2024-12：VPMADD52HUQ/LUQ；PDF 2062–2066 页"
[GVA-SDM-GFMUL]: https://cdrdv2-public.intel.com/843829/325383-sdm-vol-2abcd-dec-24.pdf#page=593 "Intel SDM 2024-12：GF2P8MULB；PDF 593–594 页"

本节的基础表共 **125 项：D 14 项、E 91 项、U 20 项**。这是按表中具体范围和前提计数，不是按 x86 opcode 数量统计，也不是整个转换工具的覆盖率。U保留通用EVEX、完整浮点状态、x87及未覆盖的SHA、字符串比较、特殊访存、scatter、GFNI和特殊浮点形式；其中可落实的受限形式已另列V96–V125；若某个受限子形式有明确算法，另列为有条件的 E，不能据此推定整个族已支持。

### SIMD 文档规则与当前工具状态的区别

只读检查现有实现可见：[vector.go](plan9-corpus-integration.md#missing-project)、[GV-LOCAL-V] 已含多种 XMM/YMM 分片操作、`PSHUFB` 的 `0x8f` 掩码处理、平均数的位逻辑展开，以及受约束的 gather；[legacy_vector.go](plan9-corpus-integration.md#missing-project)、[GV-LOCAL-L] 中还有 `PMOVMSKB` 聚合和软件 CRC32C 路线。这些实现帮助确认具体可行路线，但不构成本表所有 E 行都已实现的证据。

[avx512.go](plan9-corpus-integration.md#missing-project)、[GV-LOCAL-512] 已有受限 AVX-512/EVEX 解析与状态展开，包括部分 move、broadcast、widening、extract、mask 和 gather 检查，不能描述成“项目完全不支持 AVX-512”。V37 的 U 专指本表未提供完整通用规则；某个子集已实现，与完整 EVEX 尚未覆盖可以同时成立。

阶段 4 生成 SVE 候选时，实际项目汇编器支持的形式使用助记符，其余已绑定且可独立编码的 SVE 形式直接发 `WORD`，核对实际机器字、分派特性和寄存器约束，再交阶段 5 验证和实测。本表不把一条原始机器字包装成已经核实的 Go 命名指令，也不因缺少名称就把可展开的算术算法归为 U。

后续把这些文档规则转成实现前，需要逐项验证：源编码及别名确实被 Go 汇编器接受；目的语句的排列/寄存器组合合法；所有输入别名、lane 边界、imm8 边界和高位状态均正确；使用临时 NZCV 的展开没有破坏活跃 x86 flags；目标扩展可用；访存宽度及屏蔽行为符合合同。本次仅核对源码与已有测试文本，**没有新增汇编文件、执行构建或运行新的差分测试**。

### 本节证据

下面 Go 链接固定到 Go 1.26.10 对应提交 `4e8c85f5319d999bfd7617fdc191631e5634e3c5`。汇编测试证明所引助记符/排列存在；语义仍需结合 QEMU 文档里的指令合同与本表推导。项目文件是当前工作区观察，不是稳定的第三方 ISA 规范。

[GV-Q]: plan9-corpus-integration.md#missing-qemu
[GV-XN]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/anames.go#L583
[GV-XA]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/arch/arch.go#L177
[GV-XENC]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s
[GV-XEXTRA]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc_extra.s#L155
[GV-X512]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L2542
[GV-AN]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/a.out.go#L952
[GV-ATV]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L108
[GV-ATSHIFT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L129
[GV-ATTBL]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L162
[GV-ATZIP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L194
[GV-ATMIN]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L249
[GV-ATCRYPTO]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L292
[GV-ATMEM]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L444
[GV-ATMOVE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L702
[GV-ATCOND]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L724
[GV-AES]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/crypto/internal/fips140/aes/aes_arm64.s#L25
[GV-CRC]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/hash/crc32/crc32_arm64.s#L19
[GV-LOCAL-V]: plan9-corpus-integration.md#missing-project
[GV-LOCAL-L]: plan9-corpus-integration.md#missing-project
[GV-LOCAL-512]: plan9-corpus-integration.md#missing-project

<a id="kunpeng-vector-routes"></a>

## 鲲鹏目标：SVE2 → SVE → NEON 向量转换路线

本节按部署要求，将**支持 SVE 的鲲鹏型号作为主要优化目标，重点考虑当前线程 VL=256/512 bit**，并采用 **SVE2 → SVE → NEON** 的候选选择顺序。原 V01–V95 表保留 Go 1.26.10 基线规则；本节增加独立的目标路线，保留原336条记录的编号和基线分类，并为新增30条受限E子规则提供路线。本节只描述目标指令与语义，不规定 Plan 9 拼写：v7 统一使用 C Intrinsics（`arm_neon.h` / `arm_sve.h`）配合 `c2plan9.py` 由 Clang 编译后落码为 Go 1.16+ 兼容的 `WORD` 编码。openEuler Golang 分支已放弃（实际项目无落地），不再是目标工具链或语法标准；本节的 D/E/U 分类与「表达边界」记录是按该分支快照定稿的，沿用作出处，重新核定前不改类。

华为资料区分了鲲鹏920不同型号的 NEON、SVE、SVE512 适配；湘江鲲鹏 RH221T-C 产品页也明确有支持 SVE2 的920新型号，但未给出其 VL。因而这里的256/512位是目标配置，不能由“920”名称、汇编器能表达某条 SVE 指令或“2×256位”吞吐描述推导某台机器的当前 VL、SVE2 或可选扩展。汇编器可表达形式的清单不是服务器硬件特性的探测结果。[KP-HUAWEI]；[KP-SERVER]

### 选择顺序与运行条件

| 优先级 | 进入条件 | 路线 |
| --- | --- | --- |
| 1：SVE2 | Linux 提供 `HWCAP_SVE` 和 `HWCAP2_SVE2`；本操作所需子扩展、Go 编码形式、VL 和语义条件均满足 | 优先选择真实 SVE2 优化；公共运算可以复用基础 SVE 指令。某个专用形式缺失时继续选同层的 SVE 展开或下一层，不强行生成未支持指令。 |
| 2：SVE | `HWCAP_SVE` 可用，且该具体形式属于基础 SVE | 使用已核实的 SVE 命名指令或明确展开；不能把表中收录的 SVE2/SVE2.1 形式混入此路径。 |
| 3：NEON | `HWCAP_ASIMD` 可用 | 沿用原 V 表的128位分片、标量辅助和受限规则；若这些规则仍为 U，则保留诊断或既有语义回退，不能静默忽略源操作。 |

选择以**完整函数/内核可用的规则集合**为单位；局部混用不同指令集时计入状态搬运成本。SVE2 内核不必每条都用 SVE2 新指令，也不应仅因使用基础 SVE 就宣称获得 SVE2 专属优化。上表是本次文档指定的默认顺序，不是已经修改的程序分派逻辑。[KP-HWCAP]

`HWCAP_SVE`/`HWCAP2_SVE2` 两个能力位不证明全部可选子扩展；Go 的 `internal/cpu` 是内部包，普通应用需要使用适合自身的公开接口或 auxv 方案，不能直接 import。[KP-HWCAP]

AES、PMULL、BITPERM、I8MM 等需要另查对应能力；`HWCAP2_SVE2` 不代表所有可选扩展齐备。`HWCAP_AES`/`HWCAP_PMULL` 也不能替代 SVE 专用能力位。Linux 的 VL 是线程状态，`PR_SVE_GET_VL` 取长度字段后的单位为字节：32/64分别为256/512位；硬件最大宽度不等于当前线程宽度。[KP-HWCAP]；[KP-LINUX-SVE]

默认采用每次短叶子内核调用适配实际 VL 的方式；固定 VL 特化必须在入口验证。Go goroutine 可能更换操作系统线程，不能把一次查询结果永久缓存为 goroutine 的属性。若需要主动设置 VL，应结合 `runtime.LockOSThread` 管理线程配置并核对实际返回值；解除线程锁定前恢复约定配置，或保持专用线程直至退出，避免影响其他 goroutine。不能在活跃向量运算中改变 VL。Z/P 活跃值不应无证明地跨 Go 调用、栈增长或系统调用；`NOSPLIT` 单独不足以建立完整状态保存合同。混用 NEON 时还必须处理 Vn/Zn 低128位别名及写 Vn 对 Zn 高位的影响。[KP-GO-THREAD]；[KP-LINUX-SVE]；[KP-OE-PREEMPT]

### 固定源宽度、实际 VL 与状态表示

令 `W` 为单条 x86 指令的逻辑宽度，`L` 为当前线程的 SVE VL，单位均为位。独立逐元素操作可以用 `ceil(W/L)` 个分片；最后一片只激活有效元素。此公式不适用于直接决定跨分片重排、归约或访存故障顺序。

| x86 逻辑宽度 | L=128 | L=256 | L=512 |
| --- | --- | --- | --- |
| XMM：128 | 1片 | 1片，仅低128位有效 | 1片，仅低128位有效 |
| YMM：256 | 2片 | 1片 | 1片，仅低256位有效 |
| ZMM：512 | 4片 | 2片 | 1片 |

这里的“片”是状态表示，不保证一条源指令只需同样数量的目标语句。128位及经运行环境确认的其他受支持 VL 应走通用分片或已声明的回退，不能假设所有系统只返回256/512位。若选择固定256位逻辑分片，必须证明 `L>=256`；其余 VL 不能沿用相同布局。Arm 2025版入门文档列出的实现长度为128/256/512/1024/2048位；实际可选值仍以目标系统为准。[KP-ARM-VL]

必须在 IR/人工迁移记录中分别保留：源逻辑宽度、元素宽度、128位局部分组、跨组索引、legacy/VEX/EVEX 高位写回范围，以及寄存器或内存掩码规则。legacy SSE 保留源高部，VEX/EVEX 的清零与合并按具体编码处理。SVE `Pg/M` 保留**物理**未激活 lane，不能自动代表 x86 合并；加载 `Pg/Z` 清零未激活 lane，也不能无条件代表源寄存器全部高位语义。

只在有效 lane 上加载/存储。`PTRUE` 的全宽形式不能用于窄于实际 VL 的源访存；固定 `VL8` 等模式在硬件 lane 不足时也不能当作自动截断，应先验证或用计数谓词。实际分片可用 `WHILELO` 建立尾部谓词，用 `ZCNTB/ZCNTW` 读取宽度。建立谓词、边界判断和掩码转换可能改变 NZCV，必须保护仍活跃的源 flags。Z/P 的物理额外 lane 仅在证明不可观察时可任意计算。[KP-OE-SVE]；[KP-ARM-PTRUE]

**循环级变宽是另一条 E 路线。** 只有证明迭代依赖、指针别名、尾部、内存边界及浮点重排合同后，才能把多个固定宽度源迭代合并成按实际 VL 步进的循环；不能从一条 YMM 指令推出多读一倍数据。默认优先使用 SVE2/SVE，性能收益仍需在具体型号上测量；本次没有鲲鹏实机性能结论。

### openEuler Go 1.24.6 快照的表达边界（历史记录）

> 该分支已放弃，**不要按下表拼写书写候选**：SVE 候选在 v7 中一律通过 C Intrinsics（`<arm_sve.h>`）+ `c2plan9.py` 经 Clang 落码为 `WORD`。保留本节是因为后续 KR 表的 D/E/U 与「尚缺命名」标注都按这份快照定稿。快照缺少命名只是当时那个汇编器的限制，不是 ISA 限制，`WORD` 落码不受它约束；但把这类路线改成直接 SVE 形式之前须重新核对语义，未核定前不改类。

已逐字节核对固定提交的 `sve.md`、`asm7.go`、`anames.go`、`a.out.go`、`arm64.s` 与本机源码。本文只摘取与路线有关的形式，没有重新汇编这些片段。源端 amd64 仍以原 Go 1.26.10 快照为依据，目标扩展端是 openEuler Go 1.24.6；这不构成整个项目在两版本之间的兼容性证明。[KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-OE-TEST]

| 形式 | 可采用的 Go 写法/边界 | ISA 条件 |
| --- | --- | --- |
| 逐元素整数加与位逻辑 | `ZADD Z1.S, Z0.S, Z2.S`；`ZEOR Z1.D, Z0.D, Z2.D`；`ZORR Z1.D, Z1.D, Z0.D` 可复制完整物理向量 | 基础 SVE；窄源高部另管理 |
| 谓词算术 | `ZADD Z1.S, Z0.S, P0/M, Z0.S` | 基础 SVE；此形式为破坏性写回，源/目的约束不能忽略 |
| 连续普通访存 | `ZLD1W (R0), P0/Z, [Z0.S]`；`ZST1W [Z0.S], P0, (R1)` | 基础 SVE；predicate 控制真实访问，地址与范围必须匹配 |
| 比较、选择与长度 | `ZCMPEQ Z1.S, Z0.S, P0/Z, P1.S`；`ZSEL Z2.S, Z1.S, P1, Z0.S`；`ZCNTB R8` | 基础 SVE；`ZSEL` 在谓词真时取第二个向量源 Z1，假时取第一个 Z2；比较结果为 P，不是全1/0的 x86 向量 |
| 整数乘法 | `ZMUL Z1.S, Z0.S, P0/M, Z0.S` 与 `ZMUL Z1.S, Z0.S, Z2.S` | 前者基础 SVE；后者无谓词寄存器形式需要 SVE2，不能只按 `ZMUL` 名称检测 |
| 饱和加减 | `ZSQADD/ZUQADD/ZSQSUB/ZUQSUB` 的无谓词寄存器形式与 `Pg/M` 寄存器形式 | 无谓词形式可属基础 SVE；谓词寄存器形式需要 SVE2；元素类型、立即数形式另核对 |
| AES、WHILE 双谓词 | 表中有 `ZAESE/ZAESD/ZAESMC/ZAESIMC`；也有 `WHILE*` predicate pair | AES 另需 SVE AES；双谓词形式需更高扩展，不能放进普通 SVE/SVE2 基线 |
| 本快照未提供的常用形式 | 未注册 `ZURHADD`、`ZTBL`、`ZCOMPACT`、`ZFADD/ZFMLA`、`ZSQXTNB/ZSQXTNT`、`ZUDOT`、`ZPMULLB`；所列 `ZLD1*` 地址不能据此推定支持 vector-index gather | 缺少命名形式不等于 ISA 缺失。先用表内明确展开或回退；ARM 名称不得机械加 `Z` 作为 Go 语句 |

工具链收录一条指令不表示它属于基础 SVE，也不表示 CPU 支持。后续若采用 `WORD`，需单独完成字段编码、独立反汇编和语义测试；本表**不借一条 WORD 将未核对路线计为 D**。已有局部 WORD 演示见[工具链说明](plan9-corpus-integration.md#missing-toolchains)，不能外推为完整编码器。[KP-OE-ENC]；[KP-ARM-ISA]

**该固定快照的两个源序细节须以编码器为准。** `sve.md` 的 `WHILE*` 与 `INDEX` 参数展示容易误导：`asmoutsve` case 10 把 Go 第一源写入 ARM 的 Rm、第二源写入 Rn，因此生成 `start+i<limit` 应使用 **`WHILELO Rlimit, Rstart, P0.S`**；case 26 把 Go 第一源放 step 字段、第二源放 start 字段，因此生成 `0,1,2,…` 应使用 **`ZINDEX $1, $0, Z0.S`**。官方编码样例 `WHILELO R0, R1, P0.B // 201c2025`、`ZINDEX $0, $1, Z0.S // 2040a004` 与上述字段分配一致。这里是源码和编码字段的静态核对，未执行新汇编测试，也未修改上游文档。[KP-OE-WHILE]；[KP-OE-INDEX]；[KP-OE-GOLDEN]；[KP-ARM-ISA]

### 分组转换路线与分类

下表及后续明细的KR编号是V01–V125的路线索引；路线表不在主表之外重复增加记录数。**D/E/U 仍按前文定义，但分别评价这一列在定稿时的语法快照（见上文历史记录）与条件下提供的路线。** D 仅限单个寄存器/有效分片、谓词及常量已就绪、源高部已独立维护、普通内存和 flags/ABI 条件满足的形式；生成这些前置状态、分片、跨组搬运或清零合并后，整个实例可能成为 E。U 仅表示该路线未给出完整方案；可以继续选择另一列。NEON 列保留原 V 表的逐项类别。

`同 SVE` 表示 SVE2 机器使用基础 SVE 的已核实路线，不是新增 SVE2 专属规则。标为 **ISA 候选** 的 ARM 名称只有设计意义，未提供其 Go 命名语法时不能当作现成汇编模板。各行同时继承所列 V 记录的源语义与证据，以下“附加证据”负责目标路线。


| 路线 | 原条目 | SVE2 优先路线 | SVE 路线 | NEON/标量基线路线 | 条件与语义边界 | 附加证据 |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="kr01"></a>**KR01 搬运/半区搬运/块插取** | V01,V02,V03,V04,V05,V06,V54,V55,V60,V64,V65,V70,V71 | **D：V01,V02,V03,V70；E：V04,V05,V06,V54,V55,V60,V64,V65,V71**。完整位复制/连续加载/存储可采用 ZORR、ZLD1B/H/W/D、ZST1B/H/W/D；部分写回用 ZSEL 合并。V01–V03/V70 的限定形式为 D，其余先按 E；块搬移需要按位置重建数据，不能只用谓词改变元素位置。 | **D：V01,V02,V03,V70；E：V04,V05,V06,V54,V55,V60,V64,V65,V71**。复用基础 SVE 的复制与连续访存；Z/P 局部合并、块移动和额外高位写回按 E 展开。 | 按原 V 表：D：V01,V02,V03,V54,V70；E：V04,V05,V06,V55,V60,V64,V65,V71；具体指令与展开保留原行。 | 原表 VLD1/VST1/VMOV 分片；VEX 写回清高位、legacy 保留、对齐故障和别名仍按原行。V64 内存目标不清源 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr02"></a>**KR02 位逻辑/三输入逻辑** | V07,V08,V09,V82 | **D：V07,V08,V09；E：V82**。ZAND/ZORR/ZEOR/ZBIC；V07–V09 可有 D 规则。PANDN 的实例为 ZBIC Z0.D, Z1.D, Z0.D，得到 (~旧Z0)&Z1。V82 按 imm8 分解为 AND/OR/XOR/NOT 和临时值，仍 E；本快照不假设有 ZEOR3/ZBCAX。 | **D：V07,V08,V09；E：V82**。与 SVE2 栏相同，全部采用基础 SVE 位逻辑。 | 按原 V 表：D：V07,V08；E：V09,V82；具体指令与展开保留原行。 | 128 位分片位逻辑；保留旧目的输入与 merge 值。固定宽度局部核心可 D，任意真值表 E | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr03"></a>**KR03 模整数加减** | V10,V11 | **D**。ZADD/ZSUB 逐元素模加减；V11 的 VPXOR/VPAND/VPOR 分别用 ZEOR/ZAND/ZORR，源序与位逻辑见 KR02。VL≥源宽度且状态/谓词已准备时可为 D；需要分片或额外高部写回则 E。 | **D**。同 SVE2 栏，采用基础 SVE 的 ZADD/ZSUB/ZEOR/ZAND/ZORR；无需为使用 SVE2 而替换已有 SVE 指令。 | 按原 V 表：D：V10；E：V11；具体指令与展开保留原行。 | 128 位分片；VL不足需多 Z 分片或循环 E；完整寄存器高状态另处理 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr04"></a>**KR04 比较/min/max/abs/sign** | V12,V13,V14,V18,V52 | **D：V12,V18；E：V13,V14,V52**。ZSMIN/ZSMAX/ZUMIN/ZUMAX/ZABS；ZCMP* 产生 P，再用 ZSEL 形成全1/0向量；PSIGN 用比较、ZNEG、ZSEL E | **D：V12,V18；E：V13,V14,V52**。复用本组 SVE2 栏中属于基础 SVE 的路线 | 按原 V 表：D：V12,V14；E：V13,V18,V52；具体指令与展开保留原行。 | 原 NEON/标量分类依各V行；SSE 向量 compare 的输出是全元素1，不是 P 寄存器或整数1；ABS/NEG 最小负数按模位模式 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr05"></a>**KR05 平均/饱和/打包** | V15,V16 | **E**。平均仍用 ZORR/ZEOR/ZLSR/ZSUB 恒等式 E（无 ZURHADD）；饱和加减可命名 ZSQADD/ZUQADD/ZSQSUB/ZUQSUB；PACK 采用范围夹限和重排 E | **E**。unpredicated 饱和加减本就属于 SVE；需要 inactive merge 时再 ZSEL。PACK 用 signed/unsigned clamp、截断、重排 E | 按原 V 表：E；具体指令与展开保留原行。 | 原 NEON/标量；PACKUS 输入是 signed。架构 SQXTNB/T 候选无命名支持且输出交错，不能直接实现 x86 两源分块 PACK。不能把饱和加减后的溢出补救成普通窄加+clamp | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-NARROW] |
| <a id="kr06"></a>**KR06 乘法/乘加/舍入高乘** | V17,V53 | **E**。ZMUL/ZSMULH/ZUMULH；unpredicated 寄存器三操作数乘法需 SVE2。乘加按 lane 扩宽、选偶数元素/配对和饱和 E | **E**。predicated destructive ZMUL/ZSMULH/ZUMULH 可用 SVE，先准备合并源和谓词 | 按原 V 表：E；具体指令与展开保留原行。 | PMULHRSW 不能直接替换 ZSQRDMULH：-32768×-32768 的 x86 结果0x8000而饱和结果0x7fff；需单独修正或宽乘+舍入+截断 E | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-ISA] |
| <a id="kr07"></a>**KR07 固定重排/交织/扩宽/字节移位** | V19,V20,V22,V23,V24,V31,V57,V73 | **E**。ZZIP1/2、ZUZP1/2、ZTRN1/2 等具体已支持组合；无命名 ZEXT、SUNPK/UUNPK 扩宽需原NEON/标量子步骤；按源固定128-bit子块生成排列，通用动态排列暂转 NEON/标量 | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线；ZIP/UZP 等对整个当前VL解释，不自动遵守源128-bit边界；不要假造 ZSUNPK/ ZUUNPK 名称 | 按原 V 表：D：V19,V57；E：V20,V22,V23,V24,V31,V73；具体指令与展开保留原行。 | 任意索引 TBL 在ISA中存在，但该工具链无 ZTBL；保留原VTBL分片路线。VPERMD/PS等可跨128块，不能误用lane内模板；扩宽内存源只读实际使用宽度 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-TBL] |
| <a id="kr08"></a>**KR08 byte shuffle** | V21 | **E**。无ZTBL时采用V96的固定16轮广播、比较和选择；按128位组处理，不依赖SVE2专属指令。 | **E**。V96给出ZDUP/ZCMPEQ/ZSEL的具体展开；源bit7清零和低4位索引均保留。 | 按原 V 表：E；具体指令与展开保留原行。 | V96只覆盖所列寄存器形式，每个128位组单独布局；原NEON VTBL路线保留。不能将原0x8f技巧直接当全VL TBL索引。 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-TBL]；[GUE-SDM-PSHUFB] |
| <a id="kr09"></a>**KR09 blend** | V25,V72 | **E**。把立即数或符号位变成对应元素P，再 ZSEL E | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线 | 按原 V 表：E；具体指令与展开保留原行。 | 原 VBSL E；P 位与源元素必须对齐，legacy隐式X0、来源顺序、merge与高位状态不能丢 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr10"></a>**KR10 向量mask/标志/K标量** | V26,V27,V77,V78 | **E**。K 保持 GPR/软件槽权威表示，临时展开为 P；PMOVMSKB 汇聚对应符号位；PTEST只作为零测试工具，不直接等价x86 flags E | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线 | 按原 V 表：E；具体指令与展开保留原行。 | 原GPR/NEON/标量规则；K加法是整数加法而P逻辑不能代替；P位间隔随.B/.H/.S/.D变化，不可把K内存原样LDR成P | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-LINUX-SVE] |
| <a id="kr11"></a>**KR11 元素移位与multishift** | V28,V29,V30,V85 | **D：V28；E：V29,V30,V85**。ZLSL/ZLSR/ZASR 支持真正元素宽计数；VPSLLV等可形成 D 核心，准备谓词/副本/高状态后 E；VPMULTISHIFT仍 E | **D：V28；E：V29,V30,V85**。复用本组 SVE2 栏中属于基础 SVE 的路线；共用x86低64计数使用广播/宽计数形式，不能先截断为元素宽度 | 按原 V 表：D：V28；E：V29,V30,V85；具体指令与展开保留原行。 | 原分片/标量；立即超界单列0/符号填充。VPMULTISHIFT为每64bit块内回绕，不能把它当普通SVE移位 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-SHIFT] |
| <a id="kr12"></a>**KR12 元素插入提取** | V32,V58,V59 | **E**。选择源元素后 scalar 与 Z/P 合成 E；缺目标提取形式时可通过明确大小临时槽/原NEON路线实现 | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线 | 按原 V 表：E；具体指令与展开保留原行。 | 原VMOV+精确4/8byte访存；INSERTPS先插入再按低4bit清零，寄存器/内存源选择位不同 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr13"></a>**KR13 广播/重复** | V33,V56,V74 | **E**。ZDUP；内存源先按元素实际字节数标量读取再ZDUP（表无ZLD1R*），标量元素广播核心可D，重复128块/交错重复 E | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线 | 按原 V 表：E；具体指令与展开保留原行。 | VDUP/VLD1R和128bit分片；只读原标量/块大小，不能用全VL加载广播；DDUP不同编码内存宽度分别判断 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr14"></a>**KR14 gather** | V34,V76 | **E**。混合展开：ISA 有谓词 gather，但本工具链缺 vector-index 命名寻址；沿用源 V34/V76 的按活跃 lane 计算地址和标量访问，再重建 Z/逻辑状态。不是 SVE gather 快路。 | **E**。同 SVE2 栏的逐 lane 混合展开；只用基础 SVE 维护状态。 | 按原 V 表：E；具体指令与展开保留原行。 | 原无故障普通内存E；必须按源索引符号扩展/scale/数据宽度确定地址，成功mask清零。不能把LDFF1当x86部分完成/重启实现 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-ISA] |
| <a id="kr15"></a>**KR15 masked连续访存** | V35,V75 | **E**。从符号位建立P，ZLD1*/ZST1*只访问active lane E；load /Z与merge差异另处理 | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线 | 按原 V 表：E；具体指令与展开保留原行。 | 原逐项访存E；不能全宽读再blend；MASKMOVOU隐式地址、非临时/排序仍原条件 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr16"></a>**KR16 状态清零/通用EVEX** | V36,V37 | **E：V36；U：V37**。明确固定x86状态分片后处理zero/merge，VZERO*仍E；通用EVEX仍U 受限E子规则见V116，其余父项范围仍按本栏分类。 | **E：V36；U：V37**。复用本组 SVE2 栏中属于基础 SVE 的路线 受限E子规则见V116，其余父项范围仍按本栏分类。 | 按原 V 表：E：V36；U：V37；具体指令与展开保留原行。 | 原表状态模型；SVE predicate只是机制，不能自动解决k0特殊含义、SAE/rounding、高位清零和故障语义 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr17"></a>**KR17 浮点计算/比较/转换/特殊操作** | V38,V39,V40,V66,V67,V68,V90,V91,V92,V93,V94,V95 | **U**。ISA中存在FADD/FMUL/FMLA等，但给定工具链无ZFADD/ZFMLA；本轮仍U，不写伪Go语法 受限E子规则见V105,V106,V107,V108,V109,V110,V111,V112,V113,V114,V115,V119,V120,V121,V122,V123,V124,V125，其余父项范围仍按本栏分类。 | **U**。复用本组 SVE2 栏中属于基础 SVE 的路线 受限E子规则见V105,V106,V107,V108,V109,V110,V111,V112,V113,V114,V115,V119,V120,V121,V122,V123,V124,V125，其余父项范围仍按本栏分类。 | 按原 V 表：U；具体指令与展开保留原行。 | FP完整语义仍U；受限有限值合同见新增子规则；保持原加法树、FMA一次舍入、NaN/±0/MXCSR。SVE2并不提供与所有AVX512特殊FP操作相同语义 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr18"></a>**KR18 AES** | V42,V69 | **E**。有SVEAES时优先原硬件轮路径；缺少该子扩展时按V98软件轮、V99软件SubWord展开，不把HasSVE2等同AES能力。 | **E**。V98/V99用固定S-box扫描、基础SVE比较/选择、GF位运算及必要标量重排；无需ZAES，属于软件/混合路线。 | 按原 V 表：E；具体指令与展开保留原行。 | 源轮次序、16-byte状态布局、密钥异或位置及高部状态必须保持；软件展开不代表与专用AES指令同等性能或时序性质。 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-HWCAP]；[GUE-SDM-AESENC]；[GUE-SDM-AESDEC]；[GUE-SDM-KEYGEN] |
| <a id="kr19"></a>**KR19 SHA** | V43 | **U**。不把可选SVE_SHA3当x86 SHA1/SHA256轮的直接对应；仍U 受限E子规则见V100，其余父项范围仍按本栏分类。 | **U**。复用本组 SVE2 栏中属于基础 SVE 的路线 受限E子规则见V100，其余父项范围仍按本栏分类。 | 按原 V 表：U；具体指令与展开保留原行。 | 原NEON SHA指令仅候选，状态布局未核实仍U | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr20"></a>**KR20 无进位乘/GF** | V44,V88,V89 | **E：V44,V88；U：V89**。V44 E：无命名SVE PMULLB/T时按V97做64轮移位异或，SVEPMULL硬件优化另核实。V88沿用0x11B域乘E。V89仍为通用U，寄存器affine/inverse子规则见V103/V104。 | **E：V44,V88；U：V89**。V44 E：复用V97基础SVE或GPR辅助；V88 E；V89的受限V103/V104为E，其余形式仍U。 | 按原 V 表：E：V44,V88；U：V89；具体指令与展开保留原行。 | ZPMUL是低byte多项式乘结果，不是AES多项式约简，也不是PCLMULQDQ；VGF2P8MULB仍按0x11B域约简；NEON PMULL单独检测 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-HWCAP]；[KP-ARM-ISA]；[GUE-SDM-CLMUL]；[GUE-SDM-AFFINE]；[GUE-SDM-AFFINEINV] |
| <a id="kr21"></a>**KR21 水平整数/最小位置/SAD** | V46,V47,V48,V49,V50,V51 | **E**。水平加减需固定128位块重排后运算；V49最小值位置沿用逐元素最小值/最早索引规则，表无 ZUMINV。V50用 ZUABD 后按每8字节组求和；V51先按 imm 选择并构造4字节滑窗，再为每个输出窗口求绝对差之和。均为 E。 | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线；命名范围外操作用原标量子步骤 | 按原 V 表：E；具体指令与展开保留原行。 | 不能用全VL归约代替每8byte/128bit组；SVE2 ADDP架构输出两源结果交错，与x86 PHADD/NEON不同；相等minpos取最小索引 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-ADDP] |
| <a id="kr22"></a>**KR22 compress/expand** | V79,V80 | **E**。混合展开：本快照无 ZCOMPACT；按原 V79/V80 的稳定逐项压缩/展开规则，在精确大小的逻辑临时状态上完成，再装回 Z。COMPACT 的 S/D 是基础 SVE ISA 候选，未作为可用命名快路。 | **E**。同 SVE2 栏；不将较新扩展的 B/H COMPACT、EXPAND 算入基础 SVE。 | 按原 V 表：E；具体指令与展开保留原行。 | 基线SVE2不包含最新SVE2.2的byte/halfword COMPACT和EXPAND；压缩稳定顺序、尾部merge/zero、内存恰好popcount×元素宽必须保持 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-COMPACT] |
| <a id="kr23"></a>**KR23 scatter** | V81 | **U**。ISA提供predicated scatter，工具链缺该寻址命名；原通用U保持 受限E子规则见V118，其余父项范围仍按本栏分类。 | **U**。复用本组 SVE2 栏中属于基础 SVE 的路线 受限E子规则见V118，其余父项范围仍按本栏分类。 | 按原 V 表：U；具体指令与展开保留原行。 | 原故障/重启/重叠顺序缺口U；V118已给出不故障且不重叠合同下的受限逐项E，仅适用新增受限子规则，不能推广到整个族 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-ISA] |
| <a id="kr24"></a>**KR24 conflict** | V83 | **E**。可研究轮流广播第j元素，与后续元素ZCMPEQ并用bit j累积结果 E；所有源历史均参与，无mask过滤历史 | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线 | 按原 V 表：E；具体指令与展开保留原行。 | 原标量E；SVE2 HISTCNT可能相关，但无命名也未验证全部语义，不直接替换 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |
| <a id="kr25"></a>**KR25 向量bit计数** | V84 | **D**。ZCNT/ZCLZ 按元素生成计数，现有命名形式采用 Pg/M。D 限谓词已准备且无额外清零需求：无源掩码、源 merge，或目的未激活元素已为零的受限实例。EVEX .Z 若还需清零、分片或高部维护，则 E。 | **D**。同 SVE2 栏的基础 SVE ZCNT/ZCLZ；不能把 Pg/M 自动当作 EVEX 清零掩码。 | 按原 V 表：E；具体指令与展开保留原行。 | 原逐元素E；ZCNT是逐元素bit count，ZCNTB/W等是当前VL的元素个数，两者不能混用 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-ARM-ISA] |
| <a id="kr26"></a>**KR26 VNNI/IFMA** | V86,V87 | **E**。VNNI可逐组扩宽乘加与饱和E；IFMA保持52bit拆分、乘积片提取与64bit模加E；不能未经检查写ZUDOT/ZSUDOT | **E**。复用本组 SVE2 栏中属于基础 SVE 的路线，必要时复用标量子步骤 | 按原 V 表：E；具体指令与展开保留原行。 | UDOT/SDOT不是unsigned×signed的任意直接替换；SVE_I8MM等可选feature需独立核实，当前命名表不含ZUDOT。IFMA不是一般64×64高乘 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES]；[KP-HWCAP] |
| <a id="kr27"></a>**KR27 特殊/非向量状态** | V41,V45,V61,V62,V63 | **D：V45；U：V41,V61,V62,V63**。V41/V61–V63 保持 U；V45 保持原标量 CRC32 D 条件，不属于 SVE 向量优化，另检测 CRC32 能力。 受限E子规则见V101,V102,V117，其余父项范围仍按本栏分类。 | **D：V45；U：V41,V61,V62,V63**。与 SVE2 栏相同；非向量指令不强行改成 Z 寄存器运算。 受限E子规则见V101,V102,V117，其余父项范围仍按本栏分类。 | 按原 V 表：D：V45；U：V41,V61,V62,V63；具体指令与展开保留原行。 | 保留原行，不把所有SIMD章节条目强塞进SVE向量路径 | [KP-OE-SVE]；[KP-OE-ENC]；[KP-OE-NAMES] |


### 本轮受限子规则的分路线明细

KR28–KR57对应V96–V125；每行均为限定合同下的E，混合路径按列明确，不改变父U的通用范围。主算法和源证据见[受限展开规则](#vector-u-expansions)。

| 路线 | 原条目 | SVE2 优先路线 | SVE 路线 | NEON/标量基线路线 | 条件与语义边界 | 附加证据 |
| --- | --- | --- | --- | --- | --- | --- |
| <a id="kr28"></a>**KR28 V96：V21受限展开** | V96 | **E**。基础SVE的16轮广播/比较/选择已足够；无需ZTBL或SVE2专属扩展。 | **E**。ZDUP Zdata.B[j], Ztmp.B；ZCMPEQ $j, Zctrl.B, Pvalid/Z, Pmatch.B；ZSEL Zresult.B, Ztmp.B, Pmatch, Zresult.B；另做0x8f掩码和结果初始化，j为展开期常量。 | E：沿用V21的VAND 0x8f加VTBL，每128位组执行；不必采用16轮形式。 | 源和目的重叠时先快照。每组D放一个Z的低16字节，P只激活16个byte；VL≥128即可。SVE宽度增加不自动把不同128位组的数据混为同一表。这里给出固定16轮E，不宣称比NEON VTBL快。寄存器形式无新增源访存；内存形式另保持源的完整读取范围。 | [GUE-OE-SVE]；[GUE-SDM-PSHUFB]；[GUE-GO-TBL] |
| <a id="kr29"></a>**KR29 V97：V44受限展开** | V97 | **E**。无SVEPMULL命名快路时可用基础SVE/标量64轮；有额外PMULL128能力和经过验证的编码时再另建优化。 | **E**。将各独立乘法的a、b、lo、hi放.D元素，用ZEOR/ZAND/ZLSL/ZLSR及全位掩码进行64轮；源组装/结果交织可用已核实的临时槽或标量辅助，不能虚构ZPMULLB。 | E：有PMULL时沿用V44；无PMULL时用GPR的移位、AND、EOR及VMOV取回/写回每qword。 | 标量ARM移位会对计数取模，i=0的高半必须单列为0，不能执行a>>64后误取a。输入/输出别名先保护，源flags保持；宽源逐128位组独立，VEX/EVEX高位及掩码按已明确子合同维护。本子规则不要求PMULL硬件。 | [GUE-OE-SVE]；[GUE-GO-INT]；[GUE-SDM-CLMUL] |
| <a id="kr30"></a>**KR30 V98：V42受限展开** | V98 | **E**。有SVEAES时优先原V42的ZAES轮序；否则使用基础SVE固定扫描S-box、比较/选择、置换与GF列运算。 | **E**。j和公开S-box[j]先用GPR/常量生成并ZDUP为byte向量，再用向量ZCMPEQ/ZSEL固定扫描S-box（不能用超出编码范围的比较立即数），固定行置换可复用16轮选择；GF列乘用ZLSL/ZLSR/ZEOR/ZAND。可用标量辅助重排，不依赖ZAES。 | E：有AES扩展优先原AESE/AESMC路线；无AES时用VCMEQ/VBSL/VTBL或明确GPR比较、按位选择及列运算。 | 这是单轮指令效果，不能调用完整AES加密并额外添加初始轮密钥。必须保留状态字节布局与密钥异或位置；输入/目的别名先快照。仅数据语义E：固定扫描避免秘密相关查表地址，但不据此宣称完整侧信道安全或性能优势。无AES扩展也可执行；普通内存源形式另维持完整读取范围。 | [GUE-OE-SVE]；[GUE-GO-INT]；[GUE-SDM-AESENC]；[GUE-SDM-AESDEC]；[GUE-GO-SBOX]；[GUE-FIPS-AES] |
| <a id="kr31"></a>**KR31 V99：V69受限展开** | V99 | **E**。优先原AES硬件辅助；缺SVEAES时复用基础SVE软件S-box加标量RORW/EORW、元素重组。 | **E**。固定扫描ZDUP/ZCMPEQ/ZSEL实现SubWord，RORW/EORW及明确槽位/向量搬运组合结果。 | E：有AES时沿用V69；无AES时固定扫描S-box或逐byte算术/选择，再用RORW/EORW组装。 | 无需AES扩展；只读取这两个word的值，但若源为内存仍不能缩减指令规定的完整128位源读取。源别名、legacy高部保留/VEX清高部按原规则；固定扫描的成本和侧信道合同需单独评估。 | [GUE-OE-SVE]；[GUE-GO-INT]；[GUE-SDM-KEYGEN]；[GUE-GO-SBOX] |
| <a id="kr32"></a>**KR32 V100：V43受限展开** | V100 | **E**。可复用SVE方案或采用GPR两轮；没有证据表明单条SVE2 SHA3可替换此SHA256操作。 | **E**。基础SVE的32位加法、逻辑及左右移位合成rotate，或短GPR辅助。若每个Z.S lane并行独立消息，先按消息重组A..H；不是直接把单个XMM的4个状态word当独立lane。 | E：VMOV提取四字，RORW/ANDW/EORW/ADDW执行两轮再插回；有SHA256硬件时的状态重排仍另核实。 | 这里WK已经包含轮常量与消息之和，不能再添加常量；两次更新须同时语义，不能覆盖尚未读取状态。仅此SHA256两轮子形式升级E；SHA1RNDS4、消息调度等父族形式仍需独立规则。源指令不改x86算术flags，目标使用非置标志运算或保存状态；不新增SHA硬件要求。 | [GUE-OE-SVE]；[GUE-GO-INT]；[GUE-X-EXTRA]；[GUE-SDM-SHA256]；[GUE-GO-SHA256] |
| <a id="kr33"></a>**KR33 V101：V62受限展开** | V101 | **E**。可广播16个A字节，ZCMPEQ与有效谓词结合后PORR累积，再按索引/bitmask或byte-mask形式输出；专用flags用标量状态维护。 | **E**。与SVE2同一基础SVE展开；P位掩码若转GPR须按byte位置提取，不能混用word/dword谓词间距。 | E：VCMEQ/位逻辑聚合或最多256次明确byte比较；GPR位图提取、CLZ/RBIT等求位置，最后写专用flags。 | 只列0/64控制字、普通32位长度编码和寄存器源；REX.W长度、word/ranges/equal-each/equal-ordered/负极性仍属父U。长度0不代表源内存无需读取；若另扩内存子形式须读完整16字节并处理故障合同。输入X0别名要先快照；legacy/VEX的XMM0高部行为不同。专用flags不能直接使用目标最后一次CMP的NZCV。 | [GUE-SDM-PCMP]；[GUE-SDM-PCMPESTR]；[GUE-GO-PCMP]；[GUE-X-EXTRA]；[GUE-OE-SVE]；[GUE-GO-INT] |
| <a id="kr34"></a>**KR34 V102：V63受限展开** | V102 | **E**。ZCMPEQ零、得到首个零位置/有效P，再执行equal-any基础SVE展开。 | **E**。与SVE2同一基础SVE展开；求首零及输出可用GPR辅助。 | E：按固定16byte查零和比较的NEON/GPR混合展开，保留原范围和全部flags效果。 | 只列unsigned-byte、equal-any、positive的0/64子集。不能用EAX/EDX长度；不能把固定128位操作改成遇零即停止访存的C字符串扫描。源寄存器快照、XMM0/RCX写回、VEX高部和专用flags按显式规则。其他控制字仍留父U。 | [GUE-SDM-PCMP]；[GUE-SDM-PCMPISTR]；[GUE-GO-PCMPISTR]；[GUE-X-EXTRA]；[GUE-OE-SVE]；[GUE-GO-INT] |
| <a id="kr35"></a>**KR35 V103：V89受限展开** | V103 | **E**。基础SVE的ZAND/ZCNT/ZLSL/ZORR/ZEOR，加每8-byte组矩阵广播与选择即可；不依赖SVE2 PMUL/GFNI指令。 | **E**。每个逻辑8-byte数据组布置在Z低8byte，matrix同组布置；ZDUP matrix.B[7−i]后ZAND、ZCNT的.B元素形式、AND1、移位/OR。或用按.D元素移位和展开把同组矩阵行复制到每个byte，结果按原组装。 | E：每128位包含两组矩阵；分别用固定VTBL/VDUP布局与VCNT、VAND/VEOR等，或GPR按每byte parity展开，最后恢复128位布局。 | Go第一向量源为矩阵，第二向量源为数据；寄存器源输入按位快照。Kmask每bit对应一个输出byte，未激活按实际merge/zero编码维护，高VL之外按EVEX清零。只列寄存器形式；该族内存形式不提供普通EVEX故障抑制，不能按mask缩减矩阵读取，也不能盲套gather规则。 | [GUE-SDM-AFFINE]；[GUE-GO-GFNI]；[GUE-OE-SVE]；[GUE-GO-INT] |
| <a id="kr36"></a>**KR36 V104：V89受限展开** | V104 | **E**。复用基础SVE域乘与affine展开；若选择其他专用硬件优化需要另证字段/多项式一致。 | **E**。ZLSL/ZLSR/ZEOR/ZAND及按最高bit选择0x1b约简，固定平方乘链；之后用ZDUP/ZCNT等affine步骤。 | E：原V88的逐byte软件域乘加VCNT/标量parity；保留每8-byte矩阵分组。 | 复用affine寄存器子规则的K掩码、alias和高部合同。逆元0明确为0；此数据语义展开不要求GFNI/AES扩展，开销较大。所有中间值截为byte，约简必须是0x11B，不可使用普通整数模除或无约简PMUL。内存fault suppression、广播形式不在此子规则内。 | [GUE-SDM-AFFINEINV]；[GUE-SDM-AFFINE]；[GUE-GO-GFNI]；[GUE-OE-SVE]；[GUE-GO-INT] |
| <a id="kr37"></a>**KR37 V105：V38受限展开** | V105 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | E：128位分片，经VMOV/普通临时区提取lane，FMOVS/FMOVD位模式搬运后逐lane使用已命名标量FP指令，再插回。不扩大源访问范围。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 除法分母非零；sqrt参数非负，允许-0并保留其符号。近似倒数/近似rsqrt不在此条内。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-ADD]；[GUF-AARITH] |
| <a id="kr38"></a>**KR38 V106：V38受限展开** | V106 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | E：128位分片，经VMOV/普通临时区提取lane，FMOVS/FMOVD位模式搬运后逐lane使用已命名标量FP指令，再插回。不扩大源访问范围。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 保留旧目的在计算中的输入角色及标量形式未写元素；此条不包含负乘加、交替加减FMA或AVX-512变体。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-FMA]；[GUF-AFMA]；[GUF-AFMATEST] |
| <a id="kr39"></a>**KR39 V107：V39受限展开** | V107 | **E**。用ZAND/ZLSR/ZEOR/ZNOT与ZCMP*构造分类/顺序predicate，再用P逻辑、ZSEL完成选择；常量/谓词准备和高位写回均计入展开。不执行SVE浮点指令。 | **E**。用ZAND/ZLSR/ZEOR/ZNOT与ZCMP*构造分类/顺序predicate，再用P逻辑、ZSEL完成选择；常量/谓词准备和高位写回均计入展开。不执行SVE浮点指令。 | E：按128位分片，使用NEON位逻辑并逐lane以GPR分类/无符号比较/选择后插回；不依赖ARM FMIN/FMAX的NaN/±0选择。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 输入不含次正规数；允许±0、无穷大与QNaN/SNaN。源异常屏蔽且MXCSR异常状态不被观察；不实现未屏蔽NaN异常。该整数选择不会新增FP异常，也不能据此认为原异常副作用已保留。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-MIN]；[GUF-I-MAX] |
| <a id="kr40"></a>**KR40 V108：V39受限展开** | V108 | **E**。用ZAND/ZLSR/ZEOR/ZNOT与ZCMP*构造分类/顺序predicate，再用P逻辑、ZSEL完成选择；常量/谓词准备和高位写回均计入展开。不执行SVE浮点指令。 | **E**。用ZAND/ZLSR/ZEOR/ZNOT与ZCMP*构造分类/顺序predicate，再用P逻辑、ZSEL完成选择；常量/谓词准备和高位写回均计入展开。不执行SVE浮点指令。 | E：按128位分片，使用NEON位逻辑并逐lane以GPR分类/无符号比较/选择后插回；不依赖ARM FMIN/FMAX的NaN/±0选择。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 源DAZ=0，所有源FP异常屏蔽且MXCSR异常标志不被观察；可包含次正规数、NaN和±0。signaling/quiet谓词的异常差别未模拟，VEX imm8…31及EVEX输出K形式另立规则。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-CMP] |
| <a id="kr41"></a>**KR41 V109：V39受限展开** | V109 | **E**。混合展开：取低元素到GPR，整数分类并构造flags；无需SVE浮点比较，SVE2/SVE只管理逻辑源状态。 | **E**。混合展开：同SVE2栏。 | E：仅用VMOV或私有临时区读取两个源的低元素，再在GPR中分类、比较并构造软件x86 flags；不写回向量源，不把FCMP的NZCV直接当作x86 flags。 | 源DAZ=0，invalid/denormal等源异常均屏蔽且MXCSR异常标志不被观察；允许NaN及次正规数。源若产生未屏蔽异常不会更新EFLAGS，故不在本条合同；所有后续flags消费者须使用同一软件表示。均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-COMI]；[GUF-I-UCOMI]；[GUF-GO-COMI-ORDER] |
| <a id="kr42"></a>**KR42 V110：V40受限展开** | V110 | **E**。混合展开：用SVE/私有临时区提取必要输入，逐lane执行已核实的标量FCVTZ。packed结果重组回向量；CVTTSS/SD到SL/SQ直接写GPR并按32位清高或64位写回，源向量保持不变。隔离F/V/Z别名，不假造SVE转换助记符。 | **E**。混合展开：同SVE2栏；packed目标重组回Z/逻辑向量，标量转整数直接写GPR且保持源向量。 | E：按128位分片提取源lane，用FCVTZSSW/FCVTZSDW或FCVTZSS/FCVTZSD。packed结果按布局插回目标；标量转整数直接写GPR（32位清高或64位），不写回源向量。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 每个输入为有限正常数或±0，且在[-2^(n-1),2^(n-1))内，n为目标有符号整数宽度；该充分条件避免x86 indefinite与ARM饱和值差异。两端异常屏蔽、FP状态不观察；不处理NaN/无穷/溢出或AVX-512无符号转换。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-CVTT]；[GUF-I-CVTTSD]；[GUF-ACVT] |
| <a id="kr43"></a>**KR43 V111：V40受限展开** | V111 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | E：128位分片，经VMOV/普通临时区提取lane，FMOVS/FMOVD位模式搬运后逐lane使用已命名标量FP指令，再插回。不扩大源访问范围。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 两端固定round-to-nearest ties-to-even且精度异常屏蔽、FP状态不观察；32/64位整数可任意取值（均不导致float32/64数值溢出）。此条不覆盖unsigned转换、MMX源及受动态MXCSR舍入影响的其他合同。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-I2F]；[GUF-AI2F] |
| <a id="kr44"></a>**KR44 V112：V40受限展开** | V112 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | E：128位分片，经VMOV/普通临时区提取lane，FMOVS/FMOVD位模式搬运后逐lane使用已命名标量FP指令，再插回。不扩大源访问范围。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。 输入为有限正常数或有符号零；所有FP异常屏蔽且状态不观察，所以imm[3]的precision报告差异不可观察。imm[2]=1读取MXCSR当前舍入、NaN quieting和DAZ次正规输入不在本条合同。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-ROUND]；[GUF-AROUND] |
| <a id="kr45"></a>**KR45 V113：V66受限展开** | V113 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | E：128位分片，经VMOV/普通临时区提取lane，FMOVS/FMOVD位模式搬运后逐lane使用已命名标量FP指令，再插回。不扩大源访问范围。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-ADDSUB]；[GUF-AARITH] |
| <a id="kr46"></a>**KR46 V114：V67受限展开** | V114 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | E：128位分片，经VMOV/普通临时区提取lane，FMOVS/FMOVD位模式搬运后逐lane使用已命名标量FP指令，再插回。不扩大源访问范围。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 每个pair只做原指令规定的一次运算；不重新结合其他块或其他源。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-HADD]；[GUF-I-HSUB] |
| <a id="kr47"></a>**KR47 V115：V68受限展开** | V115 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | **E**。混合展开：SVE2/SVE只负责固定源宽度的加载、分片和重组；先把必要逻辑状态存到已分配的精确大小临时区，再逐lane用标量F指令，最后装回Z。F/V/Z同号别名须隔离。本openEuler快照没有ZFADD/ZFMLA等普通SVE算术命名，不宣称纯SVE浮点快路。 | E：128位分片，经VMOV/普通临时区提取lane，FMOVS/FMOVD位模式搬运后逐lane使用已命名标量FP指令，再插回。不扩大源访问范围。 | 均先限寄存器源的legacy SSE/合法VEX形式，不含本行未明确的EVEX、SAE、embedded rounding或内存广播。维护legacy/VEX高部、标量合并、临时寄存器别名；使用GPR比较时保护仍活跃的x86 flags。两端异常均屏蔽，MXCSR/FPSR异常状态在整个迁移合同内不被观察；两端采用round-to-nearest ties-to-even，DAZ/FTZ及ARM输入/输出flush均关闭。所有参加运算的输入、实际求值的中间值及结果均为有限正常数或有符号零（不是仅检查最终结果）。 DPPD只有2个有效乘积选择位和2个结果选择位；保留立即数的实际有效位。NaN传播、非正规数、异常状态与未屏蔽陷阱仍属父U范围。 | [GUF-ANAMES]；[GUF-AENC]；[GUF-OENAMES]；[GUF-XNAMES]；[GUF-I-DPPD]；[GUF-I-DPPS] |
| <a id="kr48"></a>**KR48 V116：V37受限展开** | V116 | **E**。基础SVE连续ZLD1W/D、ZST1W/D与ZSEL；准备predicate、merge/zero与高部清零，跨VL分片。 | **E**。同SVE2栏基础SVE操作；merge load先/Z加载临时再ZSEL，不能误用/Z直接覆盖旧目的。 | E：按active lane用MOVWU/MOVD及MOVW/MOVD精确访存、VMOV插取；寄存器复制可用全元素掩码VBSL。 | 有效地址和active元素访问均不故障，无MMIO/并发可观察中间过程；store不支持零掩码写0、也不改变源寄存器。K0无mask语义须按编码解析，不能当普通全零K。不能全宽load后blend。只覆盖32/64位move，不涵盖通用EVEX算术、SAE或rounding。 | [GUX-EVEX-MOVE]；[GUX-EVEX-MOVE-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS] |
| <a id="kr49"></a>**KR49 V117：V61受限展开** | V117 | **E**。用基础SVE谓词连续访存，精确限制源宽度；不声称模拟non-temporal微架构效果。 | **E**。同SVE2栏普通连续访存；VL不足分片。 | E：VLD1/VST1或标量拆分，保持实际字节数；明确这是获允许的缓存策略降级。 | 部署合同明确允许放弃non-temporal缓存提示，仅观察私有、普通可缓存RAM最终值；无WC/UC/MMIO/持久化要求、无并发观察及依赖该访问的特殊排序。不能因此删除原fence；同步/发布必须另按整体合同适配。排除MMX MOVNTQ和未逐编码核对的EVEX形式；未满足此合同则仍U。 | [GUX-NONTEMP]；[GUX-NONTEMP-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS] |
| <a id="kr50"></a>**KR50 V118：V81受限展开** | V118 | **E**。混合展开：本Go快照缺vector-index scatter语法；保存/提取Z中lane并用标量MOVW/MOVD逐项存储，不声称SVE硬件scatter快路。 | **E**。混合展开：同SVE2栏逐项存储，可用ZST1把逻辑输入保存到私有暂存。 | E：VMOV提取每个源/索引lane，标量地址计算与MOVW/MOVD；结束更新软件K。 | 所有active地址有效且写入不故障，目标之间不重叠、无并发/MMIO/代码自修改；地址规模、溢出与源寻址模式已证明。禁止K0和EVEX.Z。不承诺异常发生时的部分完成/重启。仅整数scatter；浮点scatter位拷贝形式可再逐编码补，不能直接视为本行覆盖。 | [GUX-SCATTER]；[GUX-SCATTER-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS] |
| <a id="kr51"></a>**KR51 V119：V90受限展开** | V119 | **E**。ZAND/ZLSR/ZCMP*构造各类别predicate，经PAND/PORR合并；按逻辑lane压缩成软件K，打包可由标量辅助。 | **E**。同SVE2栏，分类只需要基础SVE整数操作；无需ZFADD等缺失FP命名。 | E：VMOV提取32/64位，GPR位测试与OR构造K；亦可128位比较后按lane汇聚。 | 使用已维护的源DAZ常量/状态，不读取或猜测目标FPCR替代它。PS quiet位22，PD quiet位51；目的不是全1/0向量。只覆盖packed寄存器；需要维护输入K与输出K别名先读后写。其余共用写回与flags合同。 | [GUX-FPCLASS]；[GUX-FPCLASS-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-FPCLASS-DP] |
| <a id="kr52"></a>**KR52 V120：V91受限展开** | V120 | **E**。基础SVE位分类、每lane右移提取nibble、多次ZCMPEQ+ZSEL选择常量/旧值；复杂分类可标量辅助。 | **E**。同SVE2栏；不需要SVE浮点运算或专用FIXUP指令。 | E：VMOV取lane，GPR分类、逻辑移位与常量选择后插回。 | 限定imm8=0，不请求IE/ZE报告；DAZ明确为0；每个active lane选出的r必须属于{0,1,4,5,6,7,8,9,10,11,12,14,15}。r=2/3的NaN构造及r=13的PI/2常量未在此规则闭环，PD/SS/SD也不外推。inactive按merge/zero，高部清零，旧目的和输入别名先保存。 | [GUX-FIXUP]；[GUX-FIXUP-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS] |
| <a id="kr53"></a>**KR53 V121：V92受限展开** | V121 | **E**。ZLSR/ZAND/ZSUB取指数，ZCLZ计算k，ZLSL/逻辑组合编码；n=0单独predicate选择，变量移位边界预先规范化。 | **E**。同SVE2栏纯整数基础SVE展开，不依赖缺失SCVTF等SVE命名。 | E：VMOV取位、GPR移位/CLZ/选择/拼接后插回；无需调用浮点helper。 | 仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 active必须exp既非0也非全1；零、subnormal、Inf/NaN以及IE/DE传播仍在父U范围。 | [GUX-GETEXP]；[GUX-GETEXP-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-GETEXP-DP] |
| <a id="kr54"></a>**KR54 V122：V93受限展开** | V122 | **E**。基础SVE掩码提取、指数奇偶/尾数高位比较与ZSEL，再ZORR组合；目标不执行FP算术。 | **E**。同SVE2栏纯整数展开。 | E：NEON逻辑或VMOV+GPR位域/条件选择；保持原fraction。 | 仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 active输入有限非零正规数，imm8.bit3=0避免负数触发invalid；允许bit2选择正号/原符号。非正规归一化、特殊值和bit3=1负数异常仍U。 | [GUX-GETMANT]；[GUX-GETMANT-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-GETMANT-DP] |
| <a id="kr55"></a>**KR55 V123：V94受限展开** | V123 | **E**。ZAND/ZEOR/ZNOT构造键，ZCMPHI/HS无符号比较并ZSEL，最后符号掩码组合。 | **E**。同SVE2栏基础SVE整数路线，无ZFMIN依赖。 | E：VMOV提取位，GPR无符号比较/CSEL加符号组合；或已核实NEON逻辑辅助。 | 仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 imm8高4位为0；两源绝对值不同排除零/等幅反号特殊表；源码中Go两个向量源须先还原Intel SRC1/SRC2关系。NaN、非正规、等幅特例与异常优先级仍U。 | [GUX-RANGE]；[GUX-RANGE-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS] |
| <a id="kr56"></a>**KR56 V124：V95受限展开** | V124 | **E**。SVE整数指数、移位、比较/选择可并行形成q/r/inc；边界分组和IEEE重编码可GPR辅助。没有假造ZFRINT/ZFADD。 | **E**。同SVE2栏基础整数+可选标量辅助。 | E：VMOV+GPR整数字段算法；每lane至多53位significand，边界先分支，结果精确拼回。 | 仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 M=0..15，源无NaN/Inf/subnormal；SPE=1使精度异常不需补报，RS=0不依赖未知MXCSR.RC。若RS=1、SPE=0或要求特殊值异常，继续父U。整数编码保持无界指数缩放定义，不可普通FP乘法替代。 | [GUX-RNDSCALE]；[GUX-RNDSCALE-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-RNDSCALE-DP] |
| <a id="kr57"></a>**KR57 V125：V95受限展开** | V125 | **E**。基础SVE整数分组计算余数/奇偶/条件减，最后CLZ与字段重编码；必要时以GPR处理边界。 | **E**。同SVE2栏；不依赖SVE浮点指令或近似数学改写。 | E：VMOV+GPR计算有符号余数并精确重编码；保持逻辑lane和mask状态。 | 仅packed寄存器源；必须已解析逻辑宽度、元素宽度与K掩码，inactive元素按源merge/zero处理且清逻辑源宽度以上目标状态；临时NZCV不得破坏活跃x86 flags。标量SS/SD合并源、内存/broadcast、未知异常/舍入状态不由本行外推。 只覆盖RNE、立即控制RS=0和SPE=1；输入限正规数或±0。其他舍入、subnormal、NaN/Inf及需要异常报告仍U。+0规则来自REDUCE的Table5-27，与RNDSCALE保留零sign不同。 残差分支e≥−M−1，非零PS/PD结果分别至少为2^-39/2^-68，均为正规数，因此本合同无需subnormal结果编码。 | [GUX-REDUCE]；[GUX-REDUCE-GO]；[GUX-ARM-INT]；[GUX-ARM-LANE]；[GUX-OE-BITS]；[GUX-REDUCE-ZERO] |

### 两个目标语法示例（openEuler 快照拼写）

下面是按上文历史快照拼写书写的文档片段，只用来说明路线，不能照抄进候选（其中 `WHILELO`、`P0/Z` 等写法不属于上游方言）。示例省略 ABI、能力分派、寄存器分配和完整状态维护，不是新实现或已执行验证的模板。

**256位的8个 dword 加法。** 入口已证明 `L>=256`，R0/R1/R2 分别指向至少32字节的输入/输入/输出，所有临时寄存器空闲，NZCV 无活跃源状态。固定源宽度为256位；即使实际 `L=512` 也只读写32字节。L=128 应分两片，不能直接用此片段。

```asm
MOVD $8, R10
MOVD $0, R11
WHILELO R10, R11, P0.S
ZLD1W (R0), P0/Z, [Z0.S]
ZLD1W (R1), P0/Z, [Z1.S]
ZADD Z1.S, Z0.S, Z2.S
ZST1W [Z2.S], P0, (R2)
```

其中核心 `ZADD` 在状态合同成立时可为 D；完整加载/计算/存储和谓词准备是 E。`WHILELO` 特别采用该提交编码器的 limit、start 顺序；源的额外 VEX/EVEX 高位状态若仍可观察，需要另行维护。这里没有借用源内存之外的字节。[KP-OE-WHILE]；[KP-OE-SVE]

**无符号字节向上取整平均。** SVE2 的 ARM `URHADD` 是可选优化候选，但指定 openEuler 快照没有 `ZURHADD` 命名形式；可先使用以下基础 SVE 展开，结果为 `(a|b)-((a^b)>>1)`，与 `(a+b+1)>>1` 数值相同且不发生窄元素加法溢出。Z0/Z1 为输入，Z2/Z3 空闲；逻辑宽度之外的状态按共同合同处理。

```asm
ZORR Z1.D, Z0.D, Z2.D
ZEOR Z1.D, Z0.D, Z3.D
ZLSR $1, Z3.B, Z3.B
ZSUB Z3.B, Z2.B, Z2.B
```

`PAVGW` 用 `.H` 移位和减法；位逻辑仍可用 `.D`。这四条是 E，不能因为 SVE2 ISA 存在一条平均指令就把当前工具链路线标成 D。[KP-OE-SVE]；[KP-OE-NAMES]；[KP-ARM-ISA]

### 后续实现时的验证与优化顺序

先落实连续搬运、位逻辑、整数加减、比较/选择、平均和移位，再扩展重排、PACK、水平运算与不规则访存。对每个候选记录实际型号、内核、工具链提交、所需能力和实际 VL；在硬件/系统支持的 VL=128/256/512 下检查，环境允许时再测1024/2048位或使用适合的仿真环境；同时检查尾部、全零/全一/混合掩码、别名、128位分组边界和保护页。代码形态不同或工具链缺失的路线分别验证，不能用 NEON 通过替代 SVE/SVE2 通过。

性能比较以原语义合同相同的 NEON、SVE、SVE2 函数为对象，记录实际吞吐、延迟、访存规模及状态搬运开销。固定128位分片适合作为正确性起点，但不足以发挥256/512位的逐元素计算宽度；优先在可证明独立的运算上合并分片，跨组操作仍按源分组处理。本轮只补文档和 CSV，没有运行这些验证、改变后端或改变现有运行期分派。

### 鲲鹏路线附加证据

[KP-OE-SVE]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/internal/obj/arm64/sve.md "用户指定分支的固定源码快照；命名语法入口，部分源序须结合编码器核对"
[KP-OE-ENC]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/internal/obj/arm64/asm7.go#L4010
[KP-OE-NAMES]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/internal/obj/arm64/anames.go
[KP-OE-TEST]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/asm/internal/asm/testdata/arm64.s
[KP-OE-GOLDEN]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/asm/internal/asm/testdata/arm64enc.s#L76
[KP-OE-WHILE]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/internal/obj/arm64/asm7.go#L4500
[KP-OE-INDEX]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/cmd/internal/obj/arm64/asm7.go#L5065
[KP-OE-PREEMPT]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/runtime/preempt.go#L407
[KP-OE-CPU]: https://gitcode.com/openeuler/golang/blob/d222f2d94fcc375acd48d9752f1d89d0dc29770a/src/internal/cpu/cpu_arm64_hwcap.go
[KP-HUAWEI]: https://edu.hicomputing.huawei.com/information/news-detail/827b06a3b7e34d3e85ec84eb3504b5de "华为，2026-11-02；区分920型号的NEON/SVE/SVE512路线，非完整型号能力表"
[KP-SERVER]: https://www.hnxjkp.com/products_detail/21.html "湘江鲲鹏RH221T-C官方产品页；声明SVE2，未提供VL"
[KP-HWCAP]: https://docs.kernel.org/arch/arm64/elf_hwcaps.html
[KP-LINUX-SVE]: https://docs.kernel.org/arch/arm64/sve.html
[KP-GO-THREAD]: https://pkg.go.dev/runtime#LockOSThread
[KP-ARM-ISA]: https://documentation-service.arm.com/static/67e40f3398aa3c3b6eea6a85 "Arm A-profile A64 ISA，DDI0602，2025-03；SVE/SVE2逐形式编码与Operation"
[KP-ARM-PTRUE]: https://documentation-service.arm.com/static/67e40f3398aa3c3b6eea6a85#page=3290 "Arm A64 ISA 2025-03，PTRUE，物理PDF第3290页"

[KP-ARM-VL]: https://documentation-service.arm.com/static/67ab35a4091bfc3e0a9478b5#page=7 "Arm Introduction to SVE 1.1，2025-02-06：实现长度与可变向量长度"
[KP-ARM-ADDP]: https://documentation-service.arm.com/static/67e40f3398aa3c3b6eea6a85#page=2190 "Arm A64 ISA 2025-03：SVE2 ADDP 两源结果交错；物理PDF第2190页"
[KP-ARM-COMPACT]: https://documentation-service.arm.com/static/67e40f3398aa3c3b6eea6a85#page=2409 "Arm A64 ISA 2025-03：COMPACT S/D 与B/H扩展条件；物理PDF第2409页"
[KP-ARM-SHIFT]: https://documentation-service.arm.com/static/67e40f3398aa3c3b6eea6a85#page=3112 "Arm A64 ISA 2025-03：LSL vectors 全宽计数与超界行为；物理PDF第3112页"
[KP-ARM-NARROW]: https://documentation-service.arm.com/static/67e40f3398aa3c3b6eea6a85#page=3587 "Arm A64 ISA 2025-03：SQXTNB 的元素布局；物理PDF第3587页"
[KP-ARM-TBL]: https://documentation-service.arm.com/static/67e40f3398aa3c3b6eea6a85#page=3812 "Arm A64 ISA 2025-03：SVE TBL 全VL索引；物理PDF第3812页"

<a id="control"></a>

## 控制流、栈、字符串、原子与系统：88 条形式

本节的例子临时采用 `AX→R0、BX→R1、CX→R2、SI→R3、DI→R4`，`R5/R6/R7` 为经过活跃性分析分配的临时寄存器；这不是固定寄存器分配表，更不是调用参数映射。`L`、`fall`、`slot` 为转换时生成的标签或栈槽名。所有字符串展开都限定为普通有效内存；如果要求精确保留故障中断时的部分进度，需要额外设计异常契约。D/E/U 是本文建议方案，不能据此宣称当前转换器已经支持这些形式。

| 编号 | Go amd64形式 | 类别 | Go arm64形式或展开 | 成立条件/不支持原因 | 证据 |
| --- | --- | --- | --- | --- | --- |
| C01 | `JMP L`，函数内已知标签 | D | `JMP L` | 重建后的标签指向同一逻辑位置；分支距离由目标汇编器/链接器处理。跨函数尾调用另需 ABI 分析。 | [GC2]、[GC8]、[QC] C01 |
| C02 | `JMP 2(PC)` 等数值 PC 相对目标 | E | 先解析源目标位置，生成标签，再输出 `JMP L` | 不得把源 `2(PC)` 原样带到展开后的目标程序；Go 的 PC 记法与最终字节位移也不能混同。 | [GC7]、[QC] C01 |
| C03 | `JMP AX` 等间接跳转 | U | 无通用规则；若已证明为目标原生代码地址，语法候选为 `JMP (R0)` | 需要完整目标集合、跳转表重定位与函数内/跨函数性质；源 x86 代码地址不能直接成为 ARM64 代码地址。解除条件是目标集合可重写且 ABI/栈状态已验证；受限解除路径见 C92。 | [GC8]、[QC] C02 |
| C04 | 普通 ABI0 函数的 `RET` | D | `RET` | ARM64 `TEXT` 帧、返回值位置、R30 保存/恢复及 R29 已按目标 ABI 正确建立；D 只评价结尾这条语句。源手工弹出返回地址、清理参数或伪造返回地址不属于此项。 | [GC2]、[GC6] |
| C05 | `CALL ·f(SB)` | U | 无通用规则；目标 Go 语法仍可为 `CALL ·f(SB)` | 同名语句不保证 ABI 等价；需函数签名、ABI0/ABIInternal、传参/返回布局、调用前后寄存器活跃性、帧与 GC 信息。补齐完整调用约定后可形成 E 级函数变换。 | [GC6]、[GC7]、[QC] C07 |
| C06 | `CALL AX` 等间接调用 | U | 无通用规则；语法候选 `CALL (R0)` | 除 C05 的条件，还必须证明指针指向 ARM64 函数、调用签名及闭包上下文。函数地址数值与 x86 返回地址栈协议不能照搬。闭包上下文寄存器合同（amd64 RDX / arm64 R26）见 go-runtime-abi 参考。 | [GC8]、[GC6]、[QC] C07 |
| C07 | `PUSHQ AX`，已证明为可重建的局部保存 | E | 在目标 `TEXT` 预分配栈槽，再以 `MOVD R0, slot-8(SP)` 等保存 | 需跨基本块分析逻辑栈深度、槽位与指针属性；不能逐次将硬件 `RSP` 减 8，否则违反 ARM64 的 16 字节栈对齐。对 SP 自身或任意栈别名的操作不适用。 立即数、内存、窄宽度与特殊 SP/段形式见 C53–C58。 | [GC6]、[GC7]、[QC] C09 |
| C08 | `POPQ AX`，与 C07 匹配的局部恢复 | E | 按重建槽位执行 `MOVD slot-8(SP), R0`，更新编译期逻辑栈状态 | 配对不一定是相邻语句；需处理控制流合并与槽位生命周期。`POPQ SP`、任意内存目的及不可知栈深度须另行处理。 立即数、内存、窄宽度与特殊 SP/段形式见 C53–C58。 | [GC6]、[GC7]、[QC] C10 |
| C09 | `PUSHFQ` / `POPFQ` | U | 无通用规则；不可只用 `MRS NZCV` / `MSR NZCV` 替代 | 完整 x86 FLAGS 含 PF、AF、DF、TF、权限相关位等；需明确读取/写入哪些位以及执行环境。若限定仅保存算术标志，可另写状态物化规则。 | [GC3]、[QC] C11–C12 |
| C10 | `ENTER` / `LEAVEQ`、任意硬件 SP 改写 | U | 无通用规则；需重建整个函数的目标栈帧 | x86 帧链、返回 PC、ARM64 LR/FP 与 Go 栈扫描结构不同。解除条件是识别出完整序言/尾声及所有栈引用，转换为受验证的目标 `TEXT` 帧。 | [GC4]、[GC6]、[QC] C13–C14 |
| C11 | `LEAQ local-8(SP), AX` 等栈地址获取 | U | 无通用规则；目标地址计算必须依据重建后的槽位 | 数值偏移不是足够信息；需证明指针指向哪个槽、活跃区间、是否逃逸、是否跨调用/栈搬迁，以及对应 GC 元数据。完成这些分析后可按目标槽位生成地址。 | [GC6]、[GC7] |
| C12 | `JCXZQ L` | D | `CBZ R2, L` | 检查完整 64 位 CX 映射值，不读取 ZF，也不更新 NZCV；不能用 `BEQ` 冒充。 | [GC2]、[GC4]、[QC] C04 |
| C13 | `JCXZL L` | D | `CBZW R2, L` | 只检查 CX 映射寄存器低 32 位；64 位高半部不影响判断。 | [GC3]、[GC4]、[QC] C04 |
| C14 | `LOOP L`，64 位计数形式 | E | `SUB $1, R2, R2`<br>`CBNZ R2, L` | 使用不更新 NZCV 的 `SUB`；计数按 64 位回绕。地址大小覆盖形成的 32 位计数形式需改成相应 W 运算，不能忽略前缀。 | [GC4]、[QC] C05 |
| C15 | `LOOPEQ L` / `LOOPNE L`，64 位计数形式 | E | `SUB $1, R2, R2`<br>`CBZ R2, fall`<br>`BEQ L` / `BNE L`<br>`fall:` | 原 ZF 必须仍由 ARM Z 正确表示；递减和零值分支不得覆盖它。源 Go 助记符是 `LOOPEQ/LOOPNE`，不是把 Intel `LOOPE` 名称直接照抄。 | [GC4]、[QC] C06 |
| C16 | `JEQ/JNE/JLT/JLE/JGT/JGE/JCS/JCC/JHI/JLS/JMI/JPL/JOS/JOC L` | D | 依下表选择 `BEQ/BNE/BLT/BLE/BGT/BGE/BLO/BHS/BHI/BLS/BMI/BPL/BVS/BVC L` | 必须证明所消费的标志对应匹配宽度的原生 ARM 比较结果，且中间没有破坏标志。这里只把分支归 D；产生/保留正确标志所需的展开另计。不同来源的 CF 不能统一套用。 | [GC1]、[GC2]、[GC3]、[QC] C03 |
| C17 | `JPS L` / `JPC L`，含 `JP/JPE/JNP/JPO` 别名 | E | 保存前一运算结果的低 8 位，以 `EOR` 折叠求奇偶；偶校验用 `TBZ $0, R5, L`，奇校验用 `TBNZ $0, R5, L` | ARM NZCV 没有 PF。必须保留产生 PF 所需的结果或单独状态；不能从 Z/N/C/V 推出 PF。折叠计算还需避免破坏仍活跃的标志和寄存器。 | [GC1]、[GC2]、[QC] C03 |
| C18 | `MOVSQ` / `STOSQ` / `LODSQ`，无重复前缀 | E | `MOVSQ`：`MOVD (R3), R5`；`MOVD R5, (R4)`；`ADD R6, R3, R3`；`ADD R6, R4, R4`。STOSQ 从 R0 存至 R4，LODSQ 从 R3 加载至 R0，并各自更新相关指针。 | R6 预先表示 DF 对应的 `+8/-8`；不更新算术标志，不扩大内存访问。这里仅列 Q 宽度；B/W/L 的宽度和部分寄存器写回见 C47–C49。 | [GC4]、[QC] C15–C17 |
| C19 | `CMPSQ` / `SCASQ`，无重复前缀 | E | CMPSQ：加载源值与目的值后，用 `CMP 目的寄存器, 源寄存器` 建立比较；SCASQ：加载 DI 内容到 R5 后 `CMP R5, R0`；再用不带 S 的 ADD 更新指针。 | 减法次序分别是 `[SI]−[DI]`、`AX−[DI]`；若 PF/AF 或非原生表示的 CF 后续活跃，另做物化。需维护最后一次比较的完整可观察结果。 窄位宽比较字符串展开见 C50–C51。 | [GC2]、[QC] C18–C19 |
| C20 | `REP` / `REPN` 加字符串指令 | E | 展开显式计数循环：先检查零计数，再执行 C18/C19 的一个元素，递减 CX；比较字符串按前缀继续检查 ZF。 | Go 使用 `REP/REPN` 名称；不能一律改成 memcpy。重叠顺序、DF、零次迭代保持旧 flags、最终计数/指针、最后一次比较都必须保留；精确故障重启需额外契约。 合法前缀与窄字符串组合另见 C52。 | [GC4]、[QC] C20 |
| C21 | `CLD` / `STD` | E | 在转换状态中维护 DF，或生成 `MOVD $8, R6` / `MOVD $-8, R6` 供 Q 宽度字符串展开使用 | ARM 没有 x86 DF；这是与所有后续字符串操作共同完成的状态改写，因此不是单条局部替换。与其他宽度混用时应维护方向位再按元素宽度求步长。 | [GC4]、[QC] C21 |
| C22 | `XCHGQ AX, BX`，两个不同通用寄存器 | E | `MOVD R0, R5`<br>`MOVD R1, R0`<br>`MOVD R5, R1` | 临时寄存器与两者均不别名且无活跃值；不改变 flags。同寄存器可消除，子寄存器重叠另做位级分析。 窄位宽交换形式见 C44–C46。 | [QC] C22 |
| C23 | `XCHGQ AX, (BX)` | U | 无通用规则；可另行研究 `SWPALD` 或独占循环 | x86 内存 XCHG 自带原子要求；普通 load/store 会改变语义。需规定 LSE 可用性、对齐/跨页、内存类型及全程序内存序，才能选定实现。 窄位宽交换形式见 C44–C46。 | [GC5]、[QC] C23 |
| C24 | `LOCK` 加 `CMPXCHGQ/XADDQ/ADDQ` 等内存操作 | U | 无通用规则；候选包括 `CASALD`、原子加或 `LDAXR/STLXR` 重试循环 | “ARM64 能做原子操作”不等于已有安全的逐条规则；还需比较失败写回、返回旧值、flags、失败次数可见性、宽度/对齐与顺序保证。完成专门并发协议设计后再降低分类。 寄存器目的的展开另见 C40–C43，双宽比较交换见 C38–C39。 | [GC5]、[QC] C25–C29 |
| C25 | `CMPXCHGQ` / `XADDQ` 的无 LOCK 内存形式 | U | 无通用规则；需要独立的有序读改写展开 | 无 LOCK 不代表可以忽略失败路径、回写次序和源寄存器别名；本表未给出这些内存形式的完整规则。若限定普通有效非并发内存并证明别名及 flags，可再编写 E 级模板。 寄存器目的的展开另见 C40–C43，双宽比较交换见 C38–C39。 | [QC] C24、C28 |
| C26 | `MFENCE` / `LFENCE` / `SFENCE` | U | 无通用规则；仅就普通共享内存排序，可研究 `DMB $11` / `DMB $9` / `DMB $10` | 分别为 ISH/ISHLD/ISHST 候选，不能覆盖 x86 所有推测执行、设备内存或持久化约束。普通 x86 load/store 本身的顺序也要纳入整体模型；明确内存模型与屏障用途后才可确认候选。 | [GC2]、[QC] C30–C32及“guest 内存访问” |
| C27 | `PAUSE` | D | `YIELD` | 只要求保留“处理器执行提示”这一用途，不承诺相同延迟、调度、公平性或内存屏障；该提示不替代原循环的原子加载和退出条件。 | [GC3]、[GC4] |
| C28 | `CPUID` | U | 无通用规则；改写为目标架构能力分派接口 | x86 特性位及厂商/模型含义不能由 ARM ID 寄存器直接充当。解除条件是明确调用方实际查询哪些特性并重建目标分支策略。 | [GC4]、[QC] C33 |
| C29 | `RDTSC` / `RDTSCP` | U | 无通用规则；需重建时间接口契约 | 计数频率、单位、序列化、权限、跨核行为与 AUX 信息均需定义；不能直接用目标计时寄存器读数替换。 | [GC4]、[QC] C34 |
| C30 | `SYSCALL` / `SYSENTER` / `SYSRET` / `SYSEXIT` | U | 无通用规则；需按目标 OS/Go runtime 接口重写 | 调用号、参数寄存器、返回/错误约定、权限转换和运行时记账不同。明确 OS ABI 与运行时集成之后，才可设计包含 `SVC` 的调用序列。 | [GC3]、[GC4]、[QC] C35–C36 |
| C31 | `INT $n` / `INT $3`、`IRETQ` | U | 无通用规则；需显式异常/调试/权限模型 | x86 中断向量、返回帧与 ARM 异常机制不同；不能把 n 直接作为 SVC/BRK 参数。解除条件是定义上层实际需要的异常效果及目标处理方式。 | [GC4]、[QC] C37–C38 |
| C32 | `HLT` | U | 无通用规则 | 权限检查、停机与唤醒属于系统环境语义；用户态 Go 函数不能用 `WFI/WFE` 无条件代替。需明确被模拟/特权运行环境及调度协议。 | [GC4]、[QC] C39 |
| C33 | `UD2` | U | 无通用规则；可另行约定目标陷阱或运行时失败接口 | x86 #UD 与 ARM trap 的信号、异常码及恢复行为不自动等价；如果只要求不可返回的失败路径，先确认该较弱契约再选择实现。 | [GC4]、[QC] C40 |

### 控制、原子、缓存与系统补充：C34–C88

以下补充继续使用控制章节的局部寄存器对应：`AX→R0、BX→R1、CX→R2、SI→R3、DI→R4`；临时寄存器必须另经活跃性分析分配。字符串行使用 R6 表示带符号元素步长，其值按 DF 及宽度取 `±1/±2/±4`，不得沿用 Q 宽度的 `±8`。所写 E 规则均为具体算法或候选语句，仍须落实寄存器分配、控制流标签和 flags 状态。D 预取/空操作行不承诺原机器码长度、缓存状态或计时行为。

| 编号 | Go amd64形式 | 类别 | Go arm64形式或展开 | 成立条件/不支持原因 | 证据 |
| --- | --- | --- | --- | --- | --- |
| C34 | `PREFETCHT0/T1/T2/NTA (BX)` | D | 分别为 `PRFM (R1), PLDL1KEEP`、`PRFM (R1), PLDL2KEEP`、`PRFM (R1), PLDL3KEEP`、`PRFM (R1), PLDL1STRM` | 仅在性能提示允许按目标平台替换、地址已映射为普通有效内存时采用；这些选项表达目标平台的缓存提示，不保证与源相同的缓存驻留、层级、非临时性实现或耗时。复杂地址先另行展开，设备/无效地址和依赖精确微架构效果的程序不在此 D 条件内。 | [GCA-PREF]、[GCA-ARMHINT] |
| C35 | Go `NOP` 无操作数伪指令 | D | Go `NOP` | 两端都是零宽伪指令，不生成一条真实硬件 NOP；只保持汇编中间表示的占位用途。带附加操作数的变体应检查它们在输入工具链中的用途，不能当作普通访存。 | [GCA-NOPX]、[GCA-NOPA] |
| C36 | `NOPL (BX)` / `NOPW (BX)` 等真实多字节 NOP | D | `NOOP` | Go arm64 的真实硬件空操作名称是 NOOP。仅保留“不改变程序数据与 flags”的效果；源操作数不是普通加载，不能据此读取内存。若保留补丁槽、特定字节长度、对齐或代码地址关系是契约的一部分，需要整体布局改写，不能用这一条规则。 | [GCA-NOPENC]、[GCA-NOPA]、[GCA-ARMHINT] |
| C37 | AMD64 `PREFETCHW/PREFETCHWT1`，Go1.26.10 没有对应已注册具名语句 | U | 本表不提供源语法转换规则 | 该版本编码样例中的两者仍为 TODO 注释，不能把 Intel 名称直接当成 Go 已接受语句。若输入通过 BYTE/WORD 等原始编码表示，先补足解码及源表示规则，再独立设计目标写预取提示；不能因硬件存在指令就宣称源码形式受支持。 | [GCA-PREFMISS] |
| C38 | `CMPXCHG8B (BX)`，可带 LOCK | U | 无通用规则；需专门的 64 位双寄存器比较交换规则 | 虽访问 8 字节，仍使用隐含 EDX:EAX 比较值及 ECX:EBX 替换值，并有成功/失败写回与 ZF 语义；不能套用普通 CMPXCHGQ 的单寄存器接口。解除条件是定义隐含寄存器写回、是否 LOCK、对齐/内存序及目标原子方案。 | [GCA-ATOMICENC]、[QC] C26 |
| C39 | `CMPXCHG16B (BX)`，可带 LOCK | U | 无通用规则；需专门的 128 位比较交换设计 | 隐含 RDX:RAX 与 RCX:RBX、16 字节访问与对齐、失败返回值和原子性要求均须处理；不能因为目标有成对独占/CASP 就宣布直接等价。解除条件是证明目标扩展、地址限制、内存序及完整状态写回。 | [GCA-ATOMICENC]、[QC] C27 |
| C40 | `CMPXCHGQ CX, BX` / `CMPXCHGL CX, BX`，寄存器目的 | E | 快照旧累加器 a、旧目的 d、旧源 s；按 64/32 位比较 a−d；相等路径写 d←s，不等路径写累加器←旧 d；每个路径用 MOVD 或 MOVWU 完成实际写回，再合并控制流。 | flags 来自比较，与是否成功无关；PF/AF 活跃时保留原比较输入/结果另算。32 位成功时清目的高 32 位，失败时仅累加器被 32 位写入，未被写入的目的高 32 位必须保留；成功时未被写入的累加器也不可随意清高位。别名须按快照和所选路径分析。 | [GCA-ATOMICREG]、[GCA-QCMP]、[GC2] |
| C41 | `CMPXCHGB CL, BL` / `CMPXCHGW CX, BX`，寄存器目的 | E | 抽取旧 AL/AX、目的低 8/16 位及源低 8/16 位；计算同宽 a−d 并保存 flags；成功将源低位 BFI 到目的，失败将旧目的低位 BFI 到累加器；其余位保持。 | 必须实现源位宽的 SF/OF/CF/ZF/PF/AF，不能直接使用未调整的 32 位比较标志。此行低字节形式不包含 AH/BH 等高字节组合；扩展到这些组合需先按其实际位段快照。无 LOCK，寄存器目的不产生原子内存操作。 | [GCA-ATOMICREG]、[GCA-QCMP]、[QC] C24 |
| C42 | `XADDQ BX, AX` / `XADDL BX, AX`，寄存器目的 | E | 快照旧源 s 与旧目的 d；计算 r=d+s，分别用 ADDS/ADDSW 或非置标志加法；先把旧 d 写回源，再把 r 写回目的。32 位写回均清高 32 位；需要时补算 PF/AF。 | 结果 flags 来自加法。同一完整寄存器同时作源和目的时，最终目的写回的和胜出，不能交换两个回写的优先关系；实现可以消除被覆盖的中间写回，但不能改变结果。 | [GCA-XADDREG]、[GCA-QXADD]、[GC2] |
| C43 | `XADDB BL, AL` / `XADDW BX, AX`，寄存器目的 | E | 快照两操作数低 8/16 位；计算同宽和及所需 flags；先以 BFI 将旧目的低位写入源，再以 BFI 将和写入目的；保留各自高位。 | 相同低位寄存器时最后写入的和胜出；不同高/低字节重叠形式需另按位段分析。不能用 32 位 ADD flags 直接代表 8/16 位加法；内存目的和 LOCK 不属于此行。 | [GCA-XADDREG]、[GCA-QXADD]、[QC] C28 |
| C44 | `XCHGB BL, AL` / `XCHGW BX, AX`，不同寄存器的低位形式 | E | 先将旧 R0 的低 8/16 位 UBFX 到临时寄存器；将 R1 低位 BFI 到 R0；再把暂存低位 BFI 到 R1。 | 保留两目的的其余位，不修改 flags；源/目的相同或高字节重叠应先做别名化简，不能未经分析使用三步模板。 | [GCA-XCHG]、[QC] C22 |
| C45 | `XCHGL BX, AX`，两个不同通用寄存器 | E | `MOVWU R0, R5`；`MOVWU R1, R0`；`MOVWU R5, R1` | 两个 32 位写回均清高 32 位，flags 不变；R5 已确认空闲。相同寄存器及特殊空操作编码不属于本行，应按源实际编码/语义另判。 | [GCA-XCHG]、[QC] C22 |
| C46 | `XCHGB/W/L` 内存形式；`CMPXCHGB/W/L`、`XADDB/W/L` 的内存形式及其合法 LOCK 形式 | U | 无通用规则；为每一宽度另设计原子或普通读改写模板 | C23–C25 的 Q 宽度规则未给出这些窄形式的完整展开；需逐宽度处理隐含/显式 LOCK、部分寄存器写回、比较失败、对齐及内存序。解除条件是这些条件均有受验证的规则，不是把 Q 后缀替换为 B/W/L。 | [GCA-ATOMICENC]、[GCA-XADDREG]、[GCA-XCHG]、[QC] C23–C29 |
| C47 | `MOVSB` / `MOVSW` / `MOVSL`，无 REP | E | 分别以 MOVBU/MOVHU/MOVWU 从 `(R3)` 读入临时值，以 MOVB/MOVH/MOVW 写到 `(R4)`，随后用不置标志的 ADD 按 R6 更新 SI、DI 映射值。 | 元素宽度分别是 1/2/4 字节，R6 为对应带符号步长；不修改算术 flags，也不能合并成更宽访问。Go 字符串 32 位形式是 MOVSL，不是 SSE 标量浮点 MOVSD。 | [GCA-STRMOV]、[QC] C15 |
| C48 | `STOSB` / `STOSW` / `STOSL`，无 REP | E | 分别 `MOVB/MOVH/MOVW R0, (R4)`，再用不置标志 ADD 按 `±1/±2/±4` 更新 DI 映射值。 | 只存 AL/AX/EAX 对应低位，不改累加器及算术 flags；DF 与有效地址必须已正确表示。 | [GCA-STRSCAN]、[QC] C16 |
| C49 | `LODSB` / `LODSW` / `LODSL`，无 REP | E | B/W：MOVBU/MOVHU 加载到临时值，BFI 回 R0 的低 8/16 位；L：`MOVWU (R3), R0`；随后不置标志地按带符号步长更新 SI 映射值。 | B/W 保留累加器其他位，L 清高 32 位；源步长仍由 DF 决定，flags 保持。 | [GCA-STRLOAD]、[QC] C17 |
| C50 | `CMPSB` / `CMPSW` / `CMPSL`，无 REP | E | 按 1/2/4 字节零扩展加载 a=[SI]、b=[DI]；计算同宽 a−b 的 flags；随后不置标志地更新两个指针。B/W 的 NZCV 可用两输入左移 24/16 位后 CMPW 产生；PF/AF 另用未缩放的源结果计算。 | 不能颠倒源减目的；左移比较只解决 N/Z/C/V，不能拿缩放后的低字节计算 PF。L 使用普通 CMPW；精确故障中断时的部分进度另需异常契约。 | [GCA-STRCMP]、[GC2]、[QC] C18 |
| C51 | `SCASB` / `SCASW` / `SCASL`，无 REP | E | 取 a=AL/AX/EAX 的对应位宽值，按宽度加载 b=[DI]；按 C50 方式生成 a−b 的 flags；随后仅更新 DI 映射值。 | 必须保留原累加器值及高位；不能把它改成只输出相等布尔值。PF/AF 需要原始同宽比较结果，DF 决定步长。 | [GCA-STRSCAN]、[GC2]、[QC] C19 |
| C52 | `REP/REPN` 与 C47–C51 的合法窄字符串组合 | E | 循环入口先测计数零；每轮执行对应窄元素规则，更新指针和计数；重复比较/扫描再按 REP 的 ZF=1 或 REPN 的 ZF=0 条件决定继续。 | 根据前缀和指令是否合法决定重复条件，不把 REPN 任意套给所有字符串操作；MOVS/STOS/LODS 的计数循环不消费 ZF。零次迭代不得修改旧 flags；32 位地址大小形式需独立维护指针/计数截断，未证明时不套本行默认 64 位地址规则。 | [GCA-STRMOV]、[GCA-STRCMP]、[GC4]、[QC] C20 |
| C53 | `PUSHQ $imm`，已证明为可重建的局部值保存 | E | 先按原编码的 imm8/imm32 规则符号扩展到 64 位，用 MOVD 构造该值，再保存到预分配 8 字节逻辑栈槽；编译期更新逻辑栈深度。 | Go 文本看似正的十六进制/十进制立即数也不能绕过 PUSH 的符号扩展语义；不是任意 imm64 压栈。沿用 C07 的帧和 GC 分析，不逐条减目标硬件 RSP。 | [GCA-PUSH]、[GC6]、[QC] C09 |
| C54 | `PUSHQ (BX)` 等不依赖 SP 的内存源 | E | 先按旧源地址 `MOVD (R1), R5` 读取完整值，再写预分配的逻辑栈槽并更新编译期栈深度。 | 原输入值必须在压栈位置更新前读取；需证明源地址和逻辑栈槽已正确映射，目标临时寄存器可用，访问为普通有效内存。源地址与原硬件 SP/栈布局相关时转 C56。 | [GCA-PUSH]、[GC6]、[QC] C09 |
| C55 | `POPQ (BX)` 等不依赖 SP 的内存目的 | E | 从重建的栈顶槽读取旧值到临时寄存器，按源 POP 顺序推进逻辑栈状态，再将暂存值写入已映射目的地址。 | 仅当目的地址不依赖被改变的 SP，且指针/槽位别名和普通有效访存已经证明时适用；不能生成不存在的内存到内存 MOVD。依赖 SP 的目的地址转 C56。 | [GCA-POP]、[GC6]、[QC] C10 |
| C56 | `PUSHQ SP`、`POPQ SP`、`PUSHQ off(SP)`、`POPQ off(SP)` 等硬件 SP 别名形式 | U | 无通用规则；需完整源栈地址与目标帧关系 | PUSH SP 需要原 SP 值；以 SP 寻址的 PUSH 和 POP 还具有不同的地址计算时点，POP SP 的最终 SP 又来自弹出值。不能把这些语义化成普通槽位保存。解除条件是建立可证明的源逻辑 SP、地址重定位与提交顺序，且与 Go 栈搬迁/GC 兼容。 | [GCA-PUSH]、[GCA-POP]、[GC6]、[QC] C09–C10 |
| C57 | `PUSHW` 的普通寄存器/立即数/内存源；`POPW` 的普通寄存器/内存目的；均不依赖 SP 别名 | E | 按 2 字节逻辑栈步长分配/回收槽；PUSHW 取低 16 位或原编码扩展后的立即数并以 MOVH 保存；POPW 用 MOVHU 读取，再向寄存器 BFI 低 16 位或向内存 MOVH 写入。 | 源操作数求值/POP 目的地址顺序仍按 C54/C55；不影响寄存器其余位。目标物理帧继续满足 16 字节 RSP 对齐；只有逻辑栈深度和所有槽位均可静态重建时采用。FS/GS 或 SP 别名不包含在此行；POPW 没有立即数目的形式。 | [GCA-PUSH]、[GCA-POP]、[GC6] |
| C58 | `PUSHQ FS/GS`、`POPQ FS/GS` | U | 无通用规则；按段寄存器状态语义单独设计 | 这些不是普通通用寄存器保存，涉及 selector、段状态、权限及后续 FS/GS 访存；不能把 selector 当作目标线程基址。解除条件是定义源环境与目标 TLS/运行时状态的对应关系。 | [GCA-PUSH]、[GCA-POP]、[GCA-FSGS] |
| C59 | `RDRANDW/L/Q` | U | 无通用规则；需目标随机接口及结果状态约定 | 除随机值，还要定义成功 CF、失败返回、重试策略及 W/L/Q 写回；目标 RNDR 或系统随机接口的可用性与失败契约不能假定相同。解除条件是调用方允许的随机性契约和完整状态映射已明确。 | [GCA-RANDOM] |
| C60 | `RDSEEDW/L/Q` | U | 无通用规则；需种子熵源接口约定 | 不能仅因 RDRAND 也给随机数就视为同一服务；需明确种子用途、熵源要求、CF 成功状态、失败与重试，以及目标接口能力。 | [GCA-RANDOM] |
| C61 | `RDFSBASEL/Q` / `RDGSBASEL/Q` | U | 无通用规则；读取目标线程环境必须经过平台协议 | 读取的是 x86 FS/GS 基址，不是普通寄存器值；目标线程指针寄存器与 Go g/TLS 角色未必相同，L 形式还截取并零扩展低 32 位。解除条件是明确源 FS/GS 实际用途、OS 启用条件和目标基址接口。 | [GCA-FSGS] |
| C62 | `WRFSBASEL/Q` / `WRGSBASEL/Q` | U | 无通用规则；需 OS/Go runtime 协调的线程状态更新 | 写基址可能影响所有后续线程局部访问；不能替换为无条件 MSR 某个 ARM 线程寄存器。需证明权限、地址合法性、L/Q 输入规则及运行时保留状态。 | [GCA-FSGS]、[GC6] |
| C63 | `FXSAVE/FXRSTOR`、`FXSAVE64/FXRSTOR64` | U | 无通用规则；需明确定义保存区和浮点环境序列化格式 | 这些保存/恢复 x86 指定布局的 x87/MMX/SSE 与控制状态；不能直接保存若干 ARM V 寄存器就保留格式与异常状态。解除条件是上层允许的状态表示、对齐/访问范围和恢复语义均已定义。 | [GCA-FXSTATE] |
| C64 | `XSAVE/XSAVE64`、`XSAVEOPT/XSAVEOPT64`、`XSAVEC/XSAVEC64`、`XSAVES/XSAVES64` | U | 无通用规则；需实现或替代源扩展状态保存协议 | 各形式的掩码、保存区布局、组件启用、优化/紧凑布局及 supervisor 状态不同；不能把系列统写为“保存 SIMD”。解除条件是固定实际组件集合、可观察字节格式、权限与目标状态契约。 | [GCA-XSTATE] |
| C65 | `XRSTOR/XRSTOR64`、`XRSTORS/XRSTORS64` | U | 无通用规则；需与 C64 配对的状态恢复协议 | 恢复哪些组件、未指定组件如何处理、非法格式/掩码与权限检查都影响结果；需验证保存区格式及目标可恢复状态，不能直接加载若干目标向量寄存器。 | [GCA-XSTATE] |
| C66 | `XGETBV` / `XSETBV` | U | 无通用规则；分别重建扩展状态查询和控制接口 | XCR 状态与 ARM 特性寄存器没有逐位对应；查询与设置的权限也不同。解除条件是确定所访问索引、源组件使能含义、目标能力判定以及修改接口；单凭 CPUID 映射不足。 | [GCA-XBV] |
| C67 | `CLFLUSH` / `CLFLUSHOPT` / `CLWB` | U | 无通用规则；需缓存一致性/持久化协议 | 各自的刷新、失效、写回及排序效果不同，且作用粒度依缓存行；不能统一替换为 DMB 或任意 DC 指令。解除条件是明确内存类型、维护范围、持久化要求、所需屏障和用户态可用接口。 | [GCA-CACHE] |
| C68 | `CLDEMOTE` | U | 本表没有通用目标缓存降级规则 | 指令是缓存放置提示，但 PRFM、DC 维护操作不自动表达相同用途；需先定义是否允许忽略/替换此性能提示，以及有无依赖缓存/计时可观察状态的行为，再选择目标策略。 | [GCA-CACHE] |
| C69 | `XBEGIN` / `XEND` / `XABORT` / `XTEST` | U | 无通用规则；需整体事务与失败路径设计 | RTM 涉及 speculative 状态、冲突、回滚、XBEGIN 回退标签、EAX 失败码及 XTEST 的 ZF；不能逐条映射为普通分支/屏障。解除条件是识别完整事务及回退协议，并提供目标等价机制或经上层认可的替代。 | [GCA-RTM] |
| C70 | `XACQUIRE` / `XRELEASE` 与合法内存操作组合 | U | 无通用规则；需将 HLE 前缀与被修饰操作一起分析 | 它们不是独立的获取/释放屏障指令，不能直接替换为 DMB。解除条件是验证原锁协议、事务提示是否可忽略、失败回退行为及对应原子内存序，然后整体生成目标序列。 | [GCA-RTM]、[QC] C29 |
| C71 | `MONITOR` / `MWAIT` | U | 无通用规则；需系统级等待协议 | 受监视地址范围、唤醒条件、权限、异常与调度行为由执行环境决定；不能用 WFE/WFI 逐条代替。解除条件是明确这些环境语义，并提供目标监视/等待与唤醒机制。 | [GCA-WAIT] |
| C72 | `UMONITOR` / `UMWAIT` / `TPAUSE` | U | 无通用规则；需目标等待/超时接口 | 用户态等待仍涉及受监视地址、时限、控制输入和结果状态，不能归入已覆盖的 PAUSE 提示。需确认源扩展开启、时间单位、目标唤醒及超时契约后设计替代。 | [GCA-WAIT] |
| C73 | `RDPID` | U | 无通用规则；需环境身份值的明确定义 | 读取的身份值不能由目标核心编号或线程 ID 任意替代；应确认调用方用途与 OS 提供的源值含义，再定义目标接口和写回。现有 RDTSC/RDTSCP 行不自动覆盖独立 RDPID。 | [GCA-FSGS] |
| C74 | `RDPMC` | U | 无通用规则；需性能计数接口契约 | 计数器索引、事件含义、位宽、溢出、权限和迁核行为都依环境；不能假定目标 PMU 计数器具有相同事件或编号。 | [GCA-SYSREAD] |
| C75 | `RDPKRU` / `WRPKRU` | U | 无通用规则；需内存保护权限模型 | PKRU 的键与读写权限属于源页保护模型，不等同 ARM 普通状态寄存器；解除条件是确定受保护映射、权限变更和异常效果的目标实现及运行时协调。 | [GCA-PKRU] |
| C76 | `ENDBR64` | U | 无通用规则；需确认间接分支保护契约 | 启用 CET 时它是合法间接入口标记，不能默认删除或用 ARM BTI 名称替换。解除条件是确认源 CET 模式、目标入口检查机制、链接/装载属性和全部间接跳转目标；仅在已证明无保护语义要求的场景才能另作空操作化简。 | [GCA-CET] |
| C77 | `CLI` / `STI` | U | 无通用规则；需中断与权限模型 | 源 IF、特权检查及 STI 的中断抑制时序不等同目标 DAIF 操作。解除条件是明确特权执行环境、事件投递和目标中断控制接口。 | [GCA-SYSTEM] |
| C78 | `CLAC` / `STAC` | U | 无通用规则；需 SMAP/访问权限协议 | 修改 x86 AC 及其权限语义，不能直接复用 ARM NZCV 或笼统的访问允许位。解除条件是确定源保护用途、权限与目标访问控制机制。 | [GCA-SYSTEM] |
| C79 | `CLTS` | U | 无通用规则；需源任务/浮点状态管理模型 | 清除 x86 CR0.TS，关系到后续设备不可用异常与系统调度；目标没有可按名称对应的用户态操作。需明确内核/运行时如何管理该状态再改写。 | [GCA-SYSTEM] |
| C80 | `RDMSR` / `WRMSR` | U | 无通用规则；按具体 MSR 索引另立规则 | 不同索引代表完全不同的架构/设备状态，读取和写入的权限、异常及副作用也不同。解除条件是完整的索引集合、对应语义与目标平台接口已知，不能给整个族一条 MRS/MSR 模板。 | [GCA-SYSREAD]、[GCA-SYSWRITE] |
| C81 | `INVD` / `WBINVD` | U | 无通用规则；需特权缓存维护协议 | 全局缓存失效/写回对共享系统的作用不等同普通内存屏障，也不能直接套用单地址维护。需确定权限、维护范围、数据保存要求及目标全系统协调。 | [GCA-SYSTEM] |
| C82 | `INVLPG` / `INVPCID` | U | 无通用规则；需地址空间与 TLB 协议 | PCID、线性地址和无效化类型没有可按字面替换的 ARM ASID/TLBI 对应；需定义页表、地址空间标识、广播范围及屏障次序。 | [GCA-TLB] |
| C83 | `LGDT` / `LIDT` / `SGDT` / `SIDT` | U | 无通用规则；需描述符表/异常入口环境 | 源表结构、保存区格式、读取权限和异常入口含义属于 x86 执行环境；解除条件是确定数据结构是否仅被读取检查，还是实际装载，以及目标需提供的等价服务。 | [GCA-DESC] |
| C84 | `LLDT` / `LTR`；`SLDTW/L/Q` / `STRW/L/Q` | U | 无通用规则；需 LDT/TSS/selector 状态模型 | 不是普通整数寄存器装载/保存；写入、读取、宽度、权限和描述符验证均需具体定义。目标 Go 用户函数没有可直接对应的任务寄存器协议。 | [GCA-DESC]、[GCA-DESCWIDTH] |
| C85 | `LMSW` / `SMSWW/L/Q` | U | 无通用规则；需源控制寄存器状态协议 | 操作的是 x86 machine status word，不是普通算术 flags；读写位集合与权限需逐项处理。解除条件是已知源控制状态用途及目标系统接口。 | [GCA-DESC]、[GCA-DESCWIDTH] |
| C86 | `SWAPGS` | U | 无通用规则；需内核/用户切换协议 | 交换的是源 GS 基址相关系统状态；不能把它等同于目标两个通用寄存器交换。需明确异常入口、当前模式、配对关系和目标 TLS/每核数据访问协议。 | [GCA-SYSWRITE] |
| C87 | `INB/INW/INL` / `OUTB/OUTW/OUTL` | U | 无通用规则；需端口 I/O 或设备抽象接口 | x86 I/O 端口空间不等同普通内存地址；宽度、端口号、权限、读写副作用及排序需保留。解除条件是设备模型和目标平台 I/O 服务已明确。 | [GCA-PORT] |
| C88 | `INSB/INSW/INSL` / `OUTSB/OUTSW/OUTSL`，含合法 REP 组合 | U | 无通用规则；需端口 I/O 与字符串进度联合模型 | 除 C87 的设备语义，还需 DF、指针/计数、每元素操作次序、权限与部分完成后的恢复；不能当作普通 MOVS 循环。解除条件是这些环境与故障契约均已定义。 | [GCA-PORTSTR]、[QC] C20 |

### 本次补充的固定证据

以下 Go 链接均固定至 Go1.26.10 提交 `4e8c85f5319d999bfd7617fdc191631e5634e3c5`。编码表/样例用于核对源助记符及操作数形式，不代表已验证跨架构语义等价。GCA-QCMP/GCA-QXADD 是上一份 QEMU 文档使用的同一固定提交上的语义实现；其他语义边界继续复用 GC/QC。本文没有生成或运行新的汇编代码。

[GCA-PREF]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1677 "Go x86 四种已注册预取指令"
[GCA-ARMHINT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L280 "Go arm64 PRFM/NOOP 编码与语法"
[GCA-NOPX]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L360 "Go x86 NOP 的 Zpseudo 类型"
[GCA-NOPA]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/doc.go#L129 "Go arm64 NOP 是零宽伪指令，NOOP 是硬件空操作"
[GCA-NOPENC]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2947 "Go x86 NOPW/NOPL 实际编码"
[GCA-PREFMISS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L4200 "PREFETCHW/WT1 仍为 TODO 注释；并非已注册 Go 指令"
[GCA-ATOMICENC]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1646 "CMPXCHG 各宽度、CMPXCHG8B/16B 编码"
[GCA-ATOMICREG]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1279 "CMPXCHG 寄存器/内存形式编码样例"
[GCA-XADDREG]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L10503 "XADD 各宽度寄存器/内存形式"
[GCA-XCHG]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1520 "XCHGB/L/Q/W 编码表"
[GCA-QCMP]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/tcg/emit.c.inc#L1930 "QEMU gen_CMPXCHG：比较、路径写回与失败时不零扩展目的"
[GCA-QXADD]: https://github.com/qemu/qemu/blob/29760efaf96bbe5928f8111881eddbf5ac06439e/target/i386/tcg/emit.c.inc#L4980 "QEMU gen_XADD：快照与同寄存器时最终和胜出"
[GCA-STRMOV]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2686 "MOVSB/MOVSL/MOVSW 字符串编码"
[GCA-STRLOAD]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2207 "LODS 各宽度编码"
[GCA-STRCMP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1259 "CMPS 各宽度编码"
[GCA-STRSCAN]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L5233 "SCAS 各宽度；同文件 L5608 起为 STOS"
[GCA-PUSH]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L4736 "PUSHQ/PUSHW 的立即数、内存、寄存器和 FS/GS 形式"
[GCA-POP]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L4128 "POPQ/POPW 的寄存器、内存和 FS/GS 形式"
[GCA-RANDOM]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1730 "RDRAND/RDSEED 的 W/L/Q 编码"
[GCA-FSGS]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1761 "FSGSBASE 及 L1778 RDPID 注册"
[GCA-FXSTATE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1102 "FXSAVE/FXRSTOR 与 64 形式"
[GCA-XSTATE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1716 "XSAVE/XRSTOR 扩展状态指令族"
[GCA-XBV]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L10576 "XGETBV；同文件 L10698 为 XSETBV"
[GCA-CACHE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L987 "CLDEMOTE/CLFLUSH/CLFLUSHOPT/CLWB 注册"
[GCA-RTM]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1782 "HLE 前缀与 RTM 指令注册"
[GCA-WAIT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go "搜索 AMONITOR/AMWAIT/AUMONITOR/AUMWAIT/ATPAUSE：等待指令注册"
[GCA-SYSREAD]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L4902 "RDMSR/RDPKRU/RDPMC 编码"
[GCA-SYSWRITE]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L10496 "WRFS/GSBASE、WRMSR/WRPKRU；同文件 L5736 SWAPGS"
[GCA-PKRU]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1659 "RDPKRU 与 L1668 WRPKRU 注册"
[GCA-CET]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1099 "ENDBR64 注册"
[GCA-SYSTEM]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go "CLI/STI/CLAC/STAC/CLTS/INVD/WBINVD 系统指令编码表"
[GCA-TLB]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2055 "INVLPG/INVPCID 编码"
[GCA-DESC]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go "LGDT/LIDT/SGDT/SIDT/LLDT/LTR/LMSW 编码表"
[GCA-DESCWIDTH]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1736 "STR、SLDT、SMSW 的 Go 宽度名称与编码"
[GCA-PORT]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/asm6.go#L1118 "INB/W/L；同文件 L1267 起 OUTB/L/W"
[GCA-PORTSTR]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L2041 "INSB/L/W；同文件 L3073 起 OUTSB/L/W"

### 条件跳转：先验证比较方向，再选择分支

**Go amd64 的 `CMPQ AX, BX` 比较 AX−BX；对应 Go arm64 是 `CMP R1, R0`，比较 R0−R1。** 不能套用“所有 Go 指令都是源在前、目的在后”的粗略口诀推断 CMP。源汇编器的实际编码测试与目标测试分别见 [GC9]、[GC2]。

下表专指 `CMPQ`/`CMPL` 已正确变成相应 64/32 位 ARM `CMP/CMPW` 后的**原生 NZCV**；x86 SUB 的 CF 表示“发生借位”，ARM 的 C 表示“没有借位”。因此 `JB/JCS` 对应 **`BLO/BCC`**，而 `JAE/JCC` 对应 **`BHS/BCS`**。8/16 位比较需先解决窄位宽标志表示问题，不能仅把宽度改为 W 就套表。ADD、TEST、移位和软件保存的 x86 标志也必须分别追踪其来源；特别是把 ARM C 翻转后保存为 x86 CF 的实现，应使用那套状态表示的分支规则。

| Go amd64 主名称 | Go 接受的常见别名 | x86 判断条件 | 原生 ARM 比较后的 Go arm64 分支 |
| --- | --- | --- | --- |
| `JEQ` | `JE`, `JZ` | ZF=1 | `BEQ` |
| `JNE` | `JNZ` | ZF=0 | `BNE` |
| `JLT` | `JL`, `JNGE` | SF≠OF | `BLT` |
| `JLE` | `JNG` | ZF=1 或 SF≠OF | `BLE` |
| `JGT` | `JG`, `JNLE` | ZF=0 且 SF=OF | `BGT` |
| `JGE` | `JNL` | SF=OF | `BGE` |
| `JCS` | `JB`, `JC`, `JLO`, `JNAE` | CF=1，即无符号小于 | `BLO` 或 `BCC` |
| `JCC` | `JAE`, `JNB`, `JNC`, `JHS` | CF=0，即无符号大于等于 | `BHS` 或 `BCS` |
| `JHI` | `JA`, `JNBE` | CF=0 且 ZF=0 | `BHI` |
| `JLS` | `JBE`, `JNA` | CF=1 或 ZF=1 | `BLS` |
| `JMI` | `JS` | SF=1 | `BMI` |
| `JPL` | `JNS` | SF=0 | `BPL` |
| `JOS` | `JO` | OF=1 | `BVS` |
| `JOC` | `JNO` | OF=0 | `BVC` |
| `JPS` | `JP`, `JPE` | 结果低 8 位的 1 个数为偶数 | 无单条 NZCV 条件；见 C17 |
| `JPC` | `JNP`, `JPO` | 结果低 8 位的 1 个数为奇数 | 无单条 NZCV 条件；见 C17 |

别名来自 Go1.26.10 汇编器实际注册表 [GC1]，ARM 分支名称来自该版本枚举 [GC3]。例如 AX=1、BX=2 时，源 `CMPQ AX, BX; JB L` 应跳转；目标 `CMP R1, R0; BLO L` 也应跳转。这是比较方向与借位极性的校验例，不能据此省略完整的 flags 活跃性分析。

<a id="metadata"></a>

## Go 伪寄存器、函数元数据与 ABI：8 条检查项

本表仍使用同一分类口径；E 表示需要结合整个函数重建，不是说某个声明必然变成多条机器指令。ABI0 是与汇编配合的稳定约定；ABIInternal 是 Go 编译器内部约定，不能把两者的参数寄存器规则混在一起。两种约定在 ARM64 都受目标帧结构和栈对齐约束。[GC6]

| 编号 | Go amd64形式 | 类别 | Go arm64形式或展开 | 成立条件/不支持原因 | 证据 |
| --- | --- | --- | --- | --- | --- |
| M01 | `TEXT ·f(SB), flags, $frame-args` | E | 保留声明结构，按 ARM64 帧、参数/返回布局与局部槽位重新计算 `frame/args/flags` | amd64 frame 数值不能证明 ARM64 帧正确；LR/FP 保存、汇编器生成序言和新增临时槽位都会影响布局。 | [GC6]、[GC7] |
| M02 | `arg+off(FP)` / `ret+off(FP)` | E | 按 Go 函数签名与 ABI0 布局重新确认同名 `FP` 引用及 offset | FP 是虚拟参数基址，不是硬件 BP/R29。不能固定加减一个“返回地址差值”；应让目标汇编器解释已确认的 ABI0 参数符号。 | [GC6]、[GC7] |
| M03 | `·name(SB)` / `name<>(SB)` 符号引用 | E | 保留对应 Go 符号形式，分别生成目标架构的加载、存储、取址或调用语句 | SB 是链接符号基址语法，不是物理寄存器。须区分数据/函数、内容/地址、重定位与 ABI 入口；静态符号还需保留文件作用域。 | [GC7] |
| M04 | `local-off(SP)` 与硬件 `SP` | E | 重新分配命名局部槽；需要真实栈指针时明确使用目标 `RSP` | 命名 SP 是伪寄存器；amd64 硬件 SP 与 ARM64 RSP 的槽位布局不同。ARM64 RSP 始终按 16 字节对齐，不能只作寄存器重命名。 | [GC6]、[GC7] |
| M05 | `PCDATA $index, $value` | E | 根据新控制流、调用点和活跃状态重新定位/计算 PCDATA | 安全点、栈图索引等状态按程序位置生效；展开、插入调用或改变指针活跃性时，原指令位置与值不能自动视为有效。 | [GC7]、[GC10] |
| M06 | `FUNCDATA $index, symbol(SB)`、`GO_ARGS`、`NO_LOCAL_POINTERS` | E | 根据目标参数、局部槽、栈对象和返回值状态生成或引用正确元数据 | 不能给含活跃指针的新槽位误标 `NO_LOCAL_POINTERS`；有 Go 声明的参数图、局部图与额外对象信息需分别确认。 | [GC7]、[GC10] |
| M07 | `NOSPLIT` / `NOFRAME` | E | 仅在目标函数仍满足其条件时保留这些 TEXT 标志 | NOSPLIT 是省略栈分裂检查，不是允许任意栈增长；NOFRAME 也不能规避非叶函数的 LR 保存等义务。展开引入帧或调用后需重新验证。 | [GC7]、[GC11] |
| M08 | ABI0 汇编入口与 ABIInternal 调用边界 | E | 明确每个入口/调用的 ABI，按目标约定安排参数、结果、包装与保留状态 | 用户汇编通常通过 ABI0 和工具链包装与 Go 连接；不能照搬 amd64 ABIInternal 的寄存器布局。目标 R18 保留，R27 为汇编器临时，R28/R29/R30 分别具有 g/FP/LR 职责。 | [GC6] |

### 本节证据索引

Go 指令形式的证据来自 **Go1.26.10** 的源码和测试，提交 `4e8c85f5319d999bfd7617fdc191631e5634e3c5`。QEMU 语义索引复用[上一份参考文档](plan9-corpus-integration.md#missing-qemu)。

[GC1]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/arch/arch.go#L132 "GC1：Go amd64 Jcc 主名与别名"
[GC2]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64.s#L84 "GC2：Go arm64 指令语法与编码测试；CMP、DMB、CBZ、RET、JMP/CALL 等"
[GC3]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/anames.go#L29 "GC3：Go arm64 助记符列表"
[GC4]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/x86/anames.go#L373 "GC4：Go x86 助记符列表；JCXZQ/JCXZL、LOOPEQ、REPN 等"
[GC5]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/internal/runtime/atomic/atomic_arm64.s#L171 "GC5：Go runtime ARM64 原子实现与特性分派"
[GC6]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/compile/abi-internal.md "GC6：Go ABI0/ABIInternal、ARM64 保留寄存器与帧结构"
[GC7]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/doc/asm.html "GC7：Go 汇编官方说明；伪寄存器、TEXT、指针信息与标志"
[GC8]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/runtime/asm_arm64.s#L439 "GC8：Go ARM64 runtime 的间接 CALL/JMP 形式；对应 amd64 asm_amd64.s"
[GC9]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s#L1205 "GC9：Go CMPQ 操作数与实际编码"
[GC10]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/runtime/funcdata.h "GC10：PCDATA/FUNCDATA 索引及 GO_ARGS/NO_LOCAL_POINTERS 宏"
[GC11]: https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/runtime/textflag.h "GC11：NOSPLIT/NOFRAME 等 TEXT 标志定义"
[QC]: plan9-corpus-integration.md#missing-qemu "QC：QEMU 语义参考中的 C01–C40"

<a id="supplement-20261113"></a>

## 2026-11-13 补充范围与记录

本次沿用 Go 1.26.10 和原 QEMU 固定提交，按前次缺口审计补充，原有条目编号不变。新增 **183 条**：S68–S145 共 78 条，V46–V95 共 50 条，C34–C88 共 55 条；其中 D 27、E 104、U 52。新增范围包括：

- **标量及条件形式**：ADX 双进位链、MULX、BLS/RORX、MOVBE、隐式符号扩展、标志位操作、立即数乘法、双精度移位，以及 CMOV/SET 的条件、宽度和内存形式；同时补充窄位宽算术、比较、位扫描与 BMI 形式。
- **SIMD 与密码学**：水平计算、差值累加、符号选择、舍入乘法、局部搬运/复制/插取、特殊访存、SSE4.2 字符串比较、AES 密钥辅助，以及已有广播、排列、gather 等家族的成员。EVEX/AVX-512 按掩码、压缩/展开、scatter、三输入逻辑、冲突检测和其他子族分别记录条件与缺口。
- **控制、访存与系统状态**：预取与 NOP、双宽比较交换、寄存器读改写、字符串窄位宽、PUSH/POP 其他形式、随机数、FS/GS 基址、扩展状态保存、缓存维护、硬件事务及相关系统指令。

新增条目与初版使用同一 D/E/U 口径。未给出完整语义规则的形式仍列 U，并注明需要补足的条件；现有 U 类总览保留，避免把某个受限子形式的 D/E 推广到整个指令族。不存在命名汇编支持的源形式会明确注明，不以测试文件中的 TODO 注释作为已支持证据。

本轮补充覆盖了审计列出的指令族和形式缺口，仍不是逐 opcode、前缀和操作数组合穷举的完整 AMD64 ISA 数据库。统计按表格记录计算；完整条件族、同族不同宽度及汇编别名可能共用一行。

<a id="corpus-usage-forms"></a>

## 从实际汇编用法补充的受限形式

按操作数、位宽和调用契约匹配。父项继续提供族级说明，补充条目只覆盖其具体形态。向量条目的分路线条件见 CSV。普通数据搬运与计算可以组合成内核，系统调用、运行时栈、跨平台 ABI 和特殊同步需按实际边界重新分析。

### 标量整数与位操作

| 编号 | 父项 | Go amd64 形式 | 类别 | Go arm64 形式或展开 | 成立条件 | 依据 |
|---|---|---|---|---|---|---|
| S146 | S05 | MOVLQZX BX, AX 或 MOVLQZX 4(BX), AX | D | 寄存器用 MOVWU R1, R0；4 字节普通内存源用 MOVWU 4(R1), R0。 | 低 32 位写入并清高 32 位，保持标志位。内存源保持实际 4 字节读取、有效地址和已证明的对齐，符号或组合寻址按相应规则处理。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| S155 | S49 | `BSFQ src, dst` 后紧接按非零跳转及零输入写入 `$64` 的分支块 | E | 源值在 `R1` 时使用 `RBIT R1, R2`，随后 `CLZ R2, R0`。返回无符号 64 位值的尾零个数，输入零返回 64。 | 覆盖源零输入路径明确写 64 的整体行为。源 ZF 必须仅用于块内分支或按需重建，其他后续结果及访存边界另行核对。若源来自内存，先保持 8 字节读取。S49 的单条位扫描边界仍适用。 | [依据 1](https://github.com/golang/go/blob/go1.16.15/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 2](https://github.com/golang/go/blob/go1.16.15/src/math/bits/bits.go) |
| S156 | S50 | `BSRQ src, dst` 后紧接按非零跳转及零输入写入 `$64` 的分支块 | E | 源值在 `R1` 时使用 `CLZ R1, R2`、`CMP $64, R2`、`EOR $63, R2, R3`、`CSEL EQ, R2, R3, R0`。非零返回最高置位的从零计数索引，零返回 64。 | 只覆盖该块的索引输出与零输入约定。源 ZF 仅供块内选择，其余后继依赖须单独完成。结果是位索引，按位生成单比特掩码或返回位长的调用方须另做契约核对。 | [依据 1](https://github.com/golang/go/blob/go1.16.15/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 2](https://github.com/golang/go/blob/go1.16.15/src/math/bits/bits.go) |
| S157 | S63 | `DIVQ divisor` 无符号双宽形式，调用路径已保证 `0 < divisor` 且 `DX < divisor` | E | 将初始低半、初始高半、除数分别绑定 R1、R2、R3。若已证明高半为 0，可直接 UDIV R3, R1, R8；MSUB R3, R1, R8, R2；MOVD R8, R1，得到商和余数。是否在通用路径增加 CBNZ R2 分派须用同机基准验证；非零高半沿用以下恢复除法。<br>将初始低半、初始高半、除数分别绑定 `R1`、`R2`、`R3`，循环计数 `R6 = 64`。<br>循环 `ADDS R1, R1, R1`、`ADCS R2, R2, R2`、`BCS sub`，否则 `CMP R3, R2`、`BLO next`。<br>减法路径 `SUB R3, R2, R2`、`ORR $1, R1, R1`。<br>共同路径 `SUB $1, R6`、`CBNZ R6, loop`。最终 `R1` 是商，`R2` 是余数。 | 使用无符号比较证明源路径避开除零与商溢出异常，不能从源存在分支就推断证明已经完成。每轮先移入余数的位来自低半左移的进位，依余数移位进位或与除数比较选择减法。保留源前置错误合同和目标暂存器约束。数据依赖分支可能暴露操作数信息，允许数据依赖控制流的合同才适用。 快路径同样要求除数非零；R8 必须是空闲临时值，余数在覆盖旧低半 R1 前计算。MSUB 的 Go 次序为 Rm、Ra、Rn、Rd，因此此处 R2=旧R1−R8×R3。高半已静态证明为零时可省分派；动态分派只在同环境统计验证收益且非零高半关键场景无显著回退后启用。 | [依据 1](https://github.com/golang/go/blob/go1.16.15/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 2](https://github.com/golang/go/blob/go1.16.15/src/math/bits/bits.go)、[依据 3](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) |
| S160 | S49 | 等值比较路径中的 8 字节 MOVQ/XORQ，非零时 BSFQ 或 TZCNTQ 后右移 3，返回首个不等字节 | E | 两侧已确认各有 8 字节可读时使用 MOVD；EOR 得差异，CBZ 跳到继续比较，非零值 RBIT 后 CLZ 再右移 3。 | 小端字节顺序。限定非零差异上的计数，源 flags、临时掩码及零输入的计数结果独立核对。读取范围为两片实际可读长度的较短值。任意未对齐地址只在目标普通内存允许该访问时采用。短尾按实际剩余长度处理。 | [依据 1](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s)、[依据 2](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/doc.go) |
| S161 | S32 | ADDQ 后紧接 ADCQ $0，回加 64 位无符号加法进位以构造反码和 | E | 用 ADDS 获取 64 位进位，随即 ADC ZR 回加到结果。网络序反码求和可将完整 8 字节小端加载经 REV 处理，再以 64 位进位链累加与分段折叠。 | 只在两个源操作数的无符号和以及最终回加结果可观察时使用。进位消费前不得插入改标志操作。折叠到 16 位需要回加所有高位并保留 0x0000 与 0xffff 两种零，奇数尾字节处在高半，校验字段是否取反按 API 决定。跨调用奇数字节拆分要保留对齐奇偶状态。 | [依据 1](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s)、[依据 2](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/doc.go)、[依据 4](https://www.rfc-editor.org/rfc/rfc1071.html) |
| S162 | — | `MOVQ $imm64, AX`（imm64 超出 32 位有符号范围，无法以单条 arm64 MOVD 立即数编码） | E | 展开为 MOVZ + 3×MOVK 四条。编码：MOVZ `0xd2800000\|imm16<<5\|Rd`，MOVK LSL#16/32/48 分别为 `0xf2a00000`/`0xf2c00000`/`0xf2e00000` 基。运行时生成机器码时逐条以小端 uint32 写入（16 字节序列）。 | 仅当 imm64 不能以单条 arm64 指令编码时使用。目标寄存器不含 R18/R27–R30；若承载闭包上下文（arm64 R26）须确认 Go 内部 ABI 合同（见 go-runtime-abi 参考）。MOVZ/MOVK 不影响 NZCV。 | [依据 1](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s)、[依据 2](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/asm7.go) |

### 向量移动、运算与重排

| 编号 | 父项 | Go amd64 形式 | 类别 | Go arm64 形式或展开 | 成立条件 | 依据 |
|---|---|---|---|---|---|---|
| V126 | V02 | MOVOA (AX), X0 或 MOVOA X0, (AX) | D | 已知 16 字节对齐时分别用 VLD1 (R0), [V0.B16] 与 VST1 [V0.B16], (R0)。 | Go amd64 的 MOVOA 是对齐 128 位移动的别名。保留完整访存宽度；须证明源要求的对齐成立、无精确故障依赖。legacy XMM 写入保留高部，若高部活跃需单独表示。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| V127 | V28 | VPSRLQ $imm8, X0, X1，VEX.128 无掩码寄存器形式 | D | 立即数为 0 使用 VMOV；1–63 使用 VUSHR $imm8, V0.D2, V1.D2；64–255 用 VEOR 清目标。 | 逻辑右移逐个 64 位 lane，计数不取模。VEX 写入的源上部清零须已满足或证明后续不可观察。向量计数、EVEX 掩码和访存另核。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| V128 | V17 | VPMULUDQ X1, X0, X2，VEX.128 寄存器形式 | E | 取两个输入的 S[0] 与 S[2]，分别以零扩展的 32 位数做 64 位乘法，依次结果写入 D[0]、D[1]。可使用 VMOV/MUL/VMOV。向量扩宽乘法拼接前需核实工具链对目标形式的支持。 | 只使用偶数 lane，输出两个完整 uint64 乘积；不能用全 lane 32 位低半乘法。目标别名输入时先保存待用源元素。VEX 上部清零须满足或不再被读取。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| V129 | V19 | VPUNPCKLQDQ X1, X0, X2 或 VPUNPCKHQDQ X1, X0, X2 | D | VEX.128 寄存器形式分别用 VZIP1 V1.D2, V0.D2, V2.D2 和 VZIP2 V1.D2, V0.D2, V2.D2。 | 低或高半的第一个输出元素来自第二个源操作数 X0。VEX 上部清零须满足或不再被读取；YMM 每个 128 位分组独立，需分片。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| V130 | V20 | VPMOVZXDQ X0, X1，VEX.128 寄存器形式 | D | VUXTL V0.S2, V1.D2。 | 仅读取低两个 uint32，零扩展成两个 uint64。内存源应精确读取 8 字节后再扩宽。VEX 上部清零须满足或不再被读取；更宽目的或 EVEX 掩码另核。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| V131 | V22 | VPSHUFD $imm8, X0, X1 或 VPSHUFD $imm8, Y0, Y1，VEX 无掩码寄存器形式 | E | 对每个 128 位分组生成 16 个 VTBL 字节索引，目标 dword j 对应源 dword (imm8 >> (2*j)) & 3。依次复制该 dword 内 4 字节。 | YMM 的两个 128 位分组独立应用相同立即数。至少保护一份源分组及索引，保持 dword 内字节顺序。VEX 上部清零须在所有可见位置满足。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| V132 | V33 | VBROADCASTI128 (AX), Y0，VEX.256 内存源 | E | 用 VLD1 一次读取 16 字节到低分组，再用 VMOV 复制到高分组。 | 复用同一个 128 位块，保留整个块的顺序。访存只读取原地址的 16 字节；不应当成单 dword 广播或读取 32 字节。保留 x86 源形式要求的访存边界和上部状态。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| V133 | V103 | VGF2P8AFFINEQB.BCST $imm8, (AX), Zdata, Zdst，EVEX m64 广播形式 | E | 从内存读取一个 64 位矩阵，并在每组 8 个数据字节复用。对每个数据字节按 V103 的行/位顺序计算仿射输出。 | 仅所列省略掩码的 m64 广播。必须保留实际 8 字节访存宽度；运行中矩阵由一次读取取得。非广播、有效 EVEX 掩码、访存异常协议和逆元形式另核。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/arch/arch.go) |
| V145 | V26 | 两次 PCMPEQB 比较同组字节，POR 合并，PMOVMSKB 后用非零结果的 BSFL 或 BSRL 定位首个或末个匹配 | E | 用 VCMEQ 生成两组全位掩码，VORR 合并。以 VMOV 读取两个 D lane。最低匹配先取低半片，非零 D lane 用 RBIT 加 CLZ 后除以 8；高半片答案加 8。最高匹配先取高半片，以 (63−CLZ)/8 取得片内字节序号。 | 限定 XMM 字节比较生成的 0/255 掩码、Linux 小端 arm64、完整 16 字节块或受检验的尾部。源掩码仅用于零测试和索引，后续逻辑不读取压缩位掩码或剩余 flags。全零单独走未命中。YMM 需按源字节顺序处理两个 128 位分片。尾部需排除无效 lane，保持首个或末个匹配的方向。 | [依据 1](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s)、[依据 2](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/doc.go) |
| V146 | V13 | ASCII A-Z 分类的 PSUBB/PCMPGTB/PANDN/PADDB 组合，x−193 后与有符号 −103 比较，得到小写转换增量 | E | 对每个原始字节 x 做模 256 的 VADD 得 a=x+63、b=x+37。用 VEOR 和 VAND 计算 a & (a XOR b)，VUSHR $2 后仅取位 5，VORR 到原字节。 | 仅覆盖 ASCII 小写转换中这一范围合同。a 的位 7 为 1 且 b 位 7 为 0 的交集恰为 65..90。保留高位字节，区分 ASCII 与 Unicode。等址或不交叠时可正向写，其他别名另行证明。向量只读写足长块，尾部按真实长度处理。 | [依据 1](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s)、[依据 2](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/amd64enc.s)、[依据 3](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/doc.go) |
| V150 | V24 | VPERMI2D/VPERMI2Q 或 VPERMT2D/VPERMT2Q Src2, Src1, Dst，EVEX.128/256/512 无掩码寄存器形式 | E | 若每张表有 N 个元素，以 j=idx[i] & (2*N-1) 查两张连续逻辑表。I2 以旧 Dst 作 idx，Src1、Src2 为表 0、1；T2 以 Src1 作 idx，旧 Dst、Src2 为表 0、1。把 j 展开为连续的 4 或 8 个字节索引。128/256 位可用 2/4 寄存器的 VTBL，每次生成一组 B16。512 位把每张表作为独立的 4 寄存器表，分别用原索引和按字节减 64 后的索引查询，利用 VTBL 越界置零，再用 VORR 合并。 | 须保存别名情况下仍存活的旧索引和旧表，保持元素内字节顺序。两表查找在整个目标向量范围进行，不能独立按每个 128 位分组重排。VTBL 表寄存器编号连续。需保留可观察的 EVEX 上部清零和原 flags。有效掩码、内存源及广播形式另核。 | [依据 1](https://cdrdv2-public.intel.com/835757/325383-sdm-vol-2abcd.pdf)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L3280)、[依据 3](https://github.com/golang/go/blob/go1.16.15/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://developer.arm.com/documentation/ddi0602/latest/) |
| V151 | V20 | VPMOVSXBW Xsrc, Ydst 或 VPMOVSXBW (AX), Ydst，VEX.256 | E | 把 16 个源字节按 int8 到 int16 的规则符号扩展，形成两个 8 元素分组。目标汇编器接受对应操作数时可用 VSXTL V1.B8, V2.H8 和 VSXTL2 V1.B16, V3.H8；否则用 VMOV V1.B[i], R0、MOVB R0, R0、VMOV R0, Vdst.H[j] 逐元素处理。 | 仅限 VEX.256 的 16 字节源。内存形式使用精确 16 字节加载；存在目标分组与源别名时先保留源。VEX.128 仅取低 8 字节，不能沿用该内存加载。VSXTL/VSXTL2 拼法按实际 Go 汇编器探测；较旧的工具链可直接用逐元素展开。 | [依据 1](https://cdrdv2-public.intel.com/835757/325383-sdm-vol-2abcd.pdf)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/amd64enc.s#L9215)、[依据 3](https://github.com/golang/go/blob/go1.16.15/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://developer.arm.com/documentation/ddi0602/latest/) |
| V152 | V13 | VPMINSQ/VPMAXSQ/VPMINUQ/VPMAXUQ Src2, Src1, Dst，EVEX.128/256/512 无掩码寄存器形式 | E | 逐个提取 D lane 至通用寄存器（例如 VMOV V2.D[0], R1、VMOV V3.D[0], R2），按 64 位 CMP R2, R1 比较并 CSEL 选择，再 VMOV 插入。取小用 signed LT 或 unsigned LO；取大用 signed GT 或 unsigned HI。 | 比较宽度是 64 位；NEON VUMIN/VUMAX 没有 D2 形式。标量 CMP 修改 NZCV，需证明原 flags 不再使用或在展开后恢复。先提取同一 lane 的双方，避免覆盖还在使用的源；更宽向量按 128 位分片。上部清零及掩码和访存另核。 | [依据 1](https://cdrdv2-public.intel.com/835757/325383-sdm-vol-2abcd.pdf)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/asm/internal/asm/testdata/avx512enc/avx512f.s#L3776)、[依据 3](https://github.com/golang/go/blob/go1.16.15/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://developer.arm.com/documentation/ddi0602/latest/) |
| V153 | V86 | 经反汇编确认的 AVX-VNNI VEX.128/VEX.256 无掩码 VPDPBUSD 寄存器形式，含 BYTE/LONG 编码 | E | 每四个字节生成一个 dword。第二个显式源 Src1 提供 unsigned byte，第一个显式源 Src2 提供 signed byte。每组先取旧目标 dword，然后逐对零扩展和符号扩展，用 MADDW 累加四对乘积，以模 2^32 写回。 | 仅此 VEX 非饱和形式。Go 助记符的实际编码可能为 EVEX，不以注释或拼写作 VEX 证据。若外围有 XOR 0x80 或加减修正，先确认整个调用是 u8×u8、s8×s8 还是 u8×s8，再决定保留修正或整体改写。须保留源及旧目标别名、上部清零和 flags；内存源、饱和后缀以及 EVEX 依各自规则。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.26.10/src/cmd/internal/obj/x86/avx_optabs.go#L3056)、[依据 3](https://github.com/golang/go/blob/go1.16.15/src/cmd/asm/internal/asm/testdata/arm64.s)、[依据 4](https://developer.arm.com/documentation/ddi0602/latest/) |

### 控制流、同步与系统边界

| 编号 | 父项 | Go amd64 形式 | 类别 | Go arm64 形式或展开 | 成立条件 | 依据 |
|---|---|---|---|---|---|---|
| C89 | — | Go Plan 9 `FSTCW m16`、`FLDCW m16` 的 x87 控制字序列 | U | 根据调用方实际可观察的精度、舍入、异常和保存格式重建接口。 | x87 控制字保存与装载为 16 位，并具有 x87 的控制语义。Go 的 `FSTCW` 实际编码需按汇编器核对，包括源是否另有等待指令。若状态参与作用域内浮点运算、跨调用保存或二进制协议，须按目标实现逐项处理。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.16.15/src/cmd/internal/obj/x86/asm6.go) |
| C90 | C39 | 将 AX、DX、BX、CX 置零后执行 `LOCK CMPXCHG16B (base)` 并使用 AX:DX 作为原值的快照惯用法 | U | 使用经确认的目标 128 位原子快照或由所有相关读取和写入共同遵守的同步协议。保留返回的完整内存对及调用方所需的排序。 | 源操作对齐和内存可写条件仍适用。对比成功时写回相同值，失败时返回比较到的原对。目标需要证明不撕裂的快照以及成功、失败路径的排序。不得从 `LDP` 或单次 `LDAXP` 推断所需原子性。Go 的 `CASPD` 是不含取得和释放位的编码，是否满足合同需独立论证。涉及 GC 指针还须检查生命周期与写屏障。 | [依据 1](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)、[依据 2](https://github.com/golang/go/blob/go1.16.15/src/cmd/internal/obj/arm64/asm7.go) |
| C91 | C16 | `CMPQ AX, $0xfffffffffffff001; JLS ok` 或严格边界的 `JCS ok` | E | 对 64 位原返回值保留无符号比较。源 `JLS` 用 `MOVD $-4095, Rt`、`CMP Rt, R0`、`BLS ok`。源 `JCS` 用 `CMP Rt, R0; BLO ok`，此常量也可用 `CMN $4095, R0; BCC ok`。 | 源 `JLS` 使 -4095 落入成功分支，源 `JCS` 和目标 `CMN/BCC` 则把 -4095 留给错误分支。按源行为迁移时保持边界；若按目标 Linux 约定把无符号 [-4095,-1] 分类为错误，先确认调用方合同。比较本身不覆盖系统调用号、寄存器或运行时记账，参见 C30。核对 -4096、-4095、-4094、-1、0 与比较之后的标志活性。 | [依据 1](https://github.com/golang/go/blob/go1.16.15/src/syscall/asm_linux_amd64.s)、[依据 2](https://github.com/golang/go/blob/go1.16.15/src/syscall/asm_linux_arm64.s)、[依据 3](https://github.com/bminor/glibc/blob/glibc-2.40/sysdeps/unix/sysv/linux/x86_64/sysdep.h) |
| C92 | C03 | `JMP (Rn)` 等经寄存器间接跳转（指针已证明为 Go funcval 或已验证的 arm64 代码入口） | E | 展开为 `LDR Rm, [Rn]` 取 funcval 首字即代码入口，再 `BR (Rm)`。若 Rn 为闭包上下文寄存器（amd64 RDX / arm64 R26），LDR+BR 与源 `JMP [RDX]` 语义精确对齐。 | 指针来源必须已证明：指向 Go funcval（闭包上下文寄存器合同见 go-runtime-abi 参考）或经阶段 5 验证的 arm64 代码入口。源 x86 代码地址不能直接用作 ARM64 目标。Rm 不得与 Rn 相同。本行是 C03 U 分类的受限解除路径。 | [依据 1](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/runtime/asm_arm64.s)、[依据 2](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/runtime/abi-internal.md)、[依据 3](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s) |
| C93 | — | 运行时生成的 JMP rel32 相对跳转编码（如函数打桩库在运行时写入跳转指令字节） | E | 改为 B rel26 编码：`0x14000000\|imm26`。语义差异：①基准——amd64 以指令尾（PC+5）为基准，arm64 以指令自身地址为基准；②范围——amd64 ±2GiB，arm64 ±128MiB，超范围经 C92 间接跳转；③对齐——arm64 要求 4 字节对齐。 | 仅用于运行时机器码生成场景；汇编文本层 JMP L 直接翻译不走本行。基准差异是最高频错因：arm64 偏移 = 目标地址 − 分支指令地址（不减 4）。范围校验和 4 字节对齐须在生成侧强制执行。 | [依据 1](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/internal/obj/arm64/asm7.go)、[依据 2](https://github.com/golang/go/blob/4e8c85f5319d999bfd7617fdc191631e5634e3c5/src/cmd/asm/internal/asm/testdata/arm64enc.s) |

### Go 函数入口和元数据

| 编号 | 父项 | Go amd64 形式 | 类别 | Go arm64 形式或展开 | 成立条件 | 依据 |
|---|---|---|---|---|---|---|
| M09 | M08 | 固定符号尾跳转的无栈帧跳板，`TEXT ·entry(SB), NOSPLIT, $0-N` 后直接 `JMP ·callee(SB)` | E | 同一已证实 ABI0 签名和参数/返回区下，使用目标零局部帧入口直接 `JMP ·callee(SB)`，将调用方返回地址保留给被调函数。 | 需证明源和目标入口的真实调用约定、相同参数及结果布局、零局部帧、无桥接保存和无活跃局部指针。跨平台外部符号、混合 ABI 和回调桥需要另核对系统调用约定、栈对齐及寄存器搬运。验证目标链接器实际重定位。 | [依据 1](https://go.dev/doc/asm)、[依据 2](https://go.dev/src/cmd/compile/abi-internal)、[依据 3](https://github.com/golang/go/blob/go1.16.15/src/cmd/asm/internal/asm/testdata/arm64.s) |

<a id="maintenance"></a>

## 覆盖范围、CSV 与维护

| 范围 | D 可直接转换 | E 展开或整体改写 | U 暂不支持 | 合计 |
| --- | ---: | ---: | ---: | ---: |
| 标量整数 | 67 | 80 | 5 | 152 |
| SIMD/浮点/密码学 | 18 | 101 | 20 | 139 |
| 控制流/栈/原子/系统 | 9 | 30 | 54 | 93 |
| Go函数与元数据 | 0 | 9 | 0 | 9 |
| **全部记录** | **94** | **220** | **79** | **393** |

这些是形式或指令族的记录数，不是唯一助记符数、机器指令数或现有工具覆盖率。同一操作可因 flags 活跃性分成多行，寄存器交换也在标量和控制章节各有一行以便查阅。9 条元数据规则描述函数级工作，不属于硬件指令；16 行条件跳转补充表已经由 C16/C17 覆盖，不重复计入 CSV。

本表优先覆盖常见整数、数据移动、位操作、SIMD、控制流及 Go 函数边界；未逐编码枚举全部 x86 扩展、所有内存/立即数形式、所有宽度与别名。E 给出的是本文采用的可行展开路线，不是最短序列证明；如果能证明更强前提，某些实例可以降为 D。U 表示本资料未给出可安全通用套用的规则，解除条件见各行，不应简单转换为“当前工具不支持”的报错名单。

### CSV 字段

实际源指令的检索键保存在同目录的 [amd64 助记符索引](go-plan9-amd64-mnemonics.json)。通过稳定 ID 关联 CSV 的完整规则。缩写、已确认的 Go 别名和各宽度的完整助记符按[维护约定](plan9-corpus-integration.md#更新检查)同步登记。

[CSV 附件](../../../assets/plan9-arm64/go-plan9-amd64-arm64-mapping.csv) 使用 UTF-8 BOM，便于电子表格软件识别中文；包含与主表对应的全部 390 行。原11列和13列鲲鹏路线字段保留，本轮追加 `parent_id`，共25列；已有向量记录和补充的受限向量形式按 CSV 逐条记录路线。其他记录按适用性填写路线字段。KR01–KR57为路线索引，不作为额外指令记录重复计数。字段如下：

| 字段 | 含义 |
| --- | --- |
| `id` / `section` | 稳定条目编号及章节分类。 |
| `parent_id` | 受限子规则所对应的原条目。每条只覆盖明确写出的源形式及条件。 |
| `amd64_plan9` | 源语句、形式或指令族描述，部分含文档参数。 |
| `category` / `category_name` | D/E/U 单值及中文类别，必须连同条件读取。 |
| `arm64_plan9_or_expansion` | 目标 Go 语句或中文展开步骤；不是可执行模板。 |
| `conditions` | 位宽、状态、访存、ABI、硬件能力或尚待完成的规则。 |
| `evidence_ids` / `evidence_urls` | 章节证据标识与对应链接；多个链接在一个单元格内换行。相对路径以本 CSV 所在目录为基准。 |
| `go_version` / `go_commit` | 基线语法核对版本与固定 Go 源码提交。原快照为 Go 1.26.10，补充条目按各自的验证或资料版本注明。 |
| `vector_route_id` / `target_preference` | KR路线索引及默认候选顺序 `SVE2>SVE>NEON`；非向量例外见路线说明。 |
| `sve2_category` / `sve_category` / `neon_category` | 对该V记录在各路线上的D/E/U单值，必须结合共同前提、具体操作数与路线说明；不是三种硬件的实测支持率。 |
| `sve2_route` / `sve_route` / `neon_route` | 相应分组的路线全文；混合/标量辅助与尚缺命名形式明确标注。 |
| `vector_route_conditions` | 此组补充条件；同时继承原 `conditions` 和鲲鹏章节共同合同。 |
| `vector_evidence_ids` / `vector_evidence_urls` | 目标路线附加证据；源语义仍沿用原证据列。多个URL在单元格内换行。 |
| `vector_go_version` / `vector_go_commit` | SVE 路线定稿时核对的语法快照（openEuler Go 1.24.6及固定提交），仅作出处：该分支已放弃，不再是目标语法，落码方式见[鲲鹏向量路线](#kunpeng-vector-routes)；NEON基线仍见原版本列。 |

### 本次核对及后续更新方法

本轮对24个存在U分类的向量相关父项复查，新增30条受限E子规则，覆盖其中23个父项；x87完整模型仍U。另将V21、V42、V44、V69的SVE路线缺口补为有条件E。检查366条记录、57条路线、父子关联、证据和CSV一致性；未执行构建、汇编、差分或实机性能验证。

本轮新增鲲鹏路线时，远端核对了固定 openEuler 提交的命名表、编码器、测试与运行时文件，并结合 Linux 能力/VL 文档、厂家能力说明及 Arm A64 ISA 的具体 Operation；发现并记录 `sve.md` 的 WHILELO/ZINDEX 源序与编码器差异。上一轮静态检查27组路线对原95条V记录的完整覆盖、CSV追加字段、分类和证据引用；未执行这些新路线的汇编、差分或性能测试。

本次只读核对了 Go 1.26.10 的助记符表、别名注册、编码器、官方汇编样例、ABI 与 runtime 用例，并参照原 QEMU 文档的语义路径。核心 Go 助记符表、别名表及 amd64/arm64 编码样例的本机文件与上述固定提交的 Git blob 指纹一致。本轮另核对 x86/arm64 编码器、附加编码样例和 AVX-512F 样例的 Git blob 指纹，并读取了 SIMD 补充证据中注明的 Intel 手册章节。另检查了文档表格列数、条目编号、D/E/U 单值、证据引用、链接目标和 CSV 与 Markdown 的一致性。

这属于文档与源码核对，**不构成转换器实现、目标汇编通过或语义等价执行验证**。本轮只更新本 Markdown 及配套 CSV，没有修改 QEMU 参考文档、工程代码或汇编实现，也没有运行构建和差分测试。

后续维护应同时更新 Go 语法快照与所依据的 QEMU 语义快照，逐行复查实际助记符、参数排列和版本条件。若将条目转成程序规则，还需分别验证输入别名、32 位清高/部分寄存器写入、flags 来源与消费者、移位和立即数边界、向量高位/掩码、访存宽度，以及函数级 ABI/GC 信息；之后才能把文档类别与实现支持状态建立明确关联。不能仅凭一段可以汇编的目标代码，将某条 U 改为已支持。
