# 项目 Go 版本与汇编能力

阶段 1/2 只读取版本、配置和已有证据；阶段 4 扫描及确认完成后才编译能力样例，阶段 5 运行验证。适用于普通 Plan 9 和项目构建；Native 的生成/Loader 仍遵循其专用参考。

## 锁定实际项目工具链

记录项目现有 `go.mod` 的 `go`/`toolchain`、CI、Docker、`.go-version`、Bazel/Make/Blade 配置和实际 `go version`，以及工具链路径、发行方和构建标识。`go.mod go` 是语言/最低版本要求，不能单独当作已锁定的完整编译器版本。明确的项目构建配置与实际可复现构建共同确定原工具链；证据冲突在阶段 3 确认，不自行选择新版。

- 保留项目原有版本要求和发行方。缺少工具链时准备相同版本，不修改项目迁就当前机器。
- 项目版本支持范围由已有声明或用户确定；默认只验证实际使用版本，不能强制七版本矩阵。
- 工具生成环境可独立使用 LLVM、Clang、Python 或工具自己的 Go，但不能进入业务依赖图或抬高业务构建版本。
- `go mod tidy`、依赖替换和构建工具适配后检查版本指令及实际工具链；不能自动 `go get ...@latest` 或复制案例中的固定 Go 镜像版本。
- Go 1.21 及以后检查自动工具链选择；验证时显式使用已锁定可执行文件和适用的 `GOTOOLCHAIN=local`，发现不匹配即修正环境或报告，不能将自动升级后的结果算作原版本通过。
- 在首次生成和构建前，以锁定 Go 的绝对路径分别执行 `version`、`env GOROOT GOTOOLDIR`、`tool asm -V=full` 和 `tool compile -V=full`。Go、汇编器、编译器来自不同发布版本时，给该次调用设置锁定 SDK 的 `GOROOT`。自带完整 SDK 的 Go 也可清除外部 `GOROOT` 后重新核对。以相同环境执行后续探针、构建和测试。

## 按能力选实现

| 条件 | 选择与核验 |
|---|---|
| 4.2.2 已委托的 SVE 专项明确指定 WORD，硬件和作用范围符合要求 | [直接生成 WORD](plan9-template-library.md#专项直接生成-word)，用原项目工具链核验最终汇编 |
| 当前硬件/OS 支持 SVE，项目汇编器支持本次全部所需形式 | 普通 Plan 9 可用模板生成器 `auto` 输出已验证的助记符，并保留运行时 CPU 分派 |
| 硬件支持 SVE，但汇编器缺少所需指令或操作数形式 | 依据阶段 3 直接授权或统一委托自动选择并记录 WORD，按[授权接口](plan9-template-library.md#阶段-3-授权接口)派生精确 scope；明确拒绝或真实范围缺口才采用适用的非 WORD 路线并记录限制 |
| 方言映射不完整、构建配置错误或工具执行失败 | 核对诊断并处理缺口。此类结果不构成 WORD 降级依据 |
| 当前运行硬件不支持某项扩展 | 不执行该变体；SVE 不代表 SVE2、AES、CRC 等全部扩展存在 |
| 工具不能生成某种复杂结构 | 模型分析完整调用、栈与重定位，继续生成合适的 Plan 9；工具限制不是函数迁移范围限制 |
| Native | 仍按当前执行机器决定 SVE 生成，且只用 `asm2arm_tool`，普通模板与 WORD 授权均不适用 |

能力探针覆盖模板实际需要的指令、寄存器与操作数形式，并使用项目锁定的 Go 及目标包有效的汇编参数。探针在项目外的隔离工作目录生成构建产物。厂商语法与 GNU/LLVM 语法可能不同，遇到生成器尚未适配的形式时，按该工具链文档核对转换。[模板生成器](plan9-template-library.md#实例化与-sve-编码)

已检查的上游 Go 1.20–1.26 arm64 指令表缺少原生 SVE 助记符。上游 Go 1.27 汇编器通过 `GOEXPERIMENT=simd` 提供部分 SVE 指令形式。Go for openEuler 文档也描述了厂商扩展。实际支持取决于项目工具链、构建参数和模板所需形式，保持项目已锁定的版本和实验开关。[Go 1.27.4 汇编器源码](https://github.com/golang/go/blob/go1.27.4/src/cmd/internal/obj/arm64/asm7.go)

## 旧版本和 ABI 差异

| 范围 | 影响迁移的差异 |
|---|---|
| Go 1.16 及更早 | `//go:build` 尚不能替代 `// +build`；同时覆盖新旧版本时保留等价双格式与空行，文件后缀仍以 `_arm64.go` / `_arm64.s` 等结束 |
| Go 1.17 | 开始识别 `//go:build`；寄存器调用约定首先用于部分 amd64 平台，不代表 arm64 已切换；`unsafe.Add`/`unsafe.Slice` 才引入 |
| Go 1.18 | 寄存器调用约定扩展到 arm64；泛型/`any` 不能出现在 Go 1.16 模板及测试辅助代码中 |
| Go 1.20 | PGO 为预览功能，只有项目实际支持且有代表性 profile 时评估；不为了 PGO 升级项目 |
| Go 1.21+ | 核实自动工具链选择，不能让实际执行版本静默改变 |
| Go 1.23+ | 上游增加 `GOARM64`，它不是 SVE 开关；厂商新增选项必须标明来源，不能复制到上游工具链 |
| Go 1.26 | 上游实验 `simd/archsimd` 仅 amd64，不是旧版 arm64/SVE 的通用解决方案 |

普通 Go 包手写汇编使用该版本支持的 ABI0，由工具链适配 Go 调用；不直接复制 `<ABIInternal>` 编译输出。非叶函数逐一处理 LR/FP/SP、参数区、栈增长和指针元数据；保留 R18、R27、R28 等该工具链规定的专用寄存器，正确使用链接寄存器与帧指针。`NOSPLIT`、`NOFRAME`、`noescape` 按实际语义选择，不作为通用加速开关。

CPU 探测优先复用项目现有实现。需要 `x/sys/cpu` 时检查所选版本的 `go.mod` 与实际依赖图，不能统一锁定一个适用于所有旧 Go 的版本。检测 API 存在、汇编能够编码和机器能够执行是三个独立结论。

## 证据与维护

以下来源核查于 2026-11-16；使用更新或厂商工具链时按实际源码补充证据，记录完整版本与日期：

- [上游 Go 1.26 arm64 指令表](https://raw.githubusercontent.com/golang/go/go1.26.0/src/cmd/internal/obj/arm64/anames.go)。
- [openEuler 24.03 LTS SP4 Go 优化说明](https://docs.openeuler.org/zh/docs/24.03_LTS_SP4/server/compiler/golang/golang_user_guide.html)：仅证明该发行版文档描述了 SVE 汇编扩展，不证明所有 openEuler 安装均具备。
- [Go 1.17](https://go.dev/doc/go1.17)、[Go 1.18](https://go.dev/doc/go1.18)：构建约束、接口与 ABI 版本边界。
- [Go 汇编说明](https://go.dev/doc/asm)、[内部 ABI 说明](https://go.dev/src/cmd/compile/abi-internal)：项目对应版本源码优先。
- [Go 1.23](https://go.dev/doc/go1.23)、[Go 1.26](https://go.dev/doc/go1.26)、[PGO](https://go.dev/doc/pgo)。
