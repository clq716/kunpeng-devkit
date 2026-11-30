# Native 生成链适配与 `asm2arm_tool` 流程

> 适用范围：发现机器码 Loader JIT 或工具生成的静态链接汇编（SL）时按需读取。独立 C/C++ 适配见 [cpp-delegation.md](cpp-delegation.md)。

强制约束（所有阶段与委托子任务通用）：
- 任何阶段（包括排错）都不得反汇编或分析生成的 Native 机器码与汇编逻辑，也不得手改机器码或栈元数据（`EntryOff`、`TextSize`、`MaxStack`、`Pcsp`）。
- 所有 Native 代码生成与重新生成必须且只能通过 `asm2arm_tool` 完成，按入口保留原 JIT 或静态链接（SL）模式，不得互换。

## 1. Phase 1 & 2：来源识别与登记

仅依据路径、生成配置和非生成绑定声明判断来源，不打开机器码字节数组或生成物，也不运行构建探针：

| 来源 | 判断依据 | 后续归属 |
|---|---|---|
| 独立 C/C++ | `.c` / `.cc` / `.cpp` / `.cxx` 及头文件 | Phase 4 按 [cpp-delegation.md](cpp-delegation.md) 委托 |
| Native JIT | 生成配置、机器码字节数组与 Loader 注册声明 | Phase 4 用 `asm2arm_tool --mode JIT` 生成并接入 |
| Native 静态链接 | 生成配置、工具生成的 `.s` 与 Go 静态声明 | Phase 4 用 `asm2arm_tool --mode SL` 生成并保留静态绑定 |

定向检查配置文件与绑定声明（不遍历字节数组）：

```bash
rg --files --hidden -g '!.git' -g 'go.mod' -g 'go.work' -g 'Makefile' -g '*.mk' -g '*.sh' -g '*.tmpl' "$PROJECT_ROOT"
if ((${#STAGE2_NATIVE_CONFIG_FILES[@]})); then
    rg -n 'sonic/loader|WrapGoC|loader\.Load|loader\.CFunc|asm2arm|asm2asm|go:generate|go:linkname|--mode|--goproto' -- "${STAGE2_NATIVE_CONFIG_FILES[@]}"
fi
```

Phase 2 停止条件：
- 记录存在性、模式（`JIT / SL / 混合 / 未知`）及已有 LLVM/Clang 版本；配置不足记为 `未知` 并交 Phase 2 确认。
- 本阶段不测试 Native/Loader 运行环境，也不下载、编译或生成代码；CPU 是否支持 SVE 留到 Phase 4 判断。

## 2. Phase 3 & 4：获取工具与独立构建

仅在 Phase 3/4 执行，不修改 `SOURCE_ROOT`，源码与构建全放在 `$WORK_DIR`。
工具来自 `https://gitcode.com/clq716/sonic.git` 的 `tools/asm2arm_tool`，配套定制 LLVM19 来自 `build_tool.sh` 指定仓库（`https://gitcode.com/clq716/llvm-project.git` 的 `hw_dev` 分支）。
普通发行版 LLVM19 不支持 `--go-frame`，不能替代定制工具链。

```bash
SONIC_REPO_URL=https://gitcode.com/clq716/sonic.git
SONIC_REPO_DIR="$WORK_DIR/downloads/clq716-sonic"
SONIC_TOOL_DIR="$SONIC_REPO_DIR/tools/asm2arm_tool"
SONIC_LLVM_URL=https://gitcode.com/clq716/llvm-project.git
SONIC_LLVM_BRANCH=hw_dev
SONIC_LLVM_SRC="$WORK_DIR/downloads/sonic-llvm"
SONIC_LLVM_BUILD="$WORK_DIR/build/sonic-llvm"
SONIC_LLVM_INSTALL="$WORK_DIR/build/sonic-llvm-install"
SONIC_TOOL_BUILD="$WORK_DIR/build/sonic-asm2arm"
SONIC_BUILD_JOBS=${SONIC_BUILD_JOBS:-2}

git init "$SONIC_REPO_DIR" && git -C "$SONIC_REPO_DIR" remote add origin "$SONIC_REPO_URL"
git -C "$SONIC_REPO_DIR" fetch --depth=1 origin HEAD
git -C "$SONIC_REPO_DIR" sparse-checkout init --cone && git -C "$SONIC_REPO_DIR" sparse-checkout set tools/asm2arm_tool
git -C "$SONIC_REPO_DIR" checkout --detach FETCH_HEAD
test -f "$SONIC_TOOL_DIR/src/CMakeLists.txt" && test -f "$SONIC_TOOL_DIR/scripts/link.ld" && test -f "$SONIC_REPO_DIR/LICENSE"

git init "$SONIC_LLVM_SRC" && git -C "$SONIC_LLVM_SRC" remote add origin "$SONIC_LLVM_URL"
git -C "$SONIC_LLVM_SRC" fetch --depth=1 origin "$SONIC_LLVM_BRANCH" && git -C "$SONIC_LLVM_SRC" checkout --detach FETCH_HEAD

cmake -S "$SONIC_LLVM_SRC/llvm" -B "$SONIC_LLVM_BUILD" -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$SONIC_LLVM_INSTALL" -DLLVM_ENABLE_PROJECTS='clang;lld' -DLLVM_ABI_BREAKING_CHECKS=FORCE_OFF
cmake --build "$SONIC_LLVM_BUILD" --parallel "$SONIC_BUILD_JOBS" && cmake --install "$SONIC_LLVM_BUILD"
cmake -S "$SONIC_TOOL_DIR/src" -B "$SONIC_TOOL_BUILD" -DCMAKE_BUILD_TYPE=Release -DLLVM_DIR="$SONIC_LLVM_INSTALL/lib/cmake/llvm"
cmake --build "$SONIC_TOOL_BUILD" --parallel "$SONIC_BUILD_JOBS" && "$SONIC_TOOL_BUILD/asm2arm_tool" --help
```

- 逐条检查退出码，任一步失败立即中止。已有干净目录可直接复用并记录 commit 到 `state_manager.py`。
- 不要运行完整 Sonic 测试来替代目标项目检查。

## 3. 编译 ARM64 汇编与生成接入

### 3.1 路线与命名规则
- NEON 保底，CPU 支持 SVE 时必须使用配套 SVE 源码与参数另行生成 SVE 路线（缺少配套 SVE 输入或生成失败须保持阻塞）。
- 不允许在生成前将 NEON 源码仅改参数冒充 SVE，也不得增设纯 Go 或标量回退路径。
- 新增包、文件与符号沿用源头组织和命名风格，保持接口签名一致，保留 amd64 原实现与构建入口。

### 3.2 使用定制 Clang 准备 `.s` 输入

保留 `-O3` 与 Go ABI 保留寄存器，禁止降到 `-O0`/`-O1`。输入 `.s` 的文件 stem 必须与 C 导出入口符号名一致。

```bash
SONIC_CLANG="$SONIC_LLVM_INSTALL/bin/clang"
"$SONIC_CLANG" --target=aarch64-linux-gnu \
  -g0 -fverbose-asm -fstack-usage -fsigned-char -Wa,--no-size-directive \
  -fno-ident -fno-jump-tables -ffixed-x28 -ffixed-x9 \
  -mllvm=--go-frame -mllvm=--enable-shrink-wrap=0 -mno-red-zone \
  -fno-stack-protector -nostdlib -O3 -fno-asynchronous-unwind-tables \
  -fno-builtin -fno-exceptions -march=armv8-a+simd \
  "${NATIVE_CPPFLAGS[@]}" -S -o "$NATIVE_ASM" "$NATIVE_SOURCE"
```

SVE 轮次说明：使用配套 SVE 源码与 `-march`，移除 `-mllvm=--enable-shrink-wrap=0`，并补充 `-mllvm -disable-constant-hoisting -fno-addrsig -no-integrated-as`。

### 3.3 按原模式调用 `asm2arm_tool` 并检查接入

| 原调用模式 | 工具参数 | 预期生成物 | 接入要点 |
|---|---|---|---|
| JIT | `--mode JIT --tmpl <模板>` | `input.go`、`input_subr.go`、`input_text_arm64.go` | 模板须含独占一行的 `package {{PACKAGE}}`；确认 Loader 支持 ARM64 |
| SL | `--mode SL --goproto <声明文件>` | `input_subr_arm64.go`、`input_arm64.s` | 保留原静态绑定与 Go 声明；不转入手写 Plan 9 流程 |

```bash
case "$NATIVE_VARIANT" in
  neon) NATIVE_FEATURE_ARGS=() ;;
  sve) NATIVE_FEATURE_ARGS=(--features=+sve) ;;
  *) echo "未知 Native 生成路线" >&2; exit 1 ;;
esac
# 按配套配置追加特性与向量长度，例如 (--features=+sve,+aes --vl=32)
mkdir -p "$NATIVE_OUTPUT"
case "$NATIVE_MODE" in
  JIT) NATIVE_MODE_ARGS=(--mode JIT --tmpl "$NATIVE_TEMPLATE") ;;
  SL) NATIVE_MODE_ARGS=(--mode SL --goproto "$NATIVE_GOPROTO") ;;
  *) echo "未知 Native 调用模式" >&2; exit 1 ;;
esac
"$SONIC_TOOL_BUILD/asm2arm_tool" "${NATIVE_MODE_ARGS[@]}" \
  --source "$NATIVE_ASM" --output "$NATIVE_OUTPUT" \
  --link-ld "$SONIC_TOOL_DIR/scripts/link.ld" \
  --package "$NATIVE_PACKAGE" "${NATIVE_FEATURE_ARGS[@]}"
```

接入检查清单：
- 每个入口、变体和模式使用独立的空输出目录；不仅检查退出码 0，还须逐一核对全部预期产物非空且 Go 语法可解析。
- 补齐 `arm64` 与既有 OS/`!noasm`/`!appengine` 等构建标签交集；目录名包含 `arm64`/`neon`/`sve` 不能替代 Go 构建标签。
- 运行时默认走 NEON；仅当已接入 SVE 产物且运行环境满足全部所需 CPU 特性时才切换 SVE（JIT 在选路后加载）。

## 4. Phase 5：验证与失败处置

- 执行双架构构建与鲲鹏目标机黑盒测试（功能差分、边界输入、未选路径隔离、SVE/非 SVE 运行切换及性能基准）。
- 交叉编译成功不代表运行或性能已验证；缺少目标机时如实标记待验证，工具失败未解决时不得宣称完成。
- 排错路由：独立 C/C++ 编译错回到 [cpp-delegation.md](cpp-delegation.md) 再委托；生成物/Loader/ABI 错仅检查配置、模板、声明与 Loader 版本，修正输入后重跑 `asm2arm_tool`。
- 若本次实际改造并接入了 Native 产物，在最终摘要补充说明：`Native迁移优化仅支持鲲鹏平台运行。`
