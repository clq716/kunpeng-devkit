# Go 1.16（及任何无 SVE 助记符的 Go 版本）Plan9 SVE 写法

> 归属：Skill 1 的**工具链路线 C 实测补充**。
> 适用：项目实际 `cmd/asm` 缺少所需命名形式时。历史测试为上游 go1.16.15 与 go1.24.6 的 `CNTB` 报错，不包括 openEuler 定制分支。
> 状态：**历史示例在 Kunpeng 920 V200（VL=256bit）真机验证**；新项目先读[语料接入说明](../../source-migration-scan/references/plan9-corpus-integration.md)并按具体形式/P0 验证，不能外推到 SVE2 或其他 VL。产物为 `*_arm64.s` + build tags。

---

## 1. 结论先行

Plan9 汇编支持 `WORD $0xXXXXXXXX`，直接把 32 位指令字写进目标文件，汇编器不做语义校验。
编码由选定的汇编器生成并由独立反汇编核对。工具接受编码不证明源语义等价、能力可用或 ABI 正确；最终仍需差分、分发回退和目标运行验证。

```asm
TEXT ·sveVectorLength(SB), NOSPLIT, $0-8
	WORD $0x04bf5020 // rdvl x0, #1
	MOVD R0, ret+0(FP)
	RET
```

该片段必须在已确认 SVE 能力后调用；返回的是当前线程读数，不能永久缓存为 goroutine 的 VL。

优先只对缺少命名形式的目标指令使用 WORD；其余采用 Go 助记符。混合插入时，分支优先使用 Go 标签和分支语句；含原始相对分支的整个编码块必须保留布局，见 §2.2。

---

## 2. 编码生成流程（路线 C' 示例）

```
bodies.py  (GAS 语法内核体)
     │
     ▼  gen.py: 写临时 .s → gcc -march=armv8-a+sve -c → objdump -d
enc/<name>.txt  每行 "WORD $0x<编码> // <反汇编助记符>"
     │
     ▼  emit.py: Go 函数序言（FP 偏移装载）+ WORD 行 + 尾声
项目内 *_arm64.s
```

`bodies.py` / `gen.py` / `emit.py` 是历史项目的生成流程名称，未随 Skill 提供。需要时在项目工作目录构造并保留可复现生成步骤，不能假定这些文件存在。下例仅覆盖基础 SVE；SVE2/可选子扩展须选实际汇编器支持且与目标能力相符的目标参数，不自动沿用 `armv8-a+sve`。

关键调用示意：

```python
subprocess.check_call(["gcc", "-march=armv8-a+sve", "-c", gas, "-o", obj])
dis = subprocess.check_output(["objdump", "-d", obj], text=True)
# 正则: ^\s+([0-9a-f]+):\s+([0-9a-f]{8})\s+(.*)$
# 输出: "\tWORD $0x%s // %s" % (word, asm)
```

### 2.1 三重校验（缺一不可）

1. 匹配目标扩展的汇编器接受完整片段，记录版本、目标参数和编码；
2. Go 目标版本 `go build` 通过，核对实际 ABI/帧/保留寄存器；
3. 独立反汇编 **Go 最终产物**，逐条核对编码、寄存器、地址与控制流；这不代替源/目标语义差分和目标机 P0。

### 2.2 分支指令注意

`b.eq` / `b.none` / `b.le` 等编码含 **相对偏移**。生成时必须保持与 GAS 源相同的标号布局；
若手工增删指令，必须重新跑生成器，不能手改偏移。不能只复制原始条件分支 WORD 到已插入 Go 伪指令的代码里；Go 语句可能展开，最终字节布局必须重新核对。未解析重定位、符号/PC 相对寻址不得只提取十六进制字搬运。

---

## 3. 实测编码速查（Kunpeng 920 V200，VL=256bit）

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
| `ptrue p6.b` / `p7.s` / `p8.d` | `0x2518e3e6` / `0x2598e3e7` / `0x25d8e3e8` |
| `ld1b {z0.b}, p0/z, [x6]` | `0xa400a0c0` |
| `ld1w {z1.s}, p0/z, [x5]` | `0xa540a0a1` |
| `ld1d {z2.d}, p0/z, [x4]` | `0xa5e0a082` |
| `ld1w {z0.s}, p0/z, [x0, z1.s, uxtw #2]`（gather） | `0x85214020` |
| `st1b {z0.b}, p0, [x7]` | `0xe400e0e0` |
| `st1w {z1.s}, p0, [x4]` | `0xe540e0e1` |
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

> 表中 WORD 固定了具体寄存器、排列、立即数和寻址，不能只改注释或套用到其他操作数。历史 VL=256bit 是运行环境，不是这些指令固定只能处理256位；循环仍需按实际 VL 处理。改形式/布局或换工具链时重新生成并核对，不能把表当成通用编码器。

---

## 4. 运行期能力与线程 VL

按[当前 P0 手册](p0-experiments.md)读取 HWCAP/HWCAP2 与实际所需子扩展，再进入对应内核。不要把历史 fastgo 的 `ArchLevel=4` 当通用能力表示；一个 SVE 布尔值不能代替 SVE2、CRC32 或密码学能力。

`PR_SVE_GET_VL` 成功后需提取长度字段（`PR_SVE_VL_LEN_MASK`），单位字节；其余位是配置标志。只在已确认 SVE 可用时用 RDVL 交叉核对当前线程。固定 VL 特化需入口验证，Go goroutine 换线程后不能沿用旧读数。来源：[Linux SVE 接口](https://docs.kernel.org/arch/arm64/sve.html)。
注意：`PR_SVE_GET_VL` 是 **linux 专属**，build tag 需写 `arm64 && linux`，并为
`arm64 && !linux` 提供返回 0 的回退文件，否则 darwin/arm64 会因缺符号而编译失败。

---

## 5. 与 Skill 1 硬约束的对应

| Skill 1 约束 | 本路线如何满足 |
|---|---|
| 默认 VLA | WORD 只是编码载体，循环按当前 VL 建立有效范围；可使用动态步进和谓词尾迭代 |
| 源分组与物理 VL 分开 | 步进用 `cnt*`/`inc*` 等动态数量；固定源128位分组及有入口保护的VL特化需独立合同 |
| NEON/SVE 分别设计 | 按源合同独立设计循环和状态，不假定历史 `bodies.py` 存在 |
| 内核内禁止 CALL | WORD 内核体不含 `bl`/`blr` |
| 产物 `_arm64.s` + build tags | 是；同时写 `//go:build` 与 `// +build`（Go 1.16 只认后者） |

---

## 6. 升级路径

项目授权更换表达路线后，按实际 Go 编码器/测试重新确认命名、操作数顺序、排列和寻址，不能把 GAS 注释直接去掉 WORD 当成 Go 语句。尤其核对语料中的 openEuler `WHILELO`/`ZINDEX` 源序。保留生成步骤作为回归依据，并重新反汇编、差分及目标运行验证；不因存在新命名形式自动升级工具链。
