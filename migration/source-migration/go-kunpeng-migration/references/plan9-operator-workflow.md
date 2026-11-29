# Plan 9 汇编迁移与向量优化工作流（v7.5）

本文档定义 **Phase 4（单热点并行小闭环）** 中 Plan 9 汇编迁移从 CPG 摘要、多档生成、**先快筛后重门禁**到分级分派合入的标准流程。

> `avo` 与 Sonic Native 分别按 [avo-generation.md](../source-migration-scan/references/avo-generation.md) 和 [native-loader-migration.md](../source-migration-scan/references/native-loader-migration.md) 处理。

---

## 0. 包级并行 Worktree、无基准兜底与分级预算

- **覆盖率守卫（零遗漏前提）**：只有经 `go_verify_gate.py profile` 证明回退函数已被执行覆盖且 CPU 占比 `< hot_threshold` 的目标，才会在 Phase 3 自动标为 `pure-go-verified`；`unprofiled` 目标必须在本阶段审视验证，不得跳过。
- **无 Benchmark 项目兜底**：若目标包没有现成 `Benchmark*`，Worker 在独立 worktree 内先运行 `go_verify_gate.py render-bench` 渲染涵盖 `16B..256KB` 的标准微基准测试（绑定当前入口与纯 Go 对照），再进入快筛与 ABBA 裁决；若原基准仅覆盖单尺寸或噪声过大，也可补充规模微基准。
- **按 Go 包并行分治**：当待迁目标 `>= 2` 时，主控循环执行 `state_manager.py next-batch --max-parallel 3` + `migration_workspace.py wt-add`，为至多 3 个不同 Go 包派发干净上下文 Worker；测速阶段加锁 `$WORK_DIR/build/bench.lock` 独占 CPU；完成后主控 `wt-merge`。**严禁生成 `CONTINUATION_NOTES.md`**。
- **三级时间与调优预算**：
  - **L1（标准内核快路径，`fast_path=true`）**：严格按声明档位编译验证，目标 `≤ 10 分钟`。
  - **L2（普通内核，`≤ 1000` 行）**：最多 `2` 轮性能优化，目标 `≤ 20 分钟`。
  - **L3（复杂状态机，`> 1000` 行）**：最多 `2` 轮性能优化（含 1 轮健康诊断深挖），目标 `≤ 40 分钟`。

---

## 1. 核心资产体系（按需选用）

资产目录 `$SKILL_DIR/assets/plan9-arm64/`（总览见 [operator-libraries.md](../source-migration-scan/references/plan9/operator-libraries.md)）：
- `standard-kernels/`：零宿主耦合通用原语（含单次调用短尾快路径如 `xxhash64-sum64`）；**短函数/叶子原语优先选用完整单调用入口，避免套 Go 胶水与机械 `128B` cutoff**；
- `building-blocks/`：`bitbuf_ops.h`（含 `kp_bitbuf_refill_tail64`）、`match_ops.h`（含 `kp_copy16_fast`）、`hash_ops.h`、`flush-icache.s.tmpl`；
- `playbooks/`：复杂状态机优化蓝图（仅匹配形态时按需读取对应 1 篇）；
- `contracts/contracts.json` 与 `tests/`：算子契约与保护页/微基准模板；
- `go-plan9-amd64-arm64-mapping.csv`：由 `scripts/isa_lookup.py` 按需检索指令等价写法。

---

## 2. Step 1：轻量 CPG 摘要与结构偏移探测

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO"
python3 -B "$S/plan9-cfg/brief.py" --cpg "$WORK_DIR/cpg/cpg.json" \
  --project-root "$PROJECT_ROOT" --output-json "$WORK_DIR/reports/briefs.json" --output-md "$WORK_DIR/reports/briefs.md"
```

* 核对 `briefs.md` 顶部的 **`Distinct Primary Families`**：确认同一 `.s` 内除 `_bmi2` 冗余分身外，所有独立主函数族都纳入处理（不漏迁核心子家族）。
* 若报 **`GC SAFETY ALERT`**，强制将 Go 指针字段写回留在 Go 宿主层。
* 涉及宿主结构体偏移时，必须运行 `go_layout_probe.py inspect --format header` 实时探测，禁止手算硬编码。

---

## 3. Step 2 & 3：Clang `c2plan9.py` 生成与健康体检

| 内核特征（来自 `brief.md`） | 目标候选档位 | 关键规则 |
| :--- | :--- | :--- |
| 数据并行 / 扫描拷贝 / 数值归约 | `scalar` + `neon` + `sve` (VLA) | 无 SVE 时省去 SVE；VLA 严禁硬编码向量宽度 |
| 串行位流状态机（Huffman/FSE） | `scalar` + `neon`（**禁 SVE**） | 控制 `NOSPLIT <= 128B`，使用 64-bit `kp_bitbuf_refill_tail64` |
| 硬件原语（CRC32 / AES / SHA） | `scalar+hw-ext` | 独立探测 `HWCAP`，不混入 SIMD 档位 |
| `≤ 60` 行无循环短存根 | 精简手写 Plan 9 或纯 Go | 仅无纯 Go 回退且刚需时保留汇编 |

- **默认参数 `--opt-level auto`**：`c2plan9.py` 默认即启用 `auto`——先用 `-O3` 编译并运行 `analyze_unit_health()`；若无 `CODE_BLOAT`/`REG_SPILL` 直接通过；若单符号 `> 1000 WORD` 或栈 `> 128B` / `spill_ops >= 24`，自动对比 `-O2`/`-Os` 并在体积/栈显著下降时自动切换。
- **严禁重复编译同体变体**：`c2plan9.py --batch` 默认拒绝相同编译指纹的多变体（如安全与非安全模式共享等价边界体时，**必须在 Go 侧调用同一 `.s` 符号**），防止双倍机器码挤爆 L1 I-Cache。
- **严禁手改 `c2plan9` 帧头与慢路径内联**：禁止把零帧 `NOSPLIT, $0-N` 手改放大为虚假 `$128-N`；主循环只内联定长短拷贝（`kp_copy16_fast`），变长/重叠慢拷贝保持常规调用或独立小函数。

---

## 4. Step 4：先快筛、再重门禁（2 分钟止损顺序）

**严格按以下顺序执行，严禁在收益未确认前提前跑全包测试与 `-short -race`**：

1. **正确性快速门禁（~15 秒）**：
   - 运行差分对拍（锚定纯 Go）+ `go_verify_gate.py render-guard` 尾保护页测试 +（仅 SVE 候选）P0-2 并发压测；
   - 执行轻量单包门禁：
     ```bash
     python3 -B "$S/go_verify_gate.py" pkg --stage fast \
       --project-root "$WORKER_TREE" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
       --asm-file "$ASM_ARM64_REL" --go "$PROJECT_GO" \
       --out "$WORK_DIR/build/verify/${TARGET_SLUG}_fast_gate.json"
     ```
2. **ABBA 快速筛选（~30 秒）**：
   - 执行 `plan9_verify_entries.py run --mode screen --rounds-adaptive --lock-file "$WORK_DIR/build/bench.lock"` 对比同树 `-tags <neg_tag>` 纯 Go 基线；
   - 若多尺寸退化且无可挽回空间、或本身无收益，**立即回滚删除临时 `.s`/胶水并结案为 `pure-go-verified`**（总耗时 ≤ 2 分钟，绝不再跑 `-race`）；
   - **高占比热点弱收益诊断规则**：对 `cpu_pct >= 20%`（或基准中位耗时占比主导）的头号热点，若首版仅快 `< 10%` 且纯 Go 并未触及带宽上限，或触发了 `CODE_BLOAT` / `REG_SPILL` 告警，**必须在预算内（最多 1 轮补充调优）排查并消除瓶颈**：① 拆出慢路径 `always_inline`；② 改用 `kp_bitbuf_refill_tail64` 减少 refill 分支；③ 把 `ctz` 等长延迟链移出循环携带链；④ 切 `--opt-level O2/Os` 并消除重复变体；⑤ 将热结构体字段提升到 ARM64 局部变量（充分利用 27 GPR）及 1X 合并写回；随后重跑 `--stage fast` + `screen` ABBA。
3. **胜出者完整正交门禁 & 加锁 Final ABBA**：
   - 确认汇编方案在端到端快筛净胜后，运行完整单包门禁（全量功能回归 + `-short -race` + 负向标签 `-short` + `.abi0`）：
     ```bash
     python3 -B "$S/go_verify_gate.py" pkg --stage full \
       --project-root "$WORKER_TREE" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
       --preflight "$WORK_DIR/reports/preflight.json" \
       --asm-file "$ASM_ARM64_REL" --go "$PROJECT_GO" \
       --out "$WORK_DIR/build/verify/${TARGET_SLUG}_gate.json"
     ```
   - 运行最终确认测速 `plan9_verify_entries.py run --mode final --rounds-adaptive --gomaxprocs 1 --lock-file "$WORK_DIR/build/bench.lock"`（内置 `>3%` 实用噪声带、`2ns` 底噪及多负载 `geomean <= 0.90` 孤立微输入识别）；
   - 若 `< 128B` 小输入（或 `micro_regressions`）退化 `> 3%`（非单调用全包式短内核时），当场补长度 `cutoff` 复测消除并传 `--cutoff-applied`；最后执行 `state_manager.py entry ... --gate-receipt "$WORK_DIR/build/verify/${TARGET_SLUG}_gate.json"` 销账。
