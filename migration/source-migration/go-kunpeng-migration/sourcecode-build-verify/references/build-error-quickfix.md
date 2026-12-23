# 编译错误快速修复速查表

> 从 `$WORK_DIR/logs/build_<N>.log` 提关键字匹配下表；未命中查案例索引：[通用适配](migration-cases/generic-kunpeng-migration-index.md)、[版本兼容](migration-cases/version-compatibility-index.md)、[项目构建与环境](migration-cases/project-specific-index.md)。

## 插件构建

插件报 `different version of package`，用 `go version -m` 核对。仅测试子构建缺竞争检测时给 `repo` 加 `--race-subbuilds`，仅该步传 `-race`，不改回退测试。

## Go 汇编错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `asmdecl: unknown variable … offset … is …(FP)` | 栈槽标签可能与声明不一致 | 核对[栈槽与宏](fp-slot-names.md)。不得只按名字替换 |
| `asm: unknown instruction` | 使用了 x86 专属指令 | 按 [操作说明](../../source-migration-scan/references/plan9/plan9-operator-workflow.md) 生成 ARM64 候选；缺 SVE 助记符时发经核验的 `WORD` |
| `asm: bad assembly` | 汇编语法与 arm64 不兼容 | 替换为 arm64 指令或重写对应 `_arm64.s` |
| `asm: instruction doesn't use operand` | 操作数数量或顺序有误 | 对照 ARM64 手册修正操作数 |
| `unrecognized instruction "CNTB"` / 任意 SVE 助记符 | Go 1.16–1.26 无 SVE 助记符（1.27+ 需 GOEXPERIMENT=simd） | 改用 `c2plan9.py --march armv8-a+sve` 将 `<arm_sve.h>` 源码编码为 `WORD $0x...`，见 [编码说明](../../source-migration-scan/references/plan9/go116-word-encoding.md) |
| `compile: version ... does not match go tool version ...` | `GOROOT` 与 `PATH` 版本错配 | 先执行 `unset GOROOT`，再将目标版本 `go/bin` 放在 `PATH` 最前，避免多版本共用同一 `GOROOT` |
| `build constraints exclude all Go files` | 缺 arm64 文件或标签互斥 | 补充 `*_arm64.go` 及 `//go:build arm64` + `// +build arm64`（含 `noasm`/`noasmtest` 时写互斥交集） |
| `invalid index shift amount: 00200` | amd64 `MOVW`=16 位，arm64 `MOVW`=32 位 | 16 位访存改 `MOVH` 且索引比例 `<<1`；核对全部表项位宽 |
| `illegal or missing addressing mode for symbol R18` | R18 为平台保留寄存器 | 改用 R19 等自由寄存器；避开 R28=g、R30=LR，见 [ABI 参考](../../source-migration-scan/references/plan9/go-runtime-abi.md) |
| `illegal combination ... ADD offset+32(FP), R8, R8` | FP 伪寄存器不能直接参与 ALU | 先装载再运算：`MOVD offset+32(FP), R15; ADD R15, R8, R8` |
| `relocation target xxx not defined` | 同包汇编符号漏写中点 `·` | 在定义和引用处补 `·`（U+00B7）前缀 |
| `label "xxx" multiply defined` | 同 TEXT 内标签重复 | 按 TEXT 重建并唯一化标签，生成后校验计数 |
| `unrecognized instruction "LSLV"/"LSRV"` | Go arm64 无变长标量移位助记符 | 用 freestanding C + `scripts/c2plan9.py` 生成 `WORD` 编码，禁止手算拼装，见 [编码说明](../../source-migration-scan/references/plan9/go116-word-encoding.md) |
| `unrecognized instruction "VEQ"/"PREFETCH"` | 助记符拼写错（应为 `VCMEQ`/`PRFM`） | 核对 `$GOROOT/src/cmd/asm/internal/asm/testdata/arm64.s`，勿凭记忆手写 |

## 运行期错误（Go 汇编候选）

| 症状 | 根因 | 修复 |
|---|---|---|
| `SIGILL: illegal instruction` | 手算 `WORD` 常量出错 | 改用 `c2plan9.py` 重新编译生成，见 [编码说明](../../source-migration-scan/references/plan9/go116-word-encoding.md) |
| `slice bounds out of range` | 同寄存器 `ADD Rn<<k, Rn, Rn` 误当左移加 | 先 `LSL` 再 `ADD`，或确保源与目的寄存器互异 |
| 静默 no-op | 条件分支前一条非置位指令，误用旧 flags | 确保条件分支前一条为 `subs`/`adds`/`ands`/`cmp`（见 [编码说明](../../source-migration-scan/references/plan9/go116-word-encoding.md)） |
| 输出错位 | 漏译隐式状态或寄存器混用 | 用小输入逐值差分，排查后再接线（见 [操作说明](../../source-migration-scan/references/plan9/plan9-operator-workflow.md)） |

## CGO 与链接错误

| 错误信息 | 根因 | 修复 |
|---|---|---|
| `could not determine kind of name for C.xxx` | CGO 调用 x86 专属 C 符号 | 用架构宏隔离并补 arm64 实现 |
| `'immintrin.h' file not found` / `_mm*` / `__m256i` | CGO 未隔离 x86 intrinsics | `#if defined(__x86_64__)` 包裹 x86 代码，arm64 侧用 `<arm_neon.h>` |
| `cgo: C compiler "aarch64-linux-gnu-gcc" not found` | x86 交叉编译缺 C 交叉编译器 | 安装 `gcc-aarch64-linux-gnu` 或在 ARM64 原生编译 |
| `CGO_ENABLED=0 but using C code` | 禁用了 CGO | 设 `CGO_ENABLED=1` 并确保 `gcc` 可用 |
| `cannot find -lxxx` / `ld.lld: unable to find` | 缺少 ARM 版 C 动态/静态库 | 安装或从源码编译 ARM 版库 |
| `undefined reference to 'xxx'` | 库符号缺失或 ABI 不符 | 确认 ARM 版库就位且签名一致 |
| `File in wrong format` | `vendor`/LDFLAGS 含 x86 `.so`/`.a` | 替换为 ARM64 产物或重编 |

## 模块、Bazel 与类型宽度错误

| 错误信息 | 根因 | 修复 |
|---|---|---|
| `go: missing go.sum entry` | `go.sum` 缺 arm64 依赖校验和 | 运行 `go mod tidy` |
| `go: cannot find module` / `Host key verification failed` | 私有仓无权限 | 询问本地仓库路径并在工作副本 `go.mod` 加 `replace`（Bazel 用 `local_repository`） |
| `go: inconsistent importing` / 路径不匹配 | 依赖版本冲突或 `module` 名不一致 | 统一 `go.mod` 中 `require`/`replace` 版本 |
| `no such target ... linux_arm64` / `--config=linux_arm64` | `rules_go` 过旧或 `.bazelrc` 缺 arm64 段 | 升级 `rules_go` 并补 `build:linux_arm64` |
| `dial tcp` / `i/o timeout` / `TLS handshake timeout` 或 `GOTOOLCHAIN` 联网超时 | Go 模块代理或 SumDB 不可达、工具链自动下载联网 | 用 `go_verify_gate.py go-env` 设 `GOTOOLCHAIN=local`、国内 `\|` 代理链与 `GOSUMDB=sum.golang.google.cn`；离线用本地 `GOMODCACHE` + `GOPROXY=off` |
| `cannot use T1 as T2` / `invalid memory address` / `unreachable` | 假定 `int` 宽度或 `unsafe` 内存布局 | 改用明确位宽类型并消除跨平台布局假设 |
