# Ghidra 反编译链路：汇编 → 机器码 → 伪 C → 真 C

> 适用场景：走 `ghidra-decompile` 路线，需要弄清 `amd64_ghidra_decompile.py` 每一步做了什么、产物落在哪、失败时读哪个文件时读取。命令与四项修复见 [c-source-generation.md](c-source-generation.md) 第 4 节。

Ghidra 反编译的是**机器码**，不读 `.s` 文本。链路分三段，每段都有独立产物，任意一段断了都要按本文件定位。

## 1. amd64 Plan 9 汇编 → 机器码（ELF）

`build_amd64_elf()`（`scripts/amd64_ghidra_decompile.py`）在 `$WORK_DIR/build/ghidra/<slug>/pkg_amd64.test` 产出 linux/amd64 ELF，按顺序尝试三种链接方式，都用 `GOOS=linux GOARCH=amd64 CGO_ENABLED=0` 与 `-gcflags=all=-N -l`（关优化与内联，保留原始指令形态）：

| 尝试 | 命令 | 用途 |
| :--- | :--- | :--- |
| 1 | `go test -c -vet=off -o <elf> <pkg>` | 包里已有测试时直接得到测试二进制 |
| 2 | 临时写入 `zz_ghidra_link_probe_test.go` 后再 `go test -c` | 用 `[]interface{}{...}` 引用目标符号，逼链接器保留它们；跑完删除该文件 |
| 3 | 临时模块 `ghidra_stub` + `replace` 到项目，`go build` | 只对导出符号有效，不改动 `PROJECT_ROOT` |

链接后用 `go tool nm -size` 取符号表，`_match_elf_symbol()` 依次匹配 `<import path>.<Sym>.abi0`、`<import path>.<Sym>`、后缀 `.abi0`/`.Sym`。`compute_abi0_layout()` 把 Go 签名展开成 ABI0 栈槽：每个参数记 `fp_offset` 与 `stack_offset = 8 + fp_offset`（切片展开为 ptr/len/cap，string 展开为 ptr/len）。

产物：ELF + 符号表 + `spec.json`（`package`、`pkg_import`、`elf_path`、`structs`、`functions[]`，每个函数带 `elf_symbol`、`elf_addr`、`abi0_params`、`abi0_returns`）。`--prepare-spec-only` 只走到这里，不跑 Ghidra。

## 2. 机器码 → 伪 C

```bash
analyzeHeadless <proj_dir> kp_plan9 -import <elf> -overwrite \
  -scriptPath scripts/ghidra -postScript ExportPlan9Decomp.java <spec.json> <out.json> -deleteProject
```

`ExportPlan9Decomp.java` 在自动分析完成后执行：

1. `registerStructs()` 把 `spec.json` 里的 Go 结构体按 `size`/`fields` 注册进 `DataTypeManager`。
2. `DecompInterface.openProgram(currentProgram)` 拉起原生 `decompile` 进程（`Ghidra/Features/Decompiler/os/<平台>/decompile`）。
3. `resolveFunctionAddress()` 先用 `elf_addr`，再按 `elf_symbol`、`symbol`、去 `·` 后的名字查符号表。
4. `applyAbi0Signature()` 用 `VariableStorage(stackSpace + stack_offset)` 与 `FunctionUpdateType.CUSTOM_STORAGE` 把 ABI0 栈槽写成真实参数，Ghidra 才能按 Go 的栈传参约定还原签名。
5. `decompileFunction(func, 60, monitor)` 取 `getC()`，用 `ARTIFACT_RE` 扫出 `unaff_*`/`in_*`/`extraout_*`/`BADSPACEBASE`/`CONCAT`/`ZEXT`/`_mm*` 等伪影，写入 `out.json`。

Python 侧 `_render_raw_c()` 再把 `out.json` 渲染成 `$WORK_DIR/build/csrc/<slug>_ghidra_raw.c`：文件头写明禁止直接当 ARM64 编译，每个符号带 `ABI0 Slots` 注释与 `MODEL_REPAIR_CHECKLIST`（伪影清单、GC 指针写回、整数宽度、外部 `BL` 调用）。

## 3. 伪 C → 真 C

伪 C 只是起点，必须由模型改写后才能进 `asm2arm_build.py`：

| 步骤 | 动作 |
| :--- | :--- |
| 绑定变量 | 消除 `unaff_*`/`in_*`/`extraout_*`/`BADSPACEBASE`，对照 `ABI0 Slots` 注释绑定真实参数与返回值 |
| 校宽度 | 对照 `*_briefs.md` 与 `go_layout_probe.py` 偏移宏核对指针类型和 32/64 位宽度，消除 `CONCAT`/`SUB`/`ZEXT` 拼拆与截断 |
| 换指令 | 把 `_mm*`/`pshuf`/`pmovmskb`/`pclmul` 换成 `building-blocks/*.h` 的 NEON/SVE 逻辑；SVE 候选必须传目标机真实 `--vl` |
| 回迁指针 | 含 `GC SAFETY ALERT` 时把指针写回迁回 Go 宿主，清除外部函数调用，访存严格落在 `PROT_NONE` 保护页内 |

改完先跑 `asm2arm_build.py c-selftest`（C-vs-C 差分 + 保护页检查），通过后再 `asm2arm_build.py build --mode SL`。

## 4. 在哪台机器上跑

`analyzeHeadless` 是 Java，ARM64 能启动；反编译由原生 `decompile` 完成，公开包只有 `linux_x86_64`，因此：

| 主机 | `decompiler.status` | 做法 |
| :--- | :--- | :--- |
| x86_64 | `native` | 直接跑 |
| aarch64 + `qemu-x86_64` + binfmt_misc 已注册 | `emulated` | 直接跑，反编译变慢 |
| aarch64，无仿真 | `foreign` | 在 x86_64 主机跑本脚本，把 `<slug>_ghidra_raw.c` 与 `spec.json` 拷回 `$WORK_DIR`；或确认跳过改手写 C |

`host_tool_discovery.py` 与 `preflight.json` 的 `host.tools.ghidra_decompiler` 会给出上面三种状态之一。

## 5. 超时与失败定位

`--timeout` 默认 300 秒，覆盖 `analyzeHeadless` 全量自动分析加 postScript。导入的是整个 Go 测试二进制（含 runtime 与 testing），体积大时容易超时：先看 `$WORK_DIR/build/ghidra/<slug>/ghidra_headless.log`，确认是分析慢还是原生反编译器起不来，再决定调大 `--timeout` 还是换机器。

| 现象 | 定位 |
| :--- | :--- |
| 退出码 2 + `tool_missing` | 环境未就绪，按 `missing` 列表处理，脚本不会留下编译产物 |
| 退出码 1 + `Ghidra headless timed out after Ns` | 调大 `--timeout`，或改用 `--prepare-spec-only` 先确认 ELF 与 `spec.json` 正确 |
| 退出码 1 + `Ghidra headless failed` | 读 `ghidra_headless.log` 尾部；原生 `decompile` 起不来时这里会有 exec 失败记录 |
| `decompile_report.json` 里 `decompile_ok: false` | 单函数反编译失败，看该函数的 `error` 与 `warnings`，按手写路线处理 |

正例：先 `--prepare-spec-only` 确认符号与 ABI0 槽位正确，再跑完整流程。
反例：把 `<slug>_ghidra_raw.c` 直接送 `asm2arm_build.py`，伪影与 x86 伪调用会一路带到生成的 `.s`。
