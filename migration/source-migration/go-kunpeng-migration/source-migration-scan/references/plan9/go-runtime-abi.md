# Go 内部 ABI 寄存器契约（amd64 ↔ arm64）

> 迁移涉及 Go 运行时内部调用约定（闭包、trampoline、函数打桩、`go:linkname` 拉取内部符号）时，先核对本表确认两侧寄存器语义对齐，再生成目标代码。
> 基线来源：Go runtime `src/runtime/abi-internal.md` 及 `asm_arm64.s` / `asm_amd64.s`；Go 大版本升级时须重核（内部 ABI 不受兼容性承诺保护）。

## 1. 闭包上下文寄存器（常见错因）

| 架构 | 寄存器 | 语义 |
|---|---|---|
| amd64 | RDX | 闭包上下文指针（funcval 地址） |
| arm64 | R26 | 闭包上下文指针（funcval 地址） |

`makeFuncStub` / `callReflect` 在入口处首先读取该寄存器：

- amd64：`MOVQ DX, ctx`（`runtime/asm_amd64.s`）
- arm64：`MOVD R26, 32(RSP)`（`runtime/asm_arm64.s`）

迁移要求：
- amd64 上 `MOVQ double, DX; JMP (DX)` 在 arm64 上必须对应
  `MOVZ/MOVK → R26` + `LDR R17, [R26]` + `BR (R17)`，不能用任意非参数寄存器。
- 若用 R17 等非 R26 寄存器装载 funcval，进入 `makeFuncStub` 时 R26 指向无效地址，
  经 `reflect.MakeFunc` 构造的函数桩在运行时会读到无效 `rtype` 而触发 SIGSEGV。
- 指令映射规则见 `atoms/isa-mapping.csv`：C06（间接调用）、C92（受限间接跳转）、S162（MOVZ/MOVK 立即数装载）。

## 2. 寄存器角色总表

| 角色 | amd64 | arm64 | 迁移约束 |
|---|---|---|---|
| 整数参数 0–15 | AX, BX, CX, DI, SI, R8, R9, R10, R11, R12, R13, R14, R15（前 9 个传参，后 4 个保留） | R0–R15（前 16 个传参，16 参起落栈） | 参数计数与栈布局按各自 ABI 独立计算 |
| 闭包上下文 | RDX（同时是整数第 3 参数） | R26（专用于闭包，非参数寄存器） | arm64 侧 R26 不参与参数传递 |
| 链接器临时 | — | R17, R16 | 入口处无活值；可用作 LDR/BR 的临时 |
| REGTMP | R15 | R27 | 汇编器内部使用，不得触碰 |
| g（Goroutine） | R14 | R28 | 不得触碰 |
| FP（帧指针） | RBP | R29 | 仅在有帧的函数中合法 |
| LR（链接寄存器） | 无（栈上） | R30 | arm64 特有；叶子函数可不保存 |
| 平台保留 | — | R18 | Linux 上未使用，但仍视为保留 |
| SP | RSP | RSP / R31 | 各自 ABI 独立管理 |
| 零寄存器 | — | ZR / R31 | `MOVD ZR, Rn` 清零 |

## 3. 自修改代码的 i-cache 行为

| 架构 | 行为 |
|---|---|
| amd64 | 数据与指令缓存自动一致；写入后可直接执行（无需显式刷新） |
| arm64 | 不自动一致；修改代码后必须执行 `DC CVAC → DSB → IC IVAU → DSB → ISB` 序列刷新，否则会执行旧指令 |

刷新例程见 `assets/plan9-arm64/atoms/abi-patterns/flush-icache/flush-icache.s.tmpl`；接入时机为写入后、恢复 RX 权限前。

## 4. go:linkname 与内部结构布局

`go:linkname` 拉取 runtime 内部符号（如 `reflect.resolveTextOff`）时：

- 符号存在性与布局按 Go 大版本变化；编译期校验在 Go 1.23+ 收紧。
- 依赖内部结构布局（如自建 `rtype`）时须与目标 Go 版本源码逐字段核对。
- 处置预案：阶段 2 登记 + 阶段 5 运行时验证，失败再评估替代路径。

## 5. 实测探针

确认参数寄存器数量与闭包上下文行为的最小探针：

```go
//go:noinline
func args(a0, a1, ..., a19 int) int { return a0 + a1 + ... + a19 }
func main() { println(args(0, 1, ..., 19)) }
```

- 反汇编 `args` 确认参数传递策略（寄存器 vs 栈）。
- `go tool objdump` 查看 `runtime.makeFuncStub` / `runtime.callReflect` 入口指令确认上下文寄存器。

## 6. Go arm64 汇编器语法要点（`<= 45` 行手写短叶核对）

- 双操作数指令目的在后：`CMP`/`CLZ`/`RBIT`/`EOR`/`NEG` 中，例如 `CLZ R19, R14` 把 `R19` 的结果写入 `R14`（与 GAS 相反）。
- `CMP Ra, Rb` 计算 `Rb - Ra`：条件分支读后减前，方向与 GAS 相反，编写前须用探针确认。
- `FP` 伪寄存器只能作数据搬运源：不能直接参与 ALU 运算，需先 `MOVD offset+32(FP), R15` 再计算。
- 同包符号必须加中间点前缀 `·`（如 `·myTable`）：漏写时编译期不报错，链接使用方测试二进制时会报 `relocation target not defined`。
- arm64 无内存操作数算术：修改内存必须拆为读、算、写三步（非原子操作）。
- `CSEL` 条件码在前、目的在后：例如 `CSEL GT, R10, R12, R12` 表示 `if GT then R10 else R12 -> R12`。
- 变长标量移位（`LSLV`/`LSRV`/`ASRV`/`RORV`）与 `IC IVAU` 无 Go 助记符：需用 `WORD` 编码（见 [go116-word-encoding.md](go116-word-encoding.md)）。
- `NOSPLIT`/`NOFRAME` 仅适用于无调用且无栈增长需求的函数：非叶子函数或含指针局部栈必须单独核对 SP 16 字节对齐与 GC 元数据。

## 7. 汇编实现的函数固定按栈传参

普通 Go 包中由 `.s` 实现的无体声明使用 ABI0，参数和结果在调用方栈上。`//go:registerparams` 不会将它变成第 2 节的寄存器调用。按目标文件核对 `.abi0` 和包装层。

- 跳板或包装必须按 `name+N(FP)` 读写参数与返回值，再自行搬进寄存器；直接读 R0 得到的是无关的值。
- 每个参数在栈帧里按自身对齐占位，连续的窄整数会排在一起。`c2plan9.py` 生成的 ABI0 跳板按 `--go-sig` 解析实际槽位，而 `*_arm64.go` 与手写 `.s` 必须严格对齐参数宽与帧声明，参见 [plan9-operator-workflow.md](plan9-operator-workflow.md)。

双返回先核对 [C 结构体布局](plan9-pair-results.md)。对窄整数结果逐项核对声明、FP 偏移、实际存储宽度和调用方读取。用 `go vet -asmdecl` 检查声明，再用 `go tool objdump` 核对两端。数值正确或 vet 通过均不能证明写宽。

- 正例，单指针参数后返回 `uint16`，ARM64 用 `MOVH R0, ret+8(FP)`，参数与结果共 10 字节。
- 反例，因栈对齐改用 `MOVD` 写 8 字节。已有宽写须核实影响，不能直接断言已损坏数据。
