# Sonic Native JIT / SL 专有流程

> 适用范围：仅当项目含 Sonic Native JIT/SL Loader 且阶段 3 选定 `generator_route == sonic-native` 时使用；常规 Plan 9 汇编走 [plan9-operator-workflow.md](plan9/plan9-operator-workflow.md)。

强制约束：
- 不得手改生成的机器码字节数组、`WORD` 编码或栈元数据（`EntryOff`、`TextSize`、`MaxStack`、`Pcsp`）。
- Native JIT 与静态链接（SL）按入口保留原模式，不得互换；发行版 LLVM 不可替代定制 LLVM19（须通过 `-mllvm=--go-frame` 探测）。
- 选定 JIT 或 SL 前必须完成第 1.1 节的 JIT 可行性核对；不得仅凭上游已发布的 loader 版本缺目标架构实现就判定 JIT 不可用。
- 生成任何 SVE 目标前必须探测并确认目标机 SVE 向量长度 (VL，字节)，且显式传入 `--vl=<bytes>`，严禁默认写死 `32` 或留空。
- Sonic Native 作用域（`/native/`、`/loader/` 目录与 `native_amd64` 产物，即预检 `cgo.sonic_native_c_files` 与 `plan9_asm.sonic_native_asm_files`）的实现与生成物排除出 CPG、brief、三库算子与优先级排序流程；严禁读取、移植其 amd64 汇编或机器码。
- `build --input` 的 C 源码优先取项目自带 native C 源码；缺失时按项目纯 Go 实现语义与 `atoms/primitives/` 合成，严禁参考 amd64 汇编、机器码或反汇编。
- native C 含 x86 专属 intrinsics、头或内联汇编时（预检 `cgo.sonic_native_c_adapt_files`），按阶段 3 决策 `dep_native_c_delegation` 先委托 `cpp-kunpeng-migration` 做源码级适配，适配产物必须落回项目；不得由本 Skill 自行改写 native C。

## 1. 阶段 1–3：VL 探测、工具链识别与确认

1. 预检探测：阶段 1 通过 `prctl(PR_SVE_GET_VL=51)` 与 `/proc/sys/abi/sve_default_vector_length` 读取 `sve_vl_bytes`/`sve_vl_bits`/`sve_vl_source`，并探测定制 Clang（`-mllvm=--go-frame`）、`asm2arm_tool` 与 `link.ld`。
2. 已有 Native 配置扫描（阶段 2 只读）：

```bash
if git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    mapfile -t F < <(git -C "$PROJECT_ROOT" ls-files | grep -E '(^|/)(go\.mod|go\.work|Makefile)$|\.(mk|sh|tmpl)$' \
        | grep -Ev '(^|/)\.(git|dsh|zcode|opencode|claude|cursor|codex|trae|gemini|agents)/' | sed "s#^#$PROJECT_ROOT/#")
else
    mapfile -t F < <(find "$PROJECT_ROOT" -mindepth 1 \( -type d -name '.*' -o -name 'node_modules' \) -prune -o \
        -type f \( -name 'go.mod' -o -name 'go.work' -o -name 'Makefile' -o -name '*.mk' -o -name '*.sh' -o -name '*.tmpl' \) -print)
fi
grep -En 'sonic/loader|WrapGoC|loader\.Load|loader\.CFunc|asm2arm|asm2asm|go:generate|go:linkname|--mode|--goproto' -- "${F[@]}"
```

阶段 1 不自动安装该工具链。LLVM 由 `build_tool.sh` 安装；阶段 3 只需确认执行 `setup` 与目标机 SVE VL 字节数。

## 1.1 模式选择前的 JIT 可行性核对（阶段 3 必做）

- loader 与 `asm2arm_tool` 同源，位于 `https://gitcode.com/clq716/sonic.git`（`main` 分支）的 `loader/` 目录；核对目标架构支持以该仓库为准，本机模块缓存只作线索，不得把缓存里有无某个版本当成结论。
- 按版本处理 loader：锁定版本已支持目标架构则保持；不支持但该仓库 `loader/` 提供支持目标架构的版本（含预发布版本）时，能从代理获取就改 `require`，否则用 `replace` 指向仓库内 `loader/` 的本地克隆；没有任何版本支持时才按例外登记改走 SL。结论与证据写入阶段 3 待确认项。
- JIT 需要 `--tmpl` 模板与 `loader.WrapGoC` 形态的导出层，项目通常只带源架构模板；缺模板说明接入层待补，不得据此判定 loader 不支持目标架构。
- 依赖中已生成的 native 文本包是架构专属的：loader 支持目标架构只解决能否编译，不提供文本，须逐包确认目标架构覆盖。
- 模式以核对结论为准并记录依据；确需把 JIT 入口改成 SL 时按例外登记并经用户确认，不得静默互换。

## 2. 准备工具链（阶段 3 确认后每台机器一次）

`check-env` 返回 `ready: true` 时直接进入第 3 节；否则执行 `setup`，装到统一工具目录并登记，后续任务复用（不需要任何仓库地址参数）：

```bash
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" check-env --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json"
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" setup --work-dir "$WORK_DIR"
```

`setup` 依次执行：

1. 稀疏克隆 `https://gitcode.com/clq716/sonic.git`（`main` 分支，`tools/asm2arm_tool`）到 `/opt/kunpeng-migration/tools/asm2arm_tool/`。同一仓库的 `loader/` 提供带目标架构支持的 loader 版本，JIT 路线按第 1.1 节引用。
2. 执行 `build_tool.sh`（`tools/asm2arm_tool/scripts/` 下）安装 asm2arm_tool 的依赖与 LLVM。
3. 定位它产出的 `asm2arm_tool`，跑 `--help` 校验。
4. 记录工具目录里支持 `--go-frame` 的 clang 并登记。

**硬约束**：只执行该 `build_tool.sh` 并信任它的结果，严禁读取或解析它；本驱动不自行构建 LLVM、不用 cmake 构建 asm2arm_tool、也不拼装等价安装命令。脚本失败或没产出可执行文件时按 [exception-handling.md](../../references/exception-handling.md) 处理。

`--asm2arm-repo` / `--asm2arm-branch` 省略时取登记表；`--force` 重新克隆，`--skip-build-tool-script` 跳过脚本。各键见 [tool-registry.md](../../environment-prepare/references/tool-registry.md)。

## 3. 编译与调用 `asm2arm_tool`（共用 SL 与 JIT）

由 `asm2arm_build.py build` 按 `--tier` 组合定制 Clang 与 `asm2arm_tool` 参数：
- 基础参数：`--target=aarch64-linux-gnu -g0 -fverbose-asm -fstack-usage -fsigned-char -Wa,--no-size-directive -fno-ident -fno-jump-tables -ffixed-x28 -ffixed-x9 -mllvm=--go-frame -mno-red-zone -fno-stack-protector -nostdlib -O3 -fno-asynchronous-unwind-tables -fno-builtin -fno-exceptions`；
- `scalar`/`neon`：追加 `-mllvm=--enable-shrink-wrap=0`（`scalar` 禁向量化，`neon` 用 `-march=armv8-a+simd`）；
- `sve`：使用配套 SVE 源码与 `-march=armv8-a+sve`，去掉 `-mllvm=--enable-shrink-wrap=0`，追加 `-mllvm -disable-constant-hoisting -fno-addrsig -no-integrated-as`，并在 `asm2arm_tool` 强制传 `--features=+sve --vl=<vl_bytes>`。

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

登记：`state_manager.py entry --route asm2arm --asm-file ... --abi0-verified --dual-tags-ok --asm2arm-generated`；本机与目标机 VL 为 16 字节时与充分展开的 NEON 同场实测择优。

## 4. 验证与交付说明

SVE 必须执行与目标机 VL 匹配的差分、保护页及 ABBA 实测；需源码级适配的 native C 按 [cpp-delegation.md](cpp-delegation.md) 委托 `cpp-kunpeng-migration` 适配后再喂 `asm2arm`，`asm2arm` 自身的编译错回该文档排查；JIT 模板错核对 `--tmpl` 与 Loader 版本，Plan 9 标签排查见 [build-error-quickfix.md](../../sourcecode-build-verify/references/build-error-quickfix.md)。

- 静态链接产物必须做零偏移分支与未解析标签的静态检查：内部调用在 SL 文本中可能编码为零偏移自跳转，`adrp` 写成标签形式需后处理重编码且可能保留。编译通过与 `.abi0` 校验不能证明调用目标正确，必须跑覆盖内部调用路径的差分与实测。
- 严禁手改生成物修复上述问题，必须在 `asm2arm_tool` 或 `asm2arm_build.py` 侧修复，否则重新生成会退回坏产物。

实际接入 Native / `asm2arm_tool` 产物时，最终摘要须保留 `state_manager.py render` 写入的说明：
「Native迁移优化仅支持鲲鹏平台运行。此说明仅针对本次新增或更新的 arm64 Native 优化路径，原有 x86 分支保持原来的运行支持范围。」
