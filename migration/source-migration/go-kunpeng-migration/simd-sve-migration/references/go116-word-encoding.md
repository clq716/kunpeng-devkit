# Go 1.16 及其他缺少 SVE 助记符的工具链如何生成和排查 WORD

阶段 4.1 在项目实际的 Go 工具链、包目录和汇编选项下探测候选所需的指令形式。Go 1.16 是这条路线的使用场景之一。满足目标能力、助记符经探测无法编码时，沿用同一候选，通过独立编码器生成带指令注释的 `WORD`。探针配置错误或操作数映射不完整时先修正并重试。继续沿用项目的版本和已有显式限制。[SVE 编码选择](../../references/plan9-template-library.md#sve-编码选择) · [ISA 语义查证](external-isa-references.md)

## 从源指令到 Go 汇编

正式候选使用函数模板、代码块或模型配方中的 `// SVE: <GNU/LLVM 指令>`。生成器以锁定的编码器组装指令，在 ELF 的无重定位代码段读取指令字，记录指令、工具版本和摘要，用项目 Go 汇编并逐行核对 listing。资源计划、实际包参数及生成命令见[实例化与 SVE 编码](../../references/plan9-template-library.md#实例化与-sve-编码)。

以下示意展示生成后写入 Go 文件的内容。该函数对应 `func sveVectorLength() uintptr`，只能在本线程的 SVE 能力已确认后调用。Go 端的参数名和返回槽以实际声明为准。

```asm
#include "textflag.h"
TEXT ·sveVectorLength(SB), NOSPLIT, $0-8
    WORD $0x04bf5020 // rdvl x0, #1
    MOVD R0, ret+0(FP)
    RET
```

### 三层核验

<!-- stage41-method -->
在项目锁定的 Go 汇编器、构建选项下探测候选所需的实际形式。助记符经探测不可用且目标支持时，对数据或谓词指令生成逐条可核验的 WORD，分支、栈和返回使用 Plan 9 标签与指令。用同一入口 ELF 的独立反汇编核对指令、操作数及跳转目标处的状态写回，再执行真实入口差分。
<!-- /stage41-method -->

1. **源指令与编码。** 核对所需扩展、寄存器、排列宽度、谓词、寻址和立即数。可在工作目录用匹配目标的 GAS/LLVM 组装独立参考，再反汇编定位目标指令，逐项比较操作数和指令字。下面命令使用 Clang 与支持 AArch64 SVE 的 LLVM objdump，`GAS_SOURCE` 是不含外部符号的基础 SVE 参考片段。其他扩展使用与项目和目标机相符的选项。

   ```bash
   "$CLANG" --target=aarch64-linux-gnu -march=armv8-a+sve -c "$GAS_SOURCE" -o "$WORK_DIR/word-check.o"
   "$LLVM_OBJDUMP" -d --mattr=+sve "$WORK_DIR/word-check.o"
   ```

2. **Go 的机器码与 ABI。** 按相同包构建条件生成候选并核对 Go listing 中的字节。用锁定的 Go 构建实际入口并执行 `go vet -asmdecl`，核对 TEXT 局部帧和参数/结果区、结果槽名和宽度、寄存器及保存的返回地址。按声明和实际 ABI 取得偏移，注意对齐和填充。Go 1.16 识别的旧式 `// +build` 约束应与项目较新工具链使用的 `//go:build` 保持一致。

3. **链接后的最终符号。** 对差分所用的同一份有符号 Go ELF 定位实际的汇编函数体。可用 `"$PROJECT_GO" tool nm -size "$ELF"` 找到其符号名和范围（区分 ABI 包装和真正的汇编符号），再用支持目标扩展的独立反汇编器查看这一范围。以下为 LLVM 用法，`ASM_SYMBOL` 是 nm 输出中的准确符号名。在实现内比对每条候选编码及操作数，沿每个分支的目标和落空边检查实际到达的指令、返回槽与尾声。符号范围内可区分序言、内核、尾声及已确认的对齐填充，保留完整反汇编以复核。链接产物、地址、探针和命令随本代候选归档。核验结束后做真实入口差分、SVE 有效数据证明及同入口比较。[接入与签收](../SKILL.md)

   ```bash
   "$LLVM_OBJDUMP" -d --mattr=+sve --disassemble-symbols="$ASM_SYMBOL" "$ELF"
   ```

### 常见故障的定位

| 现象 | 查什么，怎样修复 |
|---|---|
| 提前返回、高位脏或消费位置错误 | 外部汇编片段中的 `ret` 可能绕过 Go 结果槽与尾声。使用明确的 Plan 9 标签和返回路径，使每个出口按 Go 声明写回结果、状态和续跑位置。对成功、失败与短输入分别跑同入口差分。 |
| 状态原样返回，输入变化却没有触发写入 | 对每条读取 NZCV 的条件分支沿所有入边查找真正的 flags 生产者。若分支依赖本次减法，使用设置标志的减法或显式比较，并检查中途是否覆写。合法的无关指令可以夹在生产者和分支之间。分别让两条边实际执行。 |
| 原始 WORD 都对，跳进错误的尾声或漏了一次提交 | 从最终 ELF 的分支 PC 解出目标，检查地址处实际指令。插入 Go 伪指令、删掉尾部跳转或调整标号都会改变相对位移。控制流和返回交给带标签的 Go 汇编；不把外部的相对跳转或带重定位的字复制成 WORD。链接后重新核对每个出口，切勿过滤掉范围内的合法指令。 |

## 固定操作数编码速查

下面的指令和具体编码沿用原参考，并按表内所列操作数复核。用于排查寄存器编号、地址基址和立即数。每次绑定新的操作数仍由编码器重新生成。表末 `MRS` 是 A64 系统寄存器指令，只作为识别参考，不属于 SVE 数据指令或应用程序的能力检测入口。

| 语义 | 编码 |
|---|---|
| `cntb x0` | `0x0420e3e0` |
| `cntw x6` | `0x04a0e3e6` |
| `cntd x7` | `0x04e0e3e7` |
| `incb x8` / `incw x9` / `incd x10` | `0x0430e3e8` / `0x04b0e3e9` / `0x04f0e3ea` |
| `rdvl x0, #1` | `0x04bf5020` |
| `whilelt p0.b, x5, x4` | `0x252414a0` |
| `whilelt p0.s, x4, x3` | `0x25a31480` |
| `whilelt p0.b, xzr, x6` | `0x252617e0` |
| `ptrue p6.b` / `ptrue p7.s` / `ptrue p8.d` | `0x2518e3e6` / `0x2598e3e7` / `0x25d8e3e8` |
| `ld1b {z0.b}, p0/z, [x6]` | `0xa400a0c0` |
| `ld1w {z1.s}, p0/z, [x5]` | `0xa540a0a1` |
| `ld1d {z2.d}, p0/z, [x4]` | `0xa5e0a082` |
| `ld1w {z0.s}, p0/z, [x0, z1.s, uxtw #2]`（gather） | `0x85214000` |
| `st1b {z0.b}, p0, [x7]` | `0xe400e0e0` |
| `st1w {z1.s}, p0, [x4]` | `0xe540e081` |
| `st1d {z2.d}, p0, [x4]` | `0xe5e0e082` |
| `cmpeq p1.b, p0/z, z0.b, z1.b` | `0x2401a001` |
| `cmpne p1.b, p0/z, z0.b, z1.b` | `0x2401a011` |
| `brka p2.b, p0/z, p1.b` | `0x25104022` |
| `brkb p2.b, p0/z, p1.b` | `0x25904022` |
| `cntp x8, p0, p2.b` | `0x25208048` |
| `and z1.d, z0.d, z2.d` | `0x04223001` |
| `lsr z4.s, z0.s, #10` | `0x04769404` |
| `lsr z5.s, z0.s, #19` | `0x046d9405` |
| `mov z2.d, x8` | `0x05e03902` |
| `mrs x0, id_aa64pfr0_el1` | `0xd5380400` |

## 线程能力、向量长度与工具链切换

按[P0 手册](p0-experiments.md)读取实际 HWCAP/HWCAP2，分别确认 SVE、SVE2 和候选额外使用的扩展。Linux 的 `PR_SVE_GET_VL` 返回值取 `PR_SVE_VL_LEN_MASK` 后为字节数。需要时与同一线程的 RDVL 比对；Go goroutine 可能换线程。按当前 VL 动态推进，固定 VL 优化须有入口保护。源操作需保持 128 位分组时，显式维护分组边界。平台探针按构建标签隔离，在项目支持的其他平台沿用其能力检查或回退。[Linux SVE 接口](https://docs.kernel.org/arch/arm64/sve.html)

栈操作、外部符号、调用及分支使用汇编器可见的 Go 结构；跨调用的 Z/P 活跃值按实际 ABI 核对。若以后在获准的工具链上改用助记符，重跑候选实际形式的探针，核对寄存器顺序、排列、寻址及最终编码。尤其留意 openEuler 命名的 `WHILELO` / `ZINDEX` 源序。更新后的实现重新经过差分、向量数据取证和同入口比较。[语料和工具链边界](../../source-migration-scan/references/plan9-corpus-integration.md#向量优化与工具链边界)
