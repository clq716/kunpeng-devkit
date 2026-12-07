# Native 生成链适配与 `asm2arm_tool` 流程

> 适用范围：发现机器码 Loader JIT 或工具生成的静态链接汇编（SL）时按需读取。独立 C/C++ 适配见 [cpp-delegation.md](cpp-delegation.md)。

强制约束：
- 任何阶段都不得反汇编或分析生成的 Native 机器码与汇编逻辑，也不得手改机器码或栈元数据（`EntryOff`、`TextSize`、`MaxStack`、`Pcsp`）。
- Native 生成与重新生成必须且只能通过 `asm2arm_tool` 完成，按入口保留原 JIT 或静态链接（SL）模式，不得互换。

## 1. 阶段 2 与阶段 3：来源识别与登记

仅依据路径、生成配置和绑定声明判断来源，不打开机器码字节数组或生成物，也不运行构建探针：

| 来源 | 判断依据 | 后续归属 |
|---|---|---|
| 独立 C/C++ | `.c` / `.cc` / `.cpp` / `.cxx` 及头文件 | 按 [cpp-delegation.md](cpp-delegation.md) 委托 |
| Native JIT | 生成配置、机器码字节数组与 Loader 注册声明 | 用 `asm2arm_tool --mode JIT` 生成并接入 |
| Native 静态链接 | 生成配置、工具生成的 `.s` 与 Go 静态声明 | 用 `asm2arm_tool --mode SL` 生成并保留静态绑定 |

```bash
mapfile -t NATIVE_CONFIG_FILES < <(rg --files --hidden -g '!.git' \
  -g 'go.mod' -g 'go.work' -g 'Makefile' -g '*.mk' -g '*.sh' -g '*.tmpl' "$PROJECT_ROOT")
if ((${#NATIVE_CONFIG_FILES[@]})); then
    rg -n 'sonic/loader|WrapGoC|loader\.Load|loader\.CFunc|asm2arm|asm2asm|go:generate|go:linkname|--mode|--goproto' -- "${NATIVE_CONFIG_FILES[@]}"
fi
```

记录存在性、模式（`JIT / SL / 混合 / 未知`）、LLVM/Clang 版本及工具仓库地址；模式或地址缺失时记为待确认项交阶段 3 确认。阶段 2 不测试 Loader，也不下载或构建工具链。

## 2. 阶段 4：获取工具与独立构建

以下构建仅在 `$WORK_DIR` 内进行（`SOURCE_ROOT` 只读），仓库地址取阶段 3 确认结果；仍缺 `asm2arm_tool` 或定制 LLVM19 地址时停下补问，严禁猜测。普通发行版 LLVM19 不可替代定制工具链：

```bash
ASM2ARM_REPO_URL="${ASM2ARM_REPO_URL:?阶段 3 未确认 asm2arm_tool 仓库地址，先补问再继续}"
CUSTOM_LLVM_URL="${CUSTOM_LLVM_URL:?阶段 3 未确认定制 LLVM19 仓库地址，先补问再继续}"
CUSTOM_LLVM_BRANCH="${CUSTOM_LLVM_BRANCH:-hw_dev}"
ASM2ARM_REPO_DIR="$WORK_DIR/downloads/asm2arm-repo"
ASM2ARM_TOOL_DIR="$ASM2ARM_REPO_DIR/tools/asm2arm_tool"
LLVM_SRC="$WORK_DIR/downloads/custom-llvm"
LLVM_BUILD="$WORK_DIR/build/custom-llvm"
LLVM_INSTALL="$WORK_DIR/build/custom-llvm-install"
TOOL_BUILD="$WORK_DIR/build/asm2arm_tool"

git clone --depth=1 --filter=blob:none --sparse "$ASM2ARM_REPO_URL" "$ASM2ARM_REPO_DIR"
git -C "$ASM2ARM_REPO_DIR" sparse-checkout set tools/asm2arm_tool
test -f "$ASM2ARM_TOOL_DIR/src/CMakeLists.txt" && test -f "$ASM2ARM_TOOL_DIR/scripts/link.ld"
git clone --depth=1 --branch "$CUSTOM_LLVM_BRANCH" "$CUSTOM_LLVM_URL" "$LLVM_SRC"
cmake -S "$LLVM_SRC/llvm" -B "$LLVM_BUILD" -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$LLVM_INSTALL" -DLLVM_ENABLE_PROJECTS='clang;lld' -DLLVM_ABI_BREAKING_CHECKS=FORCE_OFF
cmake --build "$LLVM_BUILD" --parallel "${BUILD_JOBS:-2}" && cmake --install "$LLVM_BUILD"
cmake -S "$ASM2ARM_TOOL_DIR/src" -B "$TOOL_BUILD" -DCMAKE_BUILD_TYPE=Release -DLLVM_DIR="$LLVM_INSTALL/lib/cmake/llvm"
cmake --build "$TOOL_BUILD" --parallel "${BUILD_JOBS:-2}" && "$TOOL_BUILD/asm2arm_tool" --help
```

逐条核对退出码，失败即中止；已有干净目录可复用。勿跑上游完整测试替代目标项目检查。

## 3. 编译 ARM64 汇编与接入

NEON 必须交付；CPU 支持 SVE 时须用配套 SVE 源码与参数另行生成 SVE 路线，严禁仅改参数把 NEON 源码冒充 SVE，不得增设纯 Go 或标量回退。

准备 `.s` 输入时保留 `-O3` 与 Go ABI 保留寄存器（禁降 `-O0`/`-O1`），`.s` 文件 stem 须与 C 导出入口符号一致：

```bash
"$LLVM_INSTALL/bin/clang" --target=aarch64-linux-gnu -g0 -fverbose-asm -fstack-usage \
  -fsigned-char -Wa,--no-size-directive -fno-ident -fno-jump-tables -ffixed-x28 -ffixed-x9 \
  -mllvm=--go-frame -mllvm=--enable-shrink-wrap=0 -mno-red-zone -fno-stack-protector \
  -nostdlib -O3 -fno-asynchronous-unwind-tables -fno-builtin -fno-exceptions \
  -march=armv8-a+simd "${NATIVE_CPPFLAGS[@]}" -S -o "$NATIVE_ASM" "$NATIVE_SOURCE"
```

SVE 轮次使用配套 SVE 源码与 `-march`，移除 `-mllvm=--enable-shrink-wrap=0`，并追加 `-mllvm -disable-constant-hoisting -fno-addrsig -no-integrated-as`。

| 原模式 | 工具参数 | 预期生成物 | 接入要点 |
|---|---|---|---|
| JIT | `--mode JIT --tmpl <模板>` | `input.go`、`input_subr.go`、`input_text_arm64.go` | 模板须含独占一行的 `package {{PACKAGE}}`；确认 Loader 支持 ARM64 |
| SL | `--mode SL --goproto <声明>` | `input_subr_arm64.go`、`input_arm64.s` | 保留原静态绑定与 Go 声明；不转入手写 Plan 9 流程 |

```bash
# NATIVE_VARIANT: neon -> (), sve -> (--features=+sve，按需追加特性与 --vl=32)
# NATIVE_MODE: JIT -> (--mode JIT --tmpl "$NATIVE_TEMPLATE"), SL -> (--mode SL --goproto "$NATIVE_GOPROTO")
mkdir -p "$NATIVE_OUTPUT" && "$TOOL_BUILD/asm2arm_tool" "${NATIVE_MODE_ARGS[@]}" \
  --source "$NATIVE_ASM" --output "$NATIVE_OUTPUT" \
  --link-ld "$ASM2ARM_TOOL_DIR/scripts/link.ld" --package "$NATIVE_PACKAGE" "${NATIVE_FEATURE_ARGS[@]}"
```

- 检查清单：每个变体使用独立空目录并核对产物非空可解析；补齐 `arm64` 与既有 OS、`!noasm`、`!appengine` 构建标签交集；默认走 NEON，仅 CPU 特性满足时切换 SVE。

登记：接入的 Native 入口用 `state_manager.py entry --route asm2arm ...` 记录；`generator_route=sonic-native` 时 `gate` 免检 `c2plan9_generated`（仍须登记 `.abi0` 与双标签），报告据此识别 Native 产物。

## 4. 阶段 5 验证与阶段 6 交付处置

执行双架构构建与鲲鹏目标机黑盒测试；无目标机时如实标为待验证，工具失败未解不得宣称完成。
独立 C/C++ 编译错回 [cpp-delegation.md](cpp-delegation.md) 处理；Loader 或 ABI 错只核对配置、模板、声明与 Loader 版本，再重跑 `asm2arm_tool`。

实际接入 Native 产物时，最终摘要必须附上（按第 3 节登记后由 `state_manager.py render` 自动写入）：
「Native迁移优化仅支持鲲鹏平台运行。此说明仅针对本次新增或更新的 arm64 Native 优化路径，原有 x86 分支保持原来的运行支持范围。」
