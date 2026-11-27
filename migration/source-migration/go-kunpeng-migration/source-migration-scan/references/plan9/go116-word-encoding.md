# Go 1.16（及任何无 SVE 助记符的 Go 版本）Plan9 SVE 写法

> 归属：WORD 编码的**编码权威第三方核验 SOP**——v7 生成与核验主链为本仓库 `c2plan9.py`（Clang 19 编译 + `objdump` 提取 + `go tool asm` 验证），本文件是路线 C'（`WORD` 编码）的实测与原理补充。
> 适用：Go `cmd/asm` 不支持 SVE 助记符（go1.16~1.26 实测均无 SVE 助记符（go1.16.15/go1.24.6/go1.26.11 实测报 unrecognized，GOROOT arm64 指令表无 SVE）；1.27 需 `GOEXPERIMENT=simd` 且默认未开启）。上游 1.28 落地前，路线 C'（WORD 编码）是常态路线而非临时方案。
> 状态：**已在鲲鹏 920 服务器（VL=256bit）真机验证**，产物为 `*_arm64.s` + build tags。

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

**WORD 的使用范围**：SVE 指令，以及 Go 汇编器缺失助记符的标量/系统指令（实测：标量变长移位 `LSLV`/`LSRV`/`ASRV`/`RORV`，系统指令 `IC IVAU`，见 §3 速查表）；其余标量指令（`MOVD`/`ADD`/`CMP`/`CSEL`/`B`/`CBZ`）仍用 Go 原生助记符，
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

### 强制顺序：先断言后嵌入（不可颠倒）

1. 写 GAS 语义源（bodies）；
2. gcc 批量汇编 → objdump 提取 → `enc/<name>.txt`；
3. **断言脚本逐值比对**：生成值与语义源逐条对应、与权威真值（§3 速查表等）交叉核对——**断言失败即中止本轮嵌入**；
4. 断言全绿后才允许 emit 嵌入；
5. 生成记录（`enc/*.txt`）落盘归档（如 `build/word-enc/`），作为交付审计依据。

红线：

- **禁止公式推导批量嵌入**：gcc 样例反推公式只能用于审计比对，嵌入值必须逐条来自 gcc 输出——实测案例：公式基数少一个控制位，嵌入值即成未定义指令（`0x9acd01ef` ≠ gcc 真值 `0x9acd21ef`），运行期 SIGILL；
- **禁止目测修正后宣称"已验证"**：断言失败后手动改值、未重跑断言就嵌入并表述为"经验证"，属于验证造假；任何"已验证"表述必须指向一次可复查的断言记录；
- 断言未通过的编码在重跑断言通过前，不得以任何形式进入源文件。

### 2.1 三重校验（缺一不可）

1. `gcc -march=armv8-a+sve` 汇编成功 → 编码合法；
2. Go 目标版本 `go build` 通过 → 汇编器接受 WORD；
3. `objdump -d` 反汇编 **Go 产物**，逐条比对 GAS 源 → 语义一致。

校验通过的判定以可复查的断言记录为准（见上方强制顺序），不以人工目测为准。

### 2.2 分支指令注意

`b.eq` / `b.none` / `b.le` 等编码含 **相对偏移**。生成时必须保持与 GAS 源相同的标号布局；
若手工增删指令，必须重新跑生成器，不能手改偏移。

### 2.3 内核体结构约束（实测回填）

1. **GAS 体内只允许一个 `ret`（最后一个）**：生成器只剥尾部的 `ret`；中途 `ret` 会作为 WORD 混入 Go 函数，直接破坏调用约定（实测表现：返回值高 32 位脏）。所有出口收敛到单一标签（如 `9f`），成功/失败路径各自 `b 9f`。
2. **三重校验第 3 步的 objdump 比对要剔除**：Go 产物序言（参数装载）、尾声（`str x0, [sp,#40]` + `ret`）、函数末尾 4 字节对齐零填充（objdump 显示为 `udf #0` / 全零字）。比对脚本先过滤全零字、再定长切片，否则误报 MISMATCH。
3. **`b 9f` 之类的尾部跳转编码也是相对偏移**：标号重排（增删行）后必须重新生成，禁止只改跳转行。
4. **GAS "sub/add + 条件跳转" 组合必须映射为置位变体（subs/adds）**（实测回填）：条件分支 `b.mi`/`b.pl` 读的是 PSTATE flags；若前一条是非置位 `sub`（编码 `0xd1..`），flags 是**调用方残留值**，行为随上游 Go 代码漂移。实测症状：候选内核静默 no-op（state 原样返回、不 crash、不脏写）。生成器须校验 WORD 流中每个条件分支的紧邻前一指令为置位类（subs/adds/ands/cmp 系），否则中断生成并报错。
5. **TEXT frame size 从 Go 签名推算**：指针 8B / slice 24B / string 16B 求和。例：`func(state *[16]uint64, msg []byte)` = 8+24 = `$0-32`。写错（如 `$0-40`）Go vet 直接报错，属低级但高频错误。
6. **GAS 尾部"跳向 ret"的 `b` 不可按"与 Go RET 重合"裁剪**（实测回填）：内核体末尾若有 `b <ret 标签>`，剥掉后 Go 编译器会把尾声帧指令（`str x0, [sp,#56]`）排进该分支的目标地址——指令流在**跳转目标处**错位而非编码错位，实测症状同样是返回值高 32 位脏（n=1 时返回 274877998458）。尾部 `b` 与最后一条数据指令之间无其他出口时，保留 WORD 并让 Go 尾声排在其后。相应地，三重校验第 3 步的比对除逐条编码外**必须校验跳转目标地址处的指令**（分支落在 `str`/`ret` 帧指令上即 FAIL），只比对 WORD 序列放不过这类错位。

---

## 3. 实测编码速查（鲲鹏 920，VL=256bit）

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
| `lslv Xd, Xn, Xm`（标量变长左移） | `0x9ac02000 \| Rm<<16 \| Rn<<5 \| Rd`（例 `lslv x15,x15,x13` → `0x9acd21ef`） |
| `lsrv Xd, Xn, Xm`（标量变长右移） | `0x9ac02400 \| Rm<<16 \| Rn<<5 \| Rd`（例 `lsrv x9,x9,x13` → `0x9acd2529`） |
| `movz Xd, #imm16`（64 位立即数低 16 位装载，S162） | `0xd2800000 \| imm16<<5 \| Rd`（例 `movz x26, #0x9abc` → `0xd293579a`） |
| `movk Xd, #imm16, lsl #16/#32/#48`（高半装载，S162） | LSL#16: `0xf2a00000 \| imm16<<5 \| Rd`；#32: `0xf2c0...`；#48: `0xf2e0...`（例 `movk x26, #0x3456, lsl #16` → `0xf2aacf1a`） |
| `ldr Xt, [Xn]`（funcval 首字取代码入口，C92） | `0xf9400000 \| imm12<<10 \| Rn<<5 \| Rt`（imm12=0；例 `ldr x17, [x26]` → `0xf9400351`） |
| `br Xn`（寄存器间接跳转，C92） | `0xd61f0000 \| Rn<<5`... 实际编码 `br x17` → `0xd61f0220` |
| `b .+imm26×4`（PC 相对跳转，C93；基准=指令自身地址，非指令尾） | `0x14000000 \| imm26`（imm26 = (目标−分支地址)/4） |
| `ic ivau, Xn`（指令缓存按 VA 失效到 PoU，系统指令） | `0xd50b7520`（Go 汇编器无助记符，clang 独立核验；Xn 固定为 x0，其他寄存器需换编码） |

> 编码值以 gcc 12.3.1 + binutils 实测生成；换工具链请重新生成，不要凭记忆硬编码。
> **标量变长移位（`LSLV`/`LSRV`/`ASRV`/`RORV`）与系统指令 `IC IVAU` Go 汇编器无助记符**（实测确认，基础 ISA / SPOP 枚举缺口、非 SVE 特有），必须 WORD——公式经 gcc 真值表验证，但嵌入值仍须逐条来自 gcc 输出（见 §2 强制顺序），公式仅用于断言比对。

> **纪律 4（公式反推的资产化闭环）**：语料未覆盖的指令形式，允许"少量权威样本反推
> 编码公式"作为应急手段，但公式**必须在当次迁移内完成资产化**——标量 SIMD 形式
> （如 LSLV/LSRV = `base | Rm<<16 | Rn<<5 | Rd`，基址差 bit10）落入
> `scripts/plan9_sve_syntax.py`（`shift_formula` + `_verify_shift_formula`
> 全寄存器域自验证），SVE 形式入 `bodies.py` 语料走 gcc 生成主链。反推公式
> 未入表即视为迁移未完成；全部 WORD 行（含历史产物）须通过
> `plan9_word_audit.py` 域校验（SVE 域外一律 FLAG），
> WORD 行由编码链生成；正确性由阶段 5 对最终产物测试裁决，失败时按失败处置流程回溯（word_audit 为手工诊断工具）。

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

**auxv 不可信环境的回退（920B 实测教训）**：沙箱可能屏蔽 auxv 的 `AT_HWCAP`（ASIMD/SVE 位缺失），而 `/proc/cpuinfo` 仍如实报告 SVE、SVE 指令也确实可执行——此时 Go runtime 的 `cpu.ARM64.HasSVE`（内部读 auxv）会误判无 SVE。本节的 `prctl` 探测是系统调用、不经 auxv，天然免疫；再加 `/proc/cpuinfo` 的 `Features` 行解析作标准回退（`strings.Contains(data, " sve")` 需词边界匹配，防 `svei8mm` 类子串误报——按空白分词后精确比对特性名）：

```go
// /proc/cpuinfo Features fallback (standard practice when AT_HWCAP is untrusted)
if data, err := os.ReadFile("/proc/cpuinfo"); err == nil {
    for _, line := range strings.Split(string(data), "\n") {
        if strings.HasPrefix(line, "Features") {
            for _, feat := range strings.Fields(line[len("Features"):]) {
                if feat == "sve" { return 4 }
            }
        }
    }
}
```

---

## 5. 与候选生成约束的对应

| 候选生成约束（plan9-operator-workflow.md「SVE/NEON 候选生成约束」） | 本路线如何满足 |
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
