# Plan 9 汇编迁移与向量优化工作流

`avo` 见 [avo-generation.md](../avo-generation.md)；定制 LLVM19 + `asm2arm_tool` 与 VL 探测见 [native-loader-migration.md](../native-loader-migration.md)。

## 0. 按包串行与预算

- 强制 ARM64 改造：除静态 `hw-probe` 外，所有 `amd64` `.s` 必须交付 `*_arm64.s`，严禁标为 `pure-go-fallback`、`pure-go-verified` 或 `na`。
- 无基准补充：先跑 `go_verify_gate.py render-bench --preflight "$WORK_DIR/reports/preflight.json"` 生成 `16B..256KB`（含 VL 长度）微基准。
- 按包串行：单 Agent 用 `next-batch --max-parallel 1` 串行推进（禁派子 Agent）。同包共享 1 次 `--stage full`（`--reuse-receipt`），完成后立即 `entry` 并提交检查点；禁生成 `CONTINUATION_NOTES.md`。
- 预算：`fast_path=true` `10m`；`<=1000` 行首轮胜出（`geomean<=0.95`）定稿，限 `20m`；`>1000` 行最多 2 轮（限 `40m`）。

## 1. 资产目录（`$SKILL_DIR/assets/plan9-arm64/`）

索引见 [operator-libraries.md](operator-libraries.md)：`templates/`、`standard-kernels/`、`abi-examples/`、`building-blocks/`、`playbooks/` 与 `contracts/contracts.json`。

## 2. 提取 CPG、机器 VL 与偏移

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/asm2arm_build.py" check-env --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO" --tag "$TARGET_SLUG"
python3 -B "$S/plan9-cfg/brief.py" --cpg "$WORK_DIR/cpg/$TARGET_SLUG/cpg.json" \
  --project-root "$PROJECT_ROOT" --output-json "$WORK_DIR/reports/${TARGET_SLUG}_briefs.json" \
  --output-md "$WORK_DIR/reports/${TARGET_SLUG}_briefs.md"
```

- 先核对 `preflight.json` 中的 `sve_vl_bytes` 与 `asm2arm_tool` 状态；只读 `*_briefs.md`（不整份读大 `.s` 或 `cpg.json`）。
- `prepare.py` 未传 `--build-go` 时按「登记表 `go_cpg`/`go`/`go_extra` → `preflight.json` → `PATH`」选 Go，并要求 `>= 1.23`；`PATH` 上的 Go 版本不够时不必改 `PATH`，登记或显式传 `--build-go` 即可。返回 JSON 的 `go_source` 说明实际用了哪一份。
- 保留 `safe`/`unsafe` 独立边界；非标准核按 [c-source-generation.md](c-source-generation.md) 产出初版 C 到 `$WORK_DIR/build/csrc/`。
- C 种子落盘后可用 `tiancheng_vectorize.py` 取向量化候选并基于候选继续优化，见 [tiancheng-vectorization.md](tiancheng-vectorization.md)。
- 涉及宿主偏移先跑 `go_layout_probe.py inspect`，含 `GC SAFETY ALERT` 时回迁 Go 层；禁止裸写大块循环拷贝触发 `BL memcpy`，一律 `#include "mem_ops.h"`（`kp_memcpy_inline`/`kp_memset_inline`）。
- 向量候选优先先跑 `asm2arm_build.py c-selftest`（C 级差分 + `PROT_NONE` 保护页预检），通过后再转 Plan 9 `.s`。

## 3. 使用 `asm2arm_build.py` 生成与诊断

| 内核特征 | 目标档位 | 关键规则 |
| :--- | :--- | :--- |
| 数据并行 / 扫描拷贝 / 归约 | `scalar` + `neon` + `sve` (`--vl`) | 必传 `--preflight`/`--vl` 注入真实 `--vl=<bytes>`；无 SVE 时省去 |
| 串行位流状态机 | `scalar` + `neon`（禁 SVE） | 热字段进局部标量，使用 64-bit `kp_bitbuf_refill_tail64` |
| 硬件原语（CRC32 / AES / SHA） | `scalar` + `neon` (`+crc`/`+crypto`) | 独立探测 `HWCAP`，多流交织 |
| `<=60` 行无循环短存根 | 精简手写 Plan 9 或 `asm2arm_build` | 除 `hw-probe` 外均须交付并验证 `*_arm64.s` |

```bash
python3 -B "$S/asm2arm_build.py" build --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" \
  --mode SL --tier neon --input "$C_SRC" --go-sig "$GO_SIG" --package "$PKG_NAME" \
  -I "$SKILL_DIR/assets/plan9-arm64/building-blocks" -I "$SKILL_DIR/assets/plan9-arm64/templates" \
  --output-dir "$WORK_DIR/build/asm2arm/$PKG_SLUG/neon" \
  --out-s "$PROJECT_ROOT/$PKG_REL/${SYMBOL}_neon_arm64.s" --out-go "$PROJECT_ROOT/$PKG_REL/${SYMBOL}_neon_subr_arm64.go" --go "$PROJECT_GO"
```

- 自动对齐导出 C 符号名与 `.s` stem，并补齐 Go 1.16+ 双标签；根据 `stack_usage` 与 `-Rpass` 诊断修循环，仅实测劣于标量时才交付标量档。
- `$GO_SIG` 写公开 Go 签名（如 `func Sum(p []byte) int64`），脚本导出 `__<c函数名>` 内核声明与包装函数并逐行核对跳板；`*_subr_arm64.go` 必须与 `*_arm64.s` 一起入包，同一入口的多个档位不能同包共存。签名规则与 `GOASM_COMPAT_REJECTED` 等核对字段见 [sl-go-binding.md](sl-go-binding.md)。
- 正例：预先通过 `--preflight` 或 `--vl` 注入机器实测 VL，保持构建与栈元数据不被手改。
- 反例：硬编码 `32` 字节 VL，手改生成的机器码/`Pcsp`，或未经实测跳过 NEON/SVE。

## 4. 快筛、调优与全量验证

1. 正确性检查：`render-diff`（写入 `KP_DIFF_MANIFEST`）、`render-guard --preflight ...`（测 `VL±1`、`2VL±1`、`3VL` 与页边界），然后跑单包快筛 `go_verify_gate.py pkg --stage fast ... --out "$FAST_JSON"`（禁覆盖默认回执 `build/verify/pkg_<包名>_gate.json`）。
2. ABBA 快筛与晋级验证：`plan9_verify_entries.py scaffold` 建树于 `$WORK_DIR/build/verify/abba/$PKG_SLUG/`；先跑 `run --mode screen --rounds-adaptive --test-cache "$WORK_DIR/build/test_cache.json"`（默认 `50ms`、6 个分层负载）初筛，落选读 `feedback` 改 C 重生（最多 2 轮）。
3. 完整验证与登记：全胜出后清理临时测试，合跑 1 次 `pkg --stage full` 与 `run --mode final --from-screen "$SCREEN_RESULTS" --test-cache "$WORK_DIR/build/test_cache.json"`（仅对胜出档位做 1v1 确认；`<128B` 退化 `>3%` 补 `cutoff` 并传 `--cutoff-applied`）；全仓完成后 `merge` 到 `build/verify/abba/<mode>/results.json`。
4. 逐入口 `state_manager.py entry --route asm2arm --asm2arm-generated --gate-receipt ... --abba-receipt ... --selected-isa <tier>` 并提交包检查点。
