# 初版 C 源码获取与反编译指南（按需读取）

> 适用场景：`*_briefs.md` 完成生成，需要为非 `standard-kernel` 目标确定或产出 `$WORK_DIR/build/csrc/` 下的初版 C 源码时读取。

## 1. 五路分流规则（按 `brief.py` 输出优先级）

所有生成的临时与初版 C 文件统一落在 `$WORK_DIR/build/csrc/`，不得写入 Go 包目录：

| `c_seed_route` | 触发条件 | 获取方式 | 后续处理 |
|---|---|---|---|
| `standard-kernel` | `fast_path == true` | 复用 `standard-kernels/` 预置 `.c` | 直接 `asm2arm_build.py --mode SL` |
| `upstream-c` | `upstream_c_source` 命中同仓生成源 | 按第 3 节清洗或转写命中的 `.c` | `portable-c` 直译；`x86-intrinsic-c` 改 NEON/SVE |
| `short-scalar-plan9` | `<= 45` 条指令（由 `brief.py` 判定）且无循环/SIMD/CRC32/AES | 跳过 C 中间层 | 参照 `abi-examples/` 手写短 ARM64 `.s` |
| `go2c` | 有纯 Go 回退、非语义分叉且无 GC 写回 | 按第 2 节跑 `go2c.py classify/emit` | 产出 Tier 0 标量基线后再优化 NEON/SVE |
| `ghidra-decompile` | 无纯 Go 回退、`safe/unsafe` 分叉或含 GC 写回 | 按第 4 节跑 `amd64_ghidra_decompile.py` | 模型修复缺口与位宽后再做 ARM64 优化 |

## 2. `go2c` 适用分级与命令

`go2c` 只处理纯计算的受限 Go 子集，输出仅供快速对齐语义的 Tier 0 标量基线，不可跳过 NEON/SVE 优化：

| 判定 (`verdict`) | 适用场景 | 处置动作 |
|---|---|---|
| `eligible` | 纯计算函数，仅用切片、标量、指针、`encoding/binary`、`math/bits`、`unsafe`、包内小 helper 或无指针写的探测结构体 | `go2c.py emit` 生成 `*_go2c_scalar.c`，再基于它做 NEON/SVE 优化 |
| `needs-wrapper` | 传值结构体、超 15 个 ABI0 参数槽、超 2 个返回值，或 GPR 与 FPR 混排双返回值 | 在 Go 宿主层拆为指针/出参包装，或直接转 `ghidra-decompile` |
| `fallback-to-asm` | 含 `make`/`append`/`map`/`chan`/闭包/`interface`/GC 指针写回、`avo` 生成器、Native Loader、`hw-probe` 或语义分叉 | 严禁强行生成 C；按 `recommended_route` 转生成器、手写短 `.s` 或 Ghidra |

```bash
python3 -B "$SKILL_DIR/scripts/go2c.py" classify \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
  --func "$SYMBOL" --briefs "$WORK_DIR/reports/${TARGET_SLUG}_briefs.json"
python3 -B "$SKILL_DIR/scripts/go2c.py" emit \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
  --func "$SYMBOL" --briefs "$WORK_DIR/reports/${TARGET_SLUG}_briefs.json" --auto-probe --verify-asm2arm \
  --preflight "$WORK_DIR/reports/preflight.json"
```

正例（Good）：先用 `go2c.py emit --auto-probe` 产出已过差分基准的 `scalar` C，再接入 `building-blocks/*.h` 编译 NEON/SVE 候选。
反例（Bad）：把 `avo` 生成器源码、Native Loader 机器码 Go 文件或含 `GC_POINTER_WRITE` 的函数送去转 C，或拿未做向量化的 `go2c` 标量版直接交付。

## 3. 上游 C 生成源复用

`upstream_c_sniff.py` 命中同仓生成源时，复制一份到 `$WORK_DIR/build/csrc/` 再改造，不修改原文件：
- `portable-c`：去除 `//go:build ignore` 与外部 libc 依赖，核对 ABI0 原型后送 `asm2arm_build.py --mode SL`。
- `x86-intrinsic-c` / `inline-asm-c`：剥离 `<immintrin.h>` 与 `_mm*`，按 `building-blocks/*.h` 与 `arm64-performance-patterns.md` 改写为 NEON/SVE 与 27-GPR 实现。

## 4. 方案 B：`JDK + Ghidra Headless` 反编译与模型修复

```bash
python3 -B "$SKILL_DIR/scripts/amd64_ghidra_decompile.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
  --symbol "$SYMBOL" \
  --briefs "$WORK_DIR/reports/${TARGET_SLUG}_briefs.json" \
  [--layout-json "$WORK_DIR/build/csrc/${TARGET_SLUG}_layout.json"]
```

必须显式传 `--symbol`：只传 `--briefs` 时脚本只挑 `c_seed_route == ghidra-decompile` 的条目，从 `go2c` 转过来的目标是 `go2c` 标签，会返回 `no_target_symbols`（退出码 0）。读返回里的 `available_symbols`，挑出符号后带 `--symbol` 重跑。

脚本先查环境再编译 amd64 ELF：缺工具时直接返回 `status: "tool_missing"`（退出码 2），不留无用编译产物；所有返回都带 `env_ready`。JDK 下限取自 Ghidra 包内 `application.properties`，原生反编译器还须能在本机执行（`decompiler.status`）：公开包没有 `linux_arm_64` 反编译器，aarch64 上需 `qemu-x86_64` + `binfmt_misc`，否则按降级规则手写 C。版本、资产与校验和见 [ghidra-tiancheng-install.md](../../../environment-prepare/references/ghidra-tiancheng-install.md)。

脚本交叉编译 Linux/amd64 ELF、注入 ABI0 栈槽与结构体偏移，把带 `MODEL_REPAIR_CHECKLIST` 的原始伪 C 写到 `$WORK_DIR/build/csrc/<slug>_ghidra_raw.c`。改造为可执行 ARM64 C 前必须完成四项修复：
1. 消除 `unaff_*`、`in_*`、`extraout_*` 与 `BADSPACEBASE` 伪变量，对照 `ABI0 Slots` 注释绑定真实参数和返回值。
2. 对照 `*_briefs.md` 与 `go_layout_probe.py` 偏移宏校验指针类型与 32/64 位宽度，消除 `CONCAT`/`SUB`/`ZEXT` 拼拆与截断风险。
3. 把 `_mm*`/`pshuf`/`pmovmskb`/`pclmul` 等反编译伪调用替换为 `building-blocks/*.h` 对应的 NEON/SVE 逻辑；生成 SVE 候选前确保传入目标机真实 `--vl`。
4. 若函数含 `GC SAFETY ALERT`，将指针写回迁回 Go 宿主，清除外部函数调用并确保所有访存严格落在 `PROT_NONE` 保护页边界内。

异常降级：返回 `tool_missing`（退出码 2）时立即基于 `*_briefs.md`、`asm_graph` 与 `building-blocks/*.h` 手写 C 后送 `asm2arm_build.py --mode SL`，严禁编造或阻塞流程；阶段 3 已确认跳过 `env_ghidra` 时直接走这条路线。

## 5. 可选：天秤向量化建议

C 种子落盘后可运行 `tiancheng_vectorize.py` 取 NEON/SVE 向量化候选；有建议时必须基于候选继续编译、验证与调优，无建议或候选落选时回到手写路线。命令与降级规则见 [tiancheng-vectorization.md](tiancheng-vectorization.md)。
