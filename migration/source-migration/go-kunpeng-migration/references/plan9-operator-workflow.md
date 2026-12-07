# Plan 9 汇编迁移与向量优化工作流

`avo` 与 Sonic Native 路线见 [avo-generation.md](../source-migration-scan/references/avo-generation.md) 与 [native-loader-migration.md](../source-migration-scan/references/native-loader-migration.md)。

## 0. 单 Agent 按包串行与三级预算

- 强制 ARM64 汇编改造：除静态 `hw-probe` 外，所有 `amd64` `.s` 必须交付 `*_arm64.s`，严禁标为 `pure-go-verified` / `na`。
- 无基准补充：先在 `$PROJECT_ROOT` 运行 `go_verify_gate.py render-bench --preflight "$WORK_DIR/reports/preflight.json"` 生成 `16B..256KB`（含 VL 派生长度）微基准。
- 按包串行：单 Agent 在 `$PROJECT_ROOT` 内用 `next-batch --max-parallel 1` 逐包串行推进（禁子 Agent/worktree）；同包共享 1 次完整门禁（`--reuse-receipt`），每包完成即 `entry` 落盘并提交本地检查点，严禁生成 `CONTINUATION_NOTES.md`。
- 三级预算：`fast_path=true` 限时 `10m`；`≤ 1000` 行首轮 screen 胜出（`geomean ≤ 0.95`）即定稿，限时 `20m`；`> 1000` 行最多 `2` 轮（限时 `40m`），首轮胜出即停。

## 1. 资产目录（按需选用）

资产根目录 `$SKILL_DIR/assets/plan9-arm64/`（索引见 [operator-libraries.md](../source-migration-scan/references/plan9/operator-libraries.md)）：
- `templates/`（17 套骨架）、`standard-kernels/`（19 内核 / 52 档）与 `abi-examples/`（6 套样板）；
- `building-blocks/`（8 文件）、`playbooks/`（9 篇）与 `contracts/contracts.json`（48 份）。

## 2. Step 1：CPG 摘要与结构偏移探测

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"  # 进入阶段 4 按包迁移时执行 1 次
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO" --tag "$TARGET_SLUG"
python3 -B "$S/plan9-cfg/brief.py" --cpg "$WORK_DIR/cpg/$TARGET_SLUG/cpg.json" \
  --project-root "$PROJECT_ROOT" --output-json "$WORK_DIR/reports/${TARGET_SLUG}_briefs.json" \
  --output-md "$WORK_DIR/reports/${TARGET_SLUG}_briefs.md"
```

* 先读 `*_briefs.md`（不整份读大 `.s` 或 `cpg.json`），核对 `Distinct Primary Families`、`simd_profile`、`matched_templates` 与 `refactor_strategy`；
  直接读取 `$SKILL_DIR/assets/plan9-arm64/` 对应 `templates/`、`building-blocks/`、`standard-kernels/` 与 `playbooks/`，保留 `safe`/`unsafe` 独立边界（仅合并 `_bmi2` 等分身）。
* 多目标须传 `run.py --tag <slug>` 区分产物目录；涉及宿主偏移先跑 `go_layout_probe.py inspect`，含 `GC SAFETY ALERT` 时回迁 Go 层。

## 3. Step 2 & 3：Clang `c2plan9.py` 生成与健康检查

| 内核特征（来自 `brief.md`） | 目标候选档位 | 关键规则 |
| :--- | :--- | :--- |
| 数据并行 / 扫描拷贝 / 数值归约 | `scalar` + `neon` + `sve` (VLA) | 无 SVE 时省去；VLA 严禁硬编码向量宽度 |
| 串行位流状态机（Huffman/FSE） | `scalar` + `neon`（禁 SVE） | `NOSPLIT <= 128B`，使用 64-bit `kp_bitbuf_refill_tail64` |
| 硬件原语（CRC32 / AES / SHA） | `scalar+hw-ext` | 独立探测 `HWCAP`，多流交织降延迟 |
| `≤ 60` 行无循环短存根 | 精简手写 Plan 9 或 `c2plan9` | 除 `hw-probe` 外均须交付并验证 `*_arm64.s` |

- 编译与自动降级：`c2plan9.py` 默认 `--opt-level auto`、`--mtune auto`（`-mtune=tsv110`）与 `--align-loops 64`（`PCALIGN $64`）；遇 `CODE_BLOAT`/`REG_SPILL`/`HOT_LOOP_SPILL` 自动对比 `-O2`/`-Os`。
  引用内置头文件时传 `-I "$SKILL_DIR/assets/plan9-arm64/building-blocks" -I "$SKILL_DIR/assets/plan9-arm64/templates"`。
- 关键告警处理：
  - `NARROW_CAST`：对照 amd64 源宽度（`MOVL` 对应 `uint32_t`），严禁截断游标。
  - `HOT_LOOP_CALL` / `HOT_LOOP_SPILL`：优先内联热点助手或缩减热状态变量，未消除需记入 `entry --note`。
  - `FAKE_SIMD_TIER` / `VECTORIZATION_MISSED`：按 Clang remark 补 `__restrict__`、分阶段批处理解耦或显式 Intrinsics；若实测标量更优则在 `entry --note` 记录依据。
- 候选实测与去重：拷贝/扫描/归约主体必须实测 NEON（及 SVE），仅实测劣于标量才交付标量档；`c2plan9.py --batch` 去重共用 `static` 慢路径助手，保留互异 `safe`/`unsafe` 入口。
- 正例（Good）：主循环 64B 对齐，保持 `NOSPLIT, $0-N`，仅冷路径保留 `noinline`。
- 反例（Bad）：放大栈帧为 `$128-N`，编译同指纹分身，或在热循环内调用 `noinline` 拷贝助手。

## 4. Step 4：先快筛再全量验证

1. 正确性快速检查：
   - 差分用例由 `go_verify_gate.py render-diff` 按 `cases.json` 的 suite 生成行表与长度阶梯，适配器由你写：
     ```bash
     python3 -B "$S/go_verify_gate.py" render-diff --family <cases.json 里的 family> --package "$PKG_NAME" \
       --test-name "Test${SYMBOL}Diff" --preflight "$WORK_DIR/reports/preflight.json" \
       --reference <参考适配器> --actual <候选适配器> --storage-mode states|calls \
       --out "$PROJECT_ROOT/$PKG_REL/${SYMBOL}_diff_test.go"
     ```
     适配器签名 `func(length int, scenario string, seed int64) (run func() T, storage []interface{})`；无可写状态时省略 `--reference`/`--actual`/`--storage-mode`，改传 `--calls '<Go 代码块>'`。
     生成后按提示用 `KP_DIFF_MANIFEST` 跑一次，并把清单传给 `pkg --stage full`。
   - 运行差分对比、`go_verify_gate.py render-guard --preflight ...` 与（仅 SVE）并发压测；输入必须来自纯 Go 基线或冻结语料。
     `render-guard` 与 `render-bench` 传 `--preflight` 后会按主机 `sve_vl_bytes` 追加 `VL±1`、`2VL±1`、`3VL` 与页边界长度。
   - 执行单包快筛：`go_verify_gate.py pkg --stage fast --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --pkg "$PKG_REL"`，
     附带 `--asm-file "$ASM_ARM64_REL" --go "$PROJECT_GO" --out "$FAST_JSON"`。
   - `FAST_JSON` 是快筛回执路径，须避开默认回执 `build/verify/pkg_<包名>_gate.json`；默认回执只留给 `--stage full`，不传 `--out`。
2. ABBA 脚手架与快筛：
   - 生成候选树与验证清单（只读候选树放 `$WORK_DIR/build/verify/abba/$PKG_SLUG/`，不得放进 `$PROJECT_ROOT` 或 `$WORK_DIR/wt/`）：
     ```bash
     python3 -B "$S/plan9_verify_entries.py" scaffold --tree "$PROJECT_ROOT" --output "$WORK_DIR/build/verify/abba/$PKG_SLUG" \
       --candidate "$PKG_REL:$SYMBOL:arm64-scalar:scalar:$ASM_SCALAR" \
       --candidate "$PKG_REL:$SYMBOL:arm64-neon:neon:$ASM_NEON"
     ```
     `tier` 取 `scalar|neon|sve`；测试与 benchmark 自动发现，可用 `--tests` / `--benchmarks` 覆盖。
   - 快筛（`--output` 必须是新目录）：
     ```bash
     python3 -B "$S/plan9_verify_entries.py" run --spec "$WORK_DIR/build/verify/abba/$PKG_SLUG/entries.json" \
       --mode screen --rounds-adaptive --lock-file "$WORK_DIR/build/bench.lock" \
       --output "$WORK_DIR/build/verify/abba/screen/$PKG_SLUG"
     ```
   - 落选时先读 `plan9_verify_entries.py feedback --spec .../screen/$PKG_SLUG/results.json`，按比值与 `perf_stat` 在预算内调优：
     热字段进局部标量、64-bit `tail64` 续装、`ctz` 移出循环、`--opt-level O2/Os`、单流 4/8B 打包写回。
   - 最多再改 2 轮，每轮在 `$PROJECT_ROOT` 做一次本地 git commit 检查点，保留最优正确版本。
3. 完整验证与登记：
   - 同包全部 `.s` 胜出后统一跑 1 次 `go_verify_gate.py pkg --stage full`（带 `--diff-manifest` 或 `--diff-mode fixed-size|float-ulp`）；同包后续 `.s` 传 `--reuse-receipt`（包源码摘要变化时自动重跑）。
   - 加锁 final（默认上限 `32` 负载，可选 `--perf-stat`）：
     ```bash
     python3 -B "$S/plan9_verify_entries.py" run --spec "$WORK_DIR/build/verify/abba/$PKG_SLUG/entries.json" \
       --mode final --rounds-adaptive --gomaxprocs 1 --lock-file "$WORK_DIR/build/bench.lock" \
       --output "$WORK_DIR/build/verify/abba/final/$PKG_SLUG"
     ```
   - `< 128B` 退化 `> 3%` 时补 `cutoff` 并传 `--cutoff-applied`。
   - 全部包完成后合并到评测固定路径（单包也执行；每包结果文件单独传一个 `--input`，不可对单次 `--input` 展开通配符；`final` 同理）：
     `plan9_verify_entries.py merge --input .../screen/<pkg1>/results.json --input .../screen/<pkg2>/results.json --output .../screen/results.json`。
   - 逐包完成后逐入口执行 `state_manager.py entry --gate-receipt ... --abba-receipt screen=... --abba-receipt final=... --selected-isa <入选 tier>` 落盘，再做包级 git commit。
   - 阶段 5 门禁核对：入选候选非纯 Go 基线；选型理由为 `strict_win` 或 `geomean_win_with_micro_outlier`；微输入退化已用 `cutoff` 或 `--exempt-reason`；`selected_isa` 与入选 tier 一致；SIMD 核交标量档须有实测依据；`pkg` 后源码未变。
   - 提交全仓门禁前清除 `*_probe_test.go`、`*_debug_*_test.go`、`*_tier_bench_test.go`（残留探针用 `go_layout_probe.py cleanup --project-root "$PROJECT_ROOT"` 清理）。
