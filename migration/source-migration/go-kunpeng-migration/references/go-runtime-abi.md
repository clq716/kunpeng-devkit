# Go 内部 ABI 寄存器契约（amd64 ↔ arm64）

> 用途：迁移涉及 Go 运行时内部调用约定（闭包、trampoline、函数打桩、go:linkname 拉取内部符号）时，
> 必须先核对本表确认两侧寄存器语义对齐，再生成目标代码。
> 版本基线：go1.26.10（源码快照 `4e8c85f5319d999bfd7617fdc191631e5634e3c5`）。
> 权威来源：`src/runtime/abi-internal.md` 与 `src/runtime/asm_arm64.s` / `asm_amd64.s`。
> Go 大版本升级时本表须重新核对（内部 ABI 非 Go 兼容性承诺的一部分）。

## 1. 闭包上下文寄存器（最高频错因）

| 架构 | 寄存器 | 语义 |
|---|---|---|
| amd64 | **RDX** | 闭包上下文指针（funcval 地址） |
| arm64 | **R26** | 闭包上下文指针（funcval 地址） |

**关键事实**：`makeFuncStub` / `callReflect` 入口**第一件事**就是读该寄存器：

- amd64：`MOVQ DX, ctx`（`runtime/asm_amd64.s`）
- arm64：`MOVD R26, 32(RSP)`（`runtime/asm_arm64.s`）

**迁移含义**：
- amd64 上 `MOVQ double, DX; JMP (DX)` 的正确 arm64 对应是
  `MOVZ/MOVK → R26` + `LDR R17, [R26]` + `BR (R17)`——**不是**任意非参数寄存器。
- 若误用非 R26 寄存器（如 R17）装载 funcval，会在进入 `makeFuncStub` 前破坏闭包上下文，导致所有经 `reflect.MakeFunc` 构造的函数桩在运行时读到无效 `rtype` 而触发崩溃（SIGSEGV）。
- 映射规则：C06（间接调用）、C92（受限间接跳转）、S162（MOVZ/MOVK 立即数装载）。

## 2. 寄存器角色总表

| 角色 | amd64 | arm64 | 迁移约束 |
|---|---|---|---|
| 整数参数 0–15 | AX, BX, CX, DI, SI, R8, R9, R10, R11, R12, R13, R14, R15（前 9 个传参，后 4 个保留） | R0–R15（前 16 个传参，16 参起落栈） | 参数计数与栈布局按各自 ABI 独立计算 |
| 闭包上下文 | RDX（同时是整数第 3 参数） | R26（**专用于闭包**，非参数寄存器） | arm64 侧 R26 不参与参数传递 |
| 链接器临时 | — | R17, R16 | 入口处无活值；可用作 LDR/BR 的临时 |
| REGTMP | R15 | R27 | 汇编器内部使用，**不得触碰** |
| g（Goroutine） | R14 | R28 | **不得触碰** |
| FP（帧指针） | RBP | R29 | 仅在有帧的函数中合法 |
| LR（链接寄存器） | —（栈上） | R30 | arm64 特有；叶子函数可不保存 |
| 平台保留 | — | R18 | Linux 上未使用，但仍视为保留 |
| SP | RSP | RSP / R31 | 各自 ABI 独立管理 |
| 零寄存器 | — | ZR / R31 | `MOVD ZR, Rn` 清零 |

## 3. 自修改代码的 i-cache 合同

| 架构 | 行为 |
|---|---|
| amd64 | 数据与指令缓存自动一致；写入后可直接执行（无需显式刷新） |
| arm64 | **不自动一致**；修改代码后必须 `DC CVAC → DSB → IC IVAU → DSB → ISB` 序列刷新，否则执行旧指令 |

刷新例程见优化库 region 模板 `flush-icache`；接入时机为写入后、恢复 RX 权限前。

## 4. go:linkname 与内部结构布局

`go:linkname` 拉取 runtime 内部符号（如 `reflect.resolveTextOff`）时：

- 符号存在性与布局按 Go 大版本变化；**编译期校验在 Go 1.23+ 收紧**。
- 依赖内部结构布局（如自建 `rtype`）时须与目标 Go 版本源码逐字段核对。
- 处置预案：阶段 2 登记 + 阶段 5 运行时验证（`verify_first`），失败再评估替代路径。

## 5. 实测探针

确认参数寄存器数量与闭包上下文行为的最小探针：

```go
//go:noinline
func args(a0, a1, ..., a19 int) int { return a0 + a1 + ... + a19 }
func main() { println(args(0, 1, ..., 19)) }
```

- 反汇编 `args` 确认参数传递策略（寄存器 vs 栈）。
- `go tool objdump` 查看 `runtime.makeFuncStub` / `runtime.callReflect` 入口指令确认上下文寄存器。
