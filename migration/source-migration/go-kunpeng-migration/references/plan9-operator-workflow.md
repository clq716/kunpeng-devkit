# Plan 9 汇编迁移与向量优化工作流

`avo` 与 Sonic Native 分别按 [avo-generation.md](../source-migration-scan/references/avo-generation.md) 和 [native-loader-migration.md](../source-migration-scan/references/native-loader-migration.md) 处理。

## 0. 包级并行与三级预算

- 强制 ARM64 汇编改造：除静态 `hw-probe` 外，所有 `amd64` `.s` 必须交付 `*_arm64.s`，严禁标为 `pure-go-verified` / `na`。
- 无基准补充：先在独立 worktree 运行 `go_verify_gate.py render-bench` 生成 `16B..256KB` 微基准。
- 按包并行：待迁目标 `>= 2` 时，主控通过 `next-batch --max-parallel 4` + `wt-add` 认领包组，同包共享 1 次完整门禁（`--reuse-receipt`），测速加锁 `bench.lock`，严禁生成 `CONTINUATION_NOTES.md`。
- 三级预算：`fast_path=true` 限时 `10m`；`≤ 1000` 行首轮 screen 胜出（`geomean ≤ 0.95`）即定稿，限时 `20m`；`> 1000` 行最多 `2` 轮（限时 `40m`），首轮胜出即停。

## 1. 资产目录（按需选用）

资产根目录 `$SKILL_DIR/assets/plan9-arm64/`（总览见 [operator-libraries.md](../source-migration-scan/references/plan9/operator-libraries.md)）：
- `templates/`：10 套参数化骨架，按 `briefs.json` 的 `matched_templates` 套用；
- `standard-kernels/`：13 个零宿主原语（34 档，含 CRC32C 3 路、双字节查找、小写/过滤、端序反转）；
- `building-blocks/`：`codec_ops.h`、`simd_scan_ops.h`、`bitbuf_ops.h`、`match_ops.h`、`hash_ops.h`、`flush-icache.s.tmpl`；
- `playbooks/` 与 `contracts/contracts.json`：8 篇手册与 44 份契约（按形态仅读 1 篇）。

## 2. Step 1：CPG 摘要与结构偏移探测

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO" --tag "$TARGET_SLUG"
python3 -B "$S/plan9-cfg/brief.py" --cpg "$WORK_DIR/cpg/$TARGET_SLUG/cpg.json" \
  --project-root "$PROJECT_ROOT" --output-json "$WORK_DIR/reports/${TARGET_SLUG}_briefs.json" \
  --output-md "$WORK_DIR/reports/${TARGET_SLUG}_briefs.md"
```

* 核对 `Distinct Primary Families` 与 `simd_profile`：按 `matched_templates` 与 `refactor_strategy` 套用 SIMD 骨架，并保留 `safe`/`unsafe` 独立边界（仅合并 `_bmi2` 等分身）。
* 多目标并行必须传 `run.py --tag <slug>`；涉及宿主偏移先跑 `go_layout_probe.py inspect`，含 `GC SAFETY ALERT` 时回迁 Go 层。

## 3. Step 2 & 3：Clang `c2plan9.py` 生成与健康检查

| 内核特征（来自 `brief.md`） | 目标候选档位 | 关键规则 |
| :--- | :--- | :--- |
| 数据并行 / 扫描拷贝 / 数值归约 | `scalar` + `neon` + `sve` (VLA) | 无 SVE 时省去；VLA 严禁硬编码向量宽度 |
| 串行位流状态机（Huffman/FSE） | `scalar` + `neon`（禁 SVE） | `NOSPLIT <= 128B`，使用 64-bit `kp_bitbuf_refill_tail64` |
| 硬件原语（CRC32 / AES / SHA） | `scalar+hw-ext` | 独立探测 `HWCAP`，多流交织降延迟 |
| `≤ 60` 行无循环短存根 | 精简手写 Plan 9 或 `c2plan9` | 除 `hw-probe` 外均须交付并验证 `*_arm64.s` |

- 编译参数与自动降级：`c2plan9.py` 默认 `--opt-level auto`、`--mtune auto`（`-mtune=tsv110`）与 `--align-loops 64`（`PCALIGN $64`）；遇 `CODE_BLOAT`、`REG_SPILL` 或 `HOT_LOOP_SPILL` 时自动对比 `-O2`/`-Os`。
- 关键告警处理：
  - `NARROW_CAST`：对照 amd64 源宽度（`MOVL` 对应 `uint32_t`），严禁截断游标。
  - `HOT_LOOP_CALL` / `HOT_LOOP_SPILL`：优先内联热点助手或缩减热状态变量，未消除需记入 `entry --note`。
  - `FAKE_SIMD_TIER` / `VECTORIZATION_MISSED`：按 Clang remark 补 `__restrict__`、分阶段批处理解耦或显式 Intrinsics；若实测标量更优则在 `entry --note` 记录依据。
- 候选实测与去重：拷贝/扫描/归约主体必须实测 NEON（及 SVE），仅实测劣于标量才交付标量档；`c2plan9.py --batch` 去重共用 `static` 慢路径助手，保留互异 `safe`/`unsafe` 入口。
- 正例（Good）：主循环 64B 对齐，保持 `NOSPLIT, $0-N`，仅冷路径保留 `noinline`。
- 反例（Bad）：放大栈帧为 `$128-N`，编译同指纹分身，或在热循环内调用 `noinline` 拷贝助手。

## 4. Step 4：先快筛再全量验证

1. 正确性快速检查：
   - 运行差分对比 + `go_verify_gate.py render-guard` +（仅 SVE）并发压测；输入必须来自纯 Go 基线或冻结语料。
   - 默认差分清单须覆盖 `16B..256KB` 且至少含 1 个 `>= 1MiB` 用例（固定尺寸原语如哈希摘要可传 `--diff-mode fixed-size`）。
   - 执行单包快检：`go_verify_gate.py pkg --stage fast --project-root "$WORKER_TREE" --work-dir "$WORK_DIR" --pkg "$PKG_REL" --asm-file "$ASM_ARM64_REL" --go "$PROJECT_GO" --out "$FAST_JSON"`。
2. ABBA 快速筛选：
   - 运行 `plan9_verify_entries.py run --mode screen --rounds-adaptive --lock-file "$WORK_DIR/build/bench.lock"`（默认按尺寸与变体分层抽取 `--max-workloads 16`，需要全量传 `--max-workloads 0`）。
   - 若增益 `< 10%` 或未胜出，在预算内优先用 5 步调整：热字段进局部标量、64-bit `tail64` 续装、`ctz` 移出循环、`--opt-level O2/Os`、单流 4/8B 打包写回。
3. 完整验证与登记：
   - 同包全部 `.s` 胜出后统一跑 1 次 `go_verify_gate.py pkg --stage full`（带 `--diff-manifest` 或 `--diff-mode fixed-size`）。
   - 同包后续 `.s` 传入 `--reuse-receipt`（脚本校验同包归属与文件修改时间，过期或未覆盖时自动重跑）。
   - 跑 `plan9_verify_entries.py run --mode final --rounds-adaptive --gomaxprocs 1 --lock-file "$WORK_DIR/build/bench.lock"`（默认上限 `32` 负载，可选 `--perf-stat`）。
   - `< 128B` 退化 `> 3%` 时补 `cutoff` 并传 `--cutoff-applied`。
   - 分别执行 `state_manager.py entry` 登记；提交全仓门禁前清除 `*_probe_test.go`、`*_debug_*_test.go`、`*_tier_bench_test.go`。
