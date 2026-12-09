# Sonic Native JIT / SL 专有流程

> 适用范围：仅当项目包含 Sonic Native JIT/SL Loader 且阶段 3 选定 `generator_route == sonic-native` 时使用；常规 Go Plan 9 汇编统一走 [plan9-operator-workflow.md](plan9/plan9-operator-workflow.md)（三库资产 + `c2plan9.py`）。

强制约束：
- 不得手改生成的机器码字节数组、`WORD` 编码或栈元数据（`EntryOff`、`TextSize`、`MaxStack`、`Pcsp`）。
- Native JIT 与静态链接（SL）按入口各自保留原模式，不得互换；普通发行版 LLVM 不可替代定制 LLVM19（须通过 `-mllvm=--go-frame` 探测）。
- 生成任何 SVE 目标前必须探测并确认目标机 SVE 向量长度 (VL，字节)，且显式传入 `--vl=<bytes>`，严禁默认写死 `32` 或留空。

## 1. 阶段 1–3：VL 探测、工具链识别与确认

1. 预检探测：阶段 1 `preflight_scan.py` 自动通过 `prctl(PR_SVE_GET_VL=51)` 与 `/proc/sys/abi/sve_default_vector_length` 读取 `sve_vl_bytes`/`sve_vl_bits`/`sve_vl_source`，并主动探测定制 Clang（`-mllvm=--go-frame`）、`asm2arm_tool` 与 `link.ld`。
2. 已有 Native 配置扫描（阶段 2 只读）：

```bash
if git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    mapfile -t NATIVE_CONFIG_FILES < <(
        git -C "$PROJECT_ROOT" ls-files \
            | grep -E '(^|/)(go\.mod|go\.work|Makefile)$|\.(mk|sh|tmpl)$' \
            | grep -Ev '(^|/)\.(git|dsh|zcode|opencode|claude|cursor|codex|trae|gemini|agents)/' \
            | sed "s#^#$PROJECT_ROOT/#"
    )
else
    mapfile -t NATIVE_CONFIG_FILES < <(
        find "$PROJECT_ROOT" -mindepth 1 \( -type d -name '.*' -o -name 'node_modules' \) -prune -o \
            -type f \( -name 'go.mod' -o -name 'go.work' -o -name 'Makefile' -o -name '*.mk' -o -name '*.sh' -o -name '*.tmpl' \) -print
    )
fi
if ((${#NATIVE_CONFIG_FILES[@]})); then
    grep -En 'sonic/loader|WrapGoC|loader\.Load|loader\.CFunc|asm2arm|asm2asm|go:generate|go:linkname|--mode|--goproto' -- "${NATIVE_CONFIG_FILES[@]}"
fi
```

阶段 1 不自动构建该工具链（需仓库地址）。阶段 1/2 缺定制工具链或未读到 SVE VL 时，写入待确认项在阶段 3 一次问清（仓库地址或本地路径、目标机 SVE VL 字节数）。

## 2. 准备工具链（阶段 3 确认后每台机器一次）

先跑环境检查。`check-env` 返回 `ready: true` 说明机器级登记表里已有可用工具链，直接进入第 3 节；否则在阶段 3 拿到仓库地址并确认后，装到机器级前缀并自动登记，之后的任务直接复用，不再重复构建：

```bash
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" check-env --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json"
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" setup --prefix /opt/kunpeng-migration \
  --work-dir "$WORK_DIR" --asm2arm-repo "$ASM2ARM_REPO_URL" \
  --custom-llvm-url "$CUSTOM_LLVM_URL" \
  --custom-llvm-branch "${CUSTOM_LLVM_BRANCH:-hw_dev}" --jobs "${BUILD_JOBS:-2}"
```

三个来源地址可省略，省略时取登记表的 `asm2arm_repo`、`custom_llvm_url`、`custom_llvm_branch`。登记表各键的含义与查找顺序见 [tool-registry.md](../../environment-prepare/references/tool-registry.md)。

## 3. 编译与调用 `asm2arm_tool`（共用 SL 与 JIT）

统一由 `asm2arm_build.py build` 按 `--tier` 组合定制 Clang 编译参数与 `asm2arm_tool` 参数：
- 基础参数：`--target=aarch64-linux-gnu -g0 -fverbose-asm -fstack-usage -fsigned-char -Wa,--no-size-directive -fno-ident -fno-jump-tables -ffixed-x28 -ffixed-x9 -mllvm=--go-frame -mno-red-zone -fno-stack-protector -nostdlib -O3 -fno-asynchronous-unwind-tables -fno-builtin -fno-exceptions`；
- `scalar`/`neon`：追加 `-mllvm=--enable-shrink-wrap=0`（`scalar` 禁向量化，`neon` 用 `-march=armv8-a+simd`）；
- `sve`：使用配套 SVE 源码与 `-march=armv8-a+sve`，去掉 `-mllvm=--enable-shrink-wrap=0`，追加 `-mllvm -disable-constant-hoisting -fno-addrsig -no-integrated-as`，并在 `asm2arm_tool` 强制传 `--features=+sve --vl=<vl_bytes>`。中间 `.s` stem 自动对齐导出 C 入口符号。

| 场景 | `--mode` 参数 | 输出产物 | 接入要点 |
|---|---|---|---|
| Native SL | `--mode SL --go-sig ...` 或 `--goproto <file>` | `*_arm64.s`、`*_subr_arm64.go` | 自动补齐 Go 1.16+ 双构建标签；`--go` 调 `go tool asm` 核验；ABI 规则见 [go-runtime-abi.md](plan9/go-runtime-abi.md) 与 [go116-word-encoding.md](plan9/go116-word-encoding.md) |
| Native JIT | `--mode JIT --tmpl <模板>` | `input.go`、`input_subr.go`、`input_text_arm64.go` | 模板须含独占一行 `package {{PACKAGE}}` |

```bash
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" build \
  --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" \
  --mode SL --tier sve --input "$WORK_DIR/build/csrc/kernel_sve.c" \
  --c-func kernel_sve --go-sig "func Kernel(p []byte) int" --package "$PKG_NAME" \
  -I "$SKILL_DIR/assets/plan9-arm64/atoms/primitives" \
  --output-dir "$WORK_DIR/build/asm2arm/$PKG_SLUG/sve" \
  --out-s "$PROJECT_ROOT/$PKG_REL/kernel_sve_arm64.s" \
  --out-go "$PROJECT_ROOT/$PKG_REL/kernel_sve_subr_arm64.go" --go "$PROJECT_GO"
```

登记：`state_manager.py entry --route asm2arm --asm-file ... --abi0-verified --dual-tags-ok --asm2arm-generated`；若本机与目标机 VL 为 16 字节 (`SVE_VL_128BIT`)，务必与充分展开的 NEON 同场实测择优。

## 4. 验证与交付说明

SVE 必须执行与目标机 VL 匹配的差分、保护页及 ABBA 实测；独立 C/C++ 编译错回 [cpp-delegation.md](cpp-delegation.md)，JIT 模板错核对 `--tmpl` 与 Loader 版本，Plan 9 编译与标签排查见 [build-error-quickfix.md](../../sourcecode-build-verify/references/build-error-quickfix.md)。

实际接入 Native / `asm2arm_tool` 产物时，最终摘要须保留 `state_manager.py render` 写入的说明：
「Native迁移优化仅支持鲲鹏平台运行。此说明仅针对本次新增或更新的 arm64 Native 优化路径，原有 x86 分支保持原来的运行支持范围。」
