# 编译错误快速修复速查表

> 阶段 5 编译验证循环的第一级错误查询表，按错误关键字匹配常见问题。
> 查询顺序：本速查表（第 1 级）→ [migration-cases/](migration-cases/) 案例库（第 2 级）。

## 使用方式

1. 从编译错误日志（`$WORK_DIR/logs/build_<N>.log`）提取错误关键字
2. 按错误类别扫下方对应表格，匹配「错误信息」列
3. 命中后按「修复」列描述修复
4. 未命中则查阅 [migration-cases/](migration-cases/) 案例库（第 2 级）

## Go 汇编错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `asm: unknown instruction` | Go 汇编文件使用了 x86 专属指令 | 回到[普通 Plan 9 算子迁移流程](../../references/plan9-operator-workflow.md)生成 ARM64 候选。缺 SVE 助记符时直接发经核验的 `WORD` |
| `asm: bad assembly` | 汇编语法在 arm64 上不兼容 | 检查汇编指令是否为 x86 专属，提供 arm64 版本 |
| `asm: instruction doesn't use operand` | ARM 汇编指令操作数数量错误 | 参考 ARM 汇编手册修正指令格式 |
| `unrecognized instruction "CNTB"` / 任意 SVE 助记符 | Go 1.16~1.26 实测均无 SVE 助记符（1.27+ 需 GOEXPERIMENT=simd） | 改用 `WORD $0x...` 机器码；通过 `c2plan9.py`（`clang -march=armv8-a+sve` + `objdump`）提取，见 [go116-word-encoding.md](../../source-migration-scan/references/plan9/go116-word-encoding.md) |
| `compile: version "go1.16.15" does not match go tool version "go1.24.6"` | 只设了 GOROOT 或 PATH 之一，go 二进制与标准库版本错配 | `export GOROOT=<目标go> && export PATH=$GOROOT/bin:$PATH` 分两条命令执行（同一行 `$GOROOT` 会取旧值） |
| `build constraints exclude all Go files` | 缺少 arm64 版本的源文件 | 创建 `*_arm64.go`，补全双标签 `//go:build arm64` + `// +build arm64`（若含 `noasm`/`noasmtest` 兜底须写互斥交集） |
| `invalid index shift amount: 00200` | amd64 `MOVW`=16 位存储，arm64 `MOVW`=32 位，16 位表项存储应 `MOVH` 且索引比例 `<<1`（报错指向移位量，实为位宽） | 访存宽度按字节数对齐：amd64 W→arm64 H；批量核对表项存储 |
| `illegal or missing addressing mode for symbol R18` | R18 是 AArch64 平台保留寄存器（报错伪装成寻址模式问题） | 换 R19 等自由寄存器；R28=g、R30=LR 同理（见 [go-runtime-abi.md](../../references/go-runtime-abi.md)） |
| `illegal combination ... ADD offset+32(FP), R8, R8` | FP 伪寄存器只能做数据搬运源，不能直接参与 ALU 运算 | 先装载再运算：`MOVD offset+32(FP), R15; ADD R15, R8, R8` |
| `relocation target xxx not defined`（报在使用方包的测试二进制） | 同包符号漏写中间点 `·`（U+00B7）；编译期不报、链接期报 | 在符号引用/定义处补 `·` 前缀；注意报错位置与根因文件不同包 |
| `label "xxx" multiply defined` | 同一 TEXT 作用域内重复标签（常见于生成脚本缺 TEXT 边界；两架构标签均按 TEXT 作用域管理） | 按 TEXT 重建指令体并唯一化标签；生成脚本必须输出前断言（替换计数/TEXT 数） |
| `unrecognized instruction "LSLV"/"LSRV"` | Go arm64 汇编器无标量变长移位助记符（基础 ISA 缺口，非 SVE 特有） | 走 WORD：`lslv=0x9ac02000\|Rm<<16\|Rn<<5\|Rd`（lsrv 基数 `0x9ac02400`），编码流程见 [go116-word-encoding.md](../../source-migration-scan/references/plan9/go116-word-encoding.md)，嵌入前必须过断言 |
| `unrecognized instruction "VEQ"/"PREFETCH"` | 助记符记错（实际为 `VCMEQ` / `PRFM`） | 以 `$GOROOT/src/cmd/asm/internal/asm/testdata/arm64.s` 与探针编译核对拼写，勿凭记忆 |

## 运行期错误（Go 汇编候选，测试失败特征）

| 症状 | 根因 | 修复 |
|------|------|------|
| `SIGILL: illegal instruction`（PC 落在 WORD 处） | WORD 常量嵌入错值（手算或公式推导未经过工具链编译） | 改用 `c2plan9.py` 重新编译生成，见 [go116-word-encoding.md](../../source-migration-scan/references/plan9/go116-word-encoding.md) |
| `slice bounds out of range`（panic 在算子内核） | 同寄存器"移位加"直译：`ADD Rn<<k, Rn, Rn` 语义 = (k+1)×n ≠ n<<k（amd64 LEAQ 是两个独立寄存器的地址运算） | 统一先 `LSL` 再 `ADD`，或确认源目的寄存器互异 |
| 静默 no-op（候选不 crash、不脏写、state 原样返回） | 条件分支紧邻前一条为非置位 sub/add，分支消费调用方残留 flags | WORD 流校验每个条件分支前一条为置位类（subs/adds/ands/cmp），见 [go116-word-encoding.md](../../source-migration-scan/references/plan9/go116-word-encoding.md) §2 |
| token 流或输出错位（下游无关位置失败） | 翻译漏隐式数据流重载或寄存器角色混用 | 写调试驱动直调内核、小输入逐值比对真值；先单内核差分再接线（见 [算子流程](../../references/plan9-operator-workflow.md)） |

## CGO 编译错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `could not determine kind of name for C.xxx` | CGO 引用的 C 符号在 arm64 上不可用 | 检查 C 代码是否使用 x86 专属 API，用架构宏隔离 |
| `'immintrin.h' file not found` | CGO 代码引用 x86 intrinsics 头文件 | 用 `#if defined(__x86_64__)` 包裹 `#include`，arm64 侧用 `<arm_neon.h>` 替代 |
| `'_mm256_loadu_ps' undeclared` | CGO 代码使用 x86 AVX intrinsics | 同上，arm64 侧提供 NEON 替代实现 |
| `error: unknown type name '__m256i'` | x86 AVX 类型未定义 | 用架构宏隔离，arm64 侧使用 `float32x4_t` 等 NEON 类型 |
| `cgo: C compiler "aarch64-linux-gnu-gcc" not found` | 交叉编译缺少 C 交叉编译器 | 安装 `gcc-aarch64-linux-gnu` 包，或改在 ARM 服务器原生编译 |
| `CGO_ENABLED=0 but using C code` | CGO 代码存在但禁用了 CGO | 设置 `CGO_ENABLED=1` 并确保 C 编译器可用 |

## 链接错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `cannot find -lxxx` | CGO 链接的 C 库在 ARM 上不存在 | 安装 ARM 版本的 C 库，或从源码编译 |
| `undefined reference to 'xxx'` | ARM 版库缺少符号或 ABI 不匹配 | 确认 ARM 版库已就位，符号签名一致 |
| `error adding symbols: File in wrong format` | x86 `.so`/`.a` 被 ARM 链接器处理 | 检查 vendor 目录或 CGO LDFLAGS 中的库，替换为 ARM 版本 |
| `ld.lld: error: unable to find library -lxxx` | 链接器找不到 ARM 版 C 库 | 确认 `#cgo LDFLAGS: -lxxx` 指定的库已安装 ARM 版本 |

## Go 模块依赖错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `go: missing go.sum entry` | go.sum 缺少 arm64 依赖的校验和 | 执行 `go mod tidy` 更新 go.sum |
| `go: cannot find module` | 私有模块仓库无权限或不存在 | 向用户提问获取代码仓路径，用 `replace` 指向本地路径 |
| `go: inconsistent importing` | 依赖版本冲突 | 检查 go.mod 中的 require/replace，统一版本 |
| `module declares its path as X but was required as Y` | 模块路径不匹配 | 修正 go.mod 中的模块路径或 replace 指令 |

## Bazel 构建系统错误（rules_go）

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `no such target '@io_bazel_rules_go//go/toolchain:linux_arm64'` | rules_go 版本过旧不支持 arm64 | 升级 rules_go 版本 |
| `Unrecognized option: --config=linux_arm64` | .bazelrc 未配置 arm64 段 | 在 .bazelrc 中添加 `build:linux_arm64` 配置段 |
| `Host key verification failed` | SSH 克隆私有仓库失败 | 向用户提问获取地址或本地路径 |
| `go: download error` | Bazel go_repository 拉取私有模块失败 | 改用 local_repository 或提供本地路径 |

## 编译严格性差异

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `cannot use xxx (variable of type T1) as T2 value in assignment` | 类型大小在不同平台不同 | 使用明确宽度类型（int32/int64/uint32 等）替代 int/uint |
| `panic: runtime error: invalid memory address` | unsafe 指针操作在 arm64 上布局不同 | 检查 unsafe.Pointer 操作，避免假设内存布局 |
| `fatal error: unreachable` | 运行时检测到不安全操作 | 检查 reflect/unsafe 使用，确保跨平台安全 |
