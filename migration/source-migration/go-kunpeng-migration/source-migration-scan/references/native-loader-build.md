# Sonic Native JIT / SL：编译调用与验证交付

> 入口与强制约束见 [native-loader-migration.md](native-loader-migration.md)；阶段 1–3 与工具链准备见 [native-loader-prepare.md](native-loader-prepare.md)。

## 3. 编译与调用 `asm2arm_tool`（共用 SL 与 JIT）

由 `asm2arm_build.py build` 按 `--tier` 组合定制 Clang 与 `asm2arm_tool` 参数：
- 基础参数：`--target=aarch64-linux-gnu -g0 -fverbose-asm -fstack-usage -fsigned-char -Wa,--no-size-directive -fno-ident -fno-jump-tables -ffixed-x28 -ffixed-x9 -mllvm=--go-frame -mno-red-zone -fno-stack-protector -nostdlib -O3 -fno-asynchronous-unwind-tables -fno-builtin -fno-exceptions`；
- `scalar`/`neon`：追加 `-mllvm=--enable-shrink-wrap=0`（`scalar` 禁向量化，`neon` 用 `-march=armv8-a+simd`）；
- `sve`：使用配套 SVE 源码与 `-march=armv8-a+sve`，去掉 `-mllvm=--enable-shrink-wrap=0`，追加 `-mllvm -disable-constant-hoisting -fno-addrsig -no-integrated-as`，并在 `asm2arm_tool` 强制传 `--features=+sve --vl=<vl_bytes>`。

| 场景 | `--mode` 参数 | 输出产物 | 接入要点 |
|---|---|---|---|
| Native SL | `--mode SL --go-sig ...` 或 `--goproto <file>` | `*_arm64.s`、`*_subr_arm64.go` | 自动补齐 Go 1.16+ 双构建标签；`--go` 调 `go tool asm` 核验；ABI 规则见 [go-runtime-abi.md](plan9/go-runtime-abi.md) 与 [go116-word-encoding.md](plan9/go116-word-encoding.md) |
| Native JIT | `--mode JIT --tmpl <模板>` | `input.go`、`input_subr.go`、`input_text_arm64.go` | 模板须含独占一行 `package {{PACKAGE}}`；产物符号取自输入文件名，文件名须与入口 C 函数同名 |

`--mode` 省略时取阶段 3 确认的 `dep_sonic_native_mode`，`per_entry` 下必须显式传入。与确认结果不一致时 `build` 以 `MODE_MISMATCH` 拒绝，尚未确认时以 `MODE_UNCONFIRMED` 拒绝。

被拒绝时请用户确认该项，不得换一种模式试跑，也不得去掉 `--work-dir` 绕开校验。下面两个示例按确认的模式二选一，先 SL 后 JIT。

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

```bash
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" build \
  --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" \
  --mode JIT --tier neon --input "$WORK_DIR/build/csrc/kernel.c" \
  --tmpl "$PROJECT_ROOT/$PKG_REL/native_arm64.tmpl" --package "$PKG_NAME" \
  --output-dir "$WORK_DIR/build/asm2arm/$PKG_SLUG/jit" --go "$PROJECT_GO"
```

登记（本机与目标机 VL 为 16 字节时，先与充分展开的 NEON 同场实测择优）：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" sonic-entry \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --pkg "$PKG_NAME" --symbol Kernel --mode SL --status done \
  --output-file "$PKG_REL/kernel_sve_arm64.s" \
  --output-file "$PKG_REL/kernel_sve_subr_arm64.go" \
  --c-source "$WORK_DIR/build/csrc/kernel_sve.c" \
  --tier sve --vl-bytes "$SVE_VL_BYTES" \
  --dual-tags-ok --zero-branch-checked --note "<差分与实测摘要>"
```

- SL：`--mode SL --dual-tags-ok --zero-branch-checked`，`--output-file` 至少 1 个 `.s`，须带 `asm2arm_tool` 生成头与 Go 1.16+ 双构建标签；`gate` 另核对 `zero_branch_checked` 记录。
- JIT：`--mode JIT --loader-switched`，`--output-file` 至少 1 个 `.go`，头部须含 `asm2arm_tool` 或 `Code generated`，不要求 `.s` 或 `TEXT` 符号。
- `--mode` 须与阶段 3 确认的 `dep_sonic_native_mode` 一致（`per_entry` 除外），否则登记被拒，`gate` 对已完成项重查。
- `--status done` 逐项校验：产物在 `PROJECT_ROOT` 内存在；`--tier sve` 的 `--vl-bytes` 须在 16 至 256 之间且为 16 的倍数（`gate` 另核对与预检 `host.capabilities.sve_vl_bytes` 一致）；存在需适配 native C 且阶段 3 选 `dep_native_c_delegation=delegate` 时，`delegations` 里必须有 `sonic_native_c_adapt` 的 applied 或 verified 记录。
- `--status pending|in_progress|done|skipped` 按 `包:符号` 幂等更新 `sonic_native_targets`；`pending` 与 `in_progress` 会被 `gate` 拦截。

## 4. 验证与交付说明

SVE 必须执行与目标机 VL 匹配的差分、保护页及 ABBA 实测；需源码级适配的 native C 按 [cpp-delegation.md](cpp-delegation.md) 委托 `cpp-kunpeng-migration` 适配后再喂 `asm2arm`，`asm2arm` 自身的编译错回该文档排查；JIT 模板错核对 `--tmpl` 与 Loader 版本，Plan 9 标签排查见 [build-error-quickfix.md](../../sourcecode-build-verify/references/build-error-quickfix.md)。

- 静态链接产物必须做零偏移分支与未解析标签的静态检查：内部调用在 SL 文本中可能编码为零偏移自跳转，`adrp` 写成标签形式需后处理重编码且可能保留。编译通过与 `.abi0` 校验不能证明调用目标正确，必须跑覆盖内部调用路径的差分与实测。
- 严禁手改生成物修复上述问题，必须在 `asm2arm_tool` 或 `asm2arm_build.py` 侧修复，否则重新生成会退回坏产物。

实际接入 Native / `asm2arm_tool` 产物时，最终摘要须保留 `state_manager.py render` 写入的说明：
「Native迁移优化仅支持鲲鹏平台运行。此说明仅针对本次新增或更新的 arm64 Native 优化路径，原有 x86 分支保持原来的运行支持范围。」
