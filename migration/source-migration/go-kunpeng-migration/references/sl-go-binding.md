# 静态链接产物的 Go 绑定规则

> 适用场景：用 `asm2arm_build.py build --mode SL` 产出 `*_arm64.s` 与 `*_subr_arm64.go`，并把它们接入 Go 包时读取。不适用于 `--mode JIT` 产物，也不适用于手写的 60 行以内 ABI0 汇编（见 [go-runtime-abi.md](go-runtime-abi.md)）。

## 1. 产物由哪几部分组成

| 位置 | 内容 | 谁维护 |
| :--- | :--- | :--- |
| `X_arm64.s` | `TEXT ·__<c函数名>_entry__` 返回内嵌代码地址；其后是常量与机器码字；末尾 `TEXT ·__<c函数名>` 是跳板，按栈槽取参数放进 x0～x7、d0～d7，调用内嵌代码，再把第一个返回值写回栈槽 | `asm2arm_build.py` 生成，严禁手改 |
| `X_subr_arm64.go` | `_entry__` 声明、`_subr__` 与 `_stack__` 变量、内核声明 `//go:noescape func __<c函数名>(...)`、公开包装函数 | 同上 |

标准 Go 对汇编实现的函数一律按栈传参（见 [go-runtime-abi.md](go-runtime-abi.md) 第 7 节），调用内嵌代码必须经过跳板与包装函数。

## 2. 公开签名怎么写

`--go-sig` 写调用方看到的 Go 签名，参数与返回值都要命名，脚本据此导出内核声明和包装函数。`--goproto <文件>` 可代替它：脚本读取其中无函数体的声明，优先取名为 `__<c函数名>` 的那个。

| 公开签名中的写法 | 内核声明 | 对 C 原型的要求 |
| :--- | :--- | :--- |
| `[]T`、`string` | `unsafe.Pointer` 加 `int`（空值传 nil） | 对应 `const T *p` 与 `int64_t n` 两个形参 |
| `*T`、`unsafe.Pointer`、`int`、`uint`、`uintptr`、`int64`、`uint64` | 原样 | 8 字节整数或指针 |
| `int8`～`int32`、`uint8`～`uint32`、`byte`、`rune`、`bool` | `int64`，包装函数负责转换 | 不超过 8 字节的整数或 `_Bool` |
| `float64` | 原样 | `double` |
| `float32` | 原样，且只能是最后一个参数 | `float`；位置不满足时把 C 改为 `double` |
| 返回值 | 至多 1 个；窄整数按 `int64` 返回，包装函数收窄；不支持 `float32` 返回值 | 返回 `double` 时公开签名可写 `float32` |

- 跳板把每个参数当作 8 字节槽位，所以窄整数要放宽；`float32` 夹在中间会让后面的参数读错位置。
- 整数与浮点参数各不超过 8 个。`map`、`chan`、`func`、`interface`、数组、值传递的结构体和多返回值无法通过跳板，改走 `needs-wrapper` 或手写汇编。
- C 入口函数名决定内核符号：`kp_sum` 对应 `__kp_sum`。公开函数名可以不同，由包装函数衔接。

## 3. 命令与核对字段

```bash
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" build --work-dir "$WORK_DIR" \
  --preflight "$WORK_DIR/reports/preflight.json" \
  --mode SL --tier neon --input "$C_SRC" --c-func kp_sum \
  --go-sig "func Sum(p []byte) int64" --package "$PKG_NAME" \
  --out-s "$PROJECT_ROOT/$PKG_REL/kp_sum_neon_arm64.s" \
  --out-go "$PROJECT_ROOT/$PKG_REL/kp_sum_neon_subr_arm64.go" --go "$PROJECT_GO"
```

| 输出字段 | 含义 | 不满足时 |
| :--- | :--- | :--- |
| `trampoline_verified` | `.s` 里的跳板逐行含有内核声明要求的参数搬运与返回值写回 | 报 `TRAMPOLINE_MISMATCH`，退出码 1 |
| `go_asm_verified` | `--go` 指定的工具链能汇编该 `.s` | 报错，退出码 1 |
| `adr_equivalence` | 工具写出的 `ADR <标签>` 被改写成等价的 `WORD`（Go 1.16 的汇编器不接受带标签的 `ADR`）。`identical` 表示两种写法汇编出的目标文件逐字节相同，`unavailable` 表示该工具链无法汇编原写法，`not_needed` 表示没有可改写的行 | 不一致时报 `ADR_REENCODE_MISMATCH` |
| `compat_go_asm_verified` | 用兼容版 Go 再汇编一次（`--compat-go`，缺省取 `preflight.json` 的 `host.tools.compat_go`） | 记告警 `GOASM_COMPAT_REJECTED`，不中断 |
| `warnings[].code` | `ADR_LABEL_KEPT`：`ADR` 与标签之间夹着尺寸未知的指令，该行保持原样 | 兼容版 Go 很可能拒绝该内核 |

`--no-go-wrapper` 只写内核声明，公开函数由调用方自己写。

## 4. 接入包时的约束

- 两个文件必须一起放进目标包。伴生文件带 `arm64 && !noasmtest` 标签，包内其他架构的同名实现要带互补标签（如 `!arm64 || noasmtest`）。
- 同一 C 入口的多个档位定义相同的 `__<c函数名>`、`_subr__` 和包装函数，不能同时放进一个包。ABBA 快筛时每档各建一棵构建树，只把选定的档位放进工程。
- `go vet` 与 `gofmt` 对这两个文件都应通过；不通过说明产物被手改过，重新生成。

## 5. 正例与反例

- 正例：C 写 `int64_t kp_sum(const uint8_t *p, int64_t n)`，`--go-sig "func Sum(p []byte) int64"`，脚本生成 `func __kp_sum(p_ptr unsafe.Pointer, p_len int) (r0 int64)` 与 `func Sum(p []byte) int64`。
- 正例：`--go-sig "func Find(p []byte, c0, c1 byte) int64"`，C 形参用 `uint8_t c0, uint8_t c1`，跳板按 `int64` 传值，C 取低字节。
- 反例：`--go-sig "func Get(p []byte) (n int, err error)"`，脚本报 `SIG_MULTI_RESULT`。
- 反例：`--go-sig "func Dot(x float32, n int) float64"`，`float32` 不在末位，脚本报 `SIG_FLOAT32_POSITION`。
- 反例：把 neon 与 sve 两档的 `X_subr_arm64.go` 同时放进一个包，编译报符号重复定义。

## 6. 报错与降级

| 报错 | 处理 |
| :--- | :--- |
| `SIG_SYNTAX`、`SIG_UNNAMED`、`SIG_NAME_COLLISION` | 改正签名写法、补名字，或消除展开后的重名 |
| `SIG_UNSUPPORTED_TYPE`、`SIG_MULTI_RESULT`、`SIG_TOO_MANY_ARGS` | 在 Go 包装层拆分参数与返回值，或改走 `needs-wrapper`、手写汇编 |
| `SIG_FLOAT32_POSITION`、`SIG_FLOAT32_RESULT` | 调整参数顺序，或把 C 原型改为 `double` |
| `SIG_KERNEL_*` | 直接声明 `__<c函数名>` 时类型不符合要求，改用公开签名让脚本导出 |
| `GOASM_COMPAT_REJECTED` | 该内核无法在兼容版 Go 上汇编。换用不触发该指令的档位；确认工程不要求该 Go 版本后才能交付，并用 `entry --note` 记录 |
