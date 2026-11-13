# Go 1.16（及任何无 SVE 助记符的 Go 版本）Plan9 SVE 写法

> 归属：Skill 1 的**工具链路线 C 实测补充**。
> 适用：Go `cmd/asm` 不支持 SVE 助记符（实测 go1.16.15 与 go1.24.6 均报 `unrecognized instruction "CNTB"`）。
> 状态：**已在 Kunpeng 920 V200（VL=256bit）真机验证**，产物为 `*_arm64.s` + build tags。

---

## 1. 结论先行

Plan9 汇编支持 `WORD $0xXXXXXXXX`，直接把 32 位指令字写进目标文件，汇编器不做语义校验。
SVE 编码由 **GNU 汇编器权威生成**、`objdump` 提取，因此编码零误差、可复现、可审计。

```asm
TEXT ·sveVectorLength(SB), NOSPLIT, $0-8
	WORD $0x04bf5020 // rdvl x0, #1
	MOVD R0, ret+0(FP)
	RET
```

**只对 SVE 指令用 WORD**；标量指令（`MOVD`/`ADD`/`CMP`/`CSEL`/`B`/`CBZ`）仍用 Go 原生助记符，
可读性与可维护性最好。

---

## 2. 生成流程（唯一正确入口）

```
bodies.py  (GAS 语法内核体)
     │
     ▼  gen.py: 写临时 .s → gcc -march=armv8-a+sve -c → objdump -d
enc/<name>.txt  每行 "WORD $0x<编码> // <反汇编助记符>"
     │
     ▼  emit.py: Go 函数序言（FP 偏移装载）+ WORD 行 + 尾声
项目内 *_arm64.s
```

关键实现（可直接复用）：

```python
subprocess.check_call(["gcc", "-march=armv8-a+sve", "-c", gas, "-o", obj])
dis = subprocess.check_output(["objdump", "-d", obj], text=True)
# 正则: ^\s+([0-9a-f]+):\s+([0-9a-f]{8})\s+(.*)$
# 输出: "\tWORD $0x%s // %s" % (word, asm)
```

### 2.1 三重校验（缺一不可）

1. `gcc -march=armv8-a+sve` 汇编成功 → 编码合法；
2. Go 目标版本 `go build` 通过 → 汇编器接受 WORD；
3. `objdump -d` 反汇编 **Go 产物**，逐条比对 GAS 源 → 语义一致。

### 2.2 分支指令注意

`b.eq` / `b.none` / `b.le` 等编码含 **相对偏移**。生成时必须保持与 GAS 源相同的标号布局；
若手工增删指令，必须重新跑生成器，不能手改偏移。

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

> 编码值以本机 gcc 12.3.1 + binutils 实测为准；换工具链请重新生成，不要凭记忆硬编码。

---

## 4. 运行期能力探测（arm64 无 CPUID）

```go
// ArchLevel: 有 SVE -> 4，否则 0（与 Intel 侧 0-4 语义对齐）
const prSVEGetVL = 51
vl, _, errno := syscall.Syscall6(syscall.SYS_PRCTL, prSVEGetVL, 0, 0, 0, 0, 0)
if errno != 0 || int64(vl) <= 0 { return 0 }
return 4
```

配合 `RDVL`（`WORD $0x04bf5020`）记录实际 VL，供分块/阈值决策。
注意：`PR_SVE_GET_VL` 是 **linux 专属**，build tag 需写 `arm64 && linux`，并为
`arm64 && !linux` 提供返回 0 的回退文件，否则 darwin/arm64 会因缺符号而编译失败。

---

## 5. 与 Skill 1 硬约束的对应

| Skill 1 约束 | 本路线如何满足 |
|---|---|
| 必须 VLA（whilelt + incw/cntb） | WORD 只是编码载体，循环结构完全按 VLA 写 |
| 禁止硬编码通道数 | 生成器不做定宽展开；步进一律 `cntb`/`incw` |
| 禁止从 NEON 复制循环结构 | 内核体在 `bodies.py` 中独立编写 |
| 内核内禁止 CALL | WORD 内核体不含 `bl`/`blr` |
| 产物 `_arm64.s` + build tags | 是；同时写 `//go:build` 与 `// +build`（Go 1.16 只认后者） |

---

## 6. 升级路径

工具链支持 SVE 助记符后，可逐条把 `WORD $0x... // mnemonic` 替换为助记符本身，语义不变；
建议保留生成器与 `enc/*.txt` 作为回归基线（替换后重新反汇编比对）。
