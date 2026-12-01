# Plan 9 汇编迁移与向量优化工作流

`avo` 与 Sonic Native 分别按 [avo-generation.md](../source-migration-scan/references/avo-generation.md) 和 [native-loader-migration.md](../source-migration-scan/references/native-loader-migration.md) 处理。

## 0. 包级并行 Worktree、无基准补充与分级预算

- 强制 ARM64 汇编改造：`profile` 仅用于确定最热包优先并行处理；除静态 `hw-probe` 外，所有 `amd64` `.s` 必须交付并验证 `*_arm64.s`，严禁标为 `pure-go-verified` / `na`。
- 无 Benchmark 项目补充：
  - 若目标包没有现成 `Benchmark*`，Worker 在独立 worktree 内先运行 `go_verify_gate.py render-bench` 渲染涵盖 `16B..256KB` 的标准微基准测试，再进入快筛与 ABBA 判定（基准已绑定当前入口与纯 Go 对照）。
  - 若原基准仅覆盖单尺寸或噪声过大，也可补充规模微基准。
- 按 Go 包并行：
  - 待迁目标 `>= 2` 时，主控执行 `state_manager.py next-batch --max-parallel 4` + `wt-add`，按包整组认领（`package_batches`）至多 4 个 Go 包，同包多 `.s` 共享 1 次完整门禁（`go_verify_gate.py pkg --reuse-receipt`）。
  - 测速阶段加锁 `$WORK_DIR/build/bench.lock` 独占 CPU，完成后主控 `wt-merge`；严禁生成 `CONTINUATION_NOTES.md`。
- 三级时间与调优预算：
  - L1（标准内核快路径，`fast_path=true`）：严格按声明档位编译验证，目标 `≤ 10 分钟`。
  - L2（普通内核，`≤ 1000` 行）：首轮 screen 胜出即定稿（`geomean ≤ 0.95` 且退化全部处置）；仅未胜出或存在未处置退化时追加第 `2` 轮，目标 `≤ 20 分钟`。
  - L3（复杂状态机，`> 1000` 行）：同 L2 的定稿规则；最多 `2` 轮性能优化（含 1 轮体积与溢出排查），目标 `≤ 40 分钟`；严禁在首轮已严格胜出时投入投机性第二轮打磨。

## 1. 资产目录（按需选用）

资产目录 `$SKILL_DIR/assets/plan9-arm64/`（总览见 [operator-libraries.md](../source-migration-scan/references/plan9/operator-libraries.md)）：
- `standard-kernels/`：零宿主耦合通用原语（含单次调用短尾快路径如 `xxhash64-sum64`）；短函数/叶子原语优先选用完整单调用入口，避免套 Go 胶水与机械 `128B` cutoff；
- `building-blocks/`：`bitbuf_ops.h`（含 `kp_bitbuf_refill_tail64`）、`match_ops.h`（含 `kp_copy16_fast`）、`hash_ops.h`、`flush-icache.s.tmpl`；
- `playbooks/`：复杂状态机优化参考（仅匹配形态时按需读取对应 1 篇）；
- `contracts/contracts.json` 与 `tests/`：算子语义约定与保护页/微基准模板；
- `go-plan9-amd64-arm64-mapping.csv`：由 `scripts/isa_lookup.py` 按需检索指令等价写法。

## 2. Step 1：轻量 CPG 摘要与结构偏移探测

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO"
python3 -B "$S/plan9-cfg/brief.py" --cpg "$WORK_DIR/cpg/cpg.json" \
  --project-root "$PROJECT_ROOT" --output-json "$WORK_DIR/reports/briefs.json" --output-md "$WORK_DIR/reports/briefs.md"
```

* 核对 `briefs.md` 顶部的 `Distinct Primary Families`：确认同一 `.s` 内除 `_bmi2` 冗余分身外，所有独立主函数族都纳入处理（不漏迁核心子家族）。
* 若报 `GC SAFETY ALERT`，必须将 Go 指针字段写回留在 Go 宿主层。
* 涉及宿主结构体偏移时，必须运行 `go_layout_probe.py inspect --format header` 实时探测，禁止手算硬编码。

## 3. Step 2 & 3：Clang `c2plan9.py` 生成与体积检查

| 内核特征（来自 `brief.md`） | 目标候选档位 | 关键规则 |
| :--- | :--- | :--- |
| 数据并行 / 扫描拷贝 / 数值归约 | `scalar` + `neon` + `sve` (VLA) | 无 SVE 时省去 SVE；VLA 严禁硬编码向量宽度 |
| 串行位流状态机（Huffman/FSE） | `scalar` + `neon`（禁 SVE） | 控制 `NOSPLIT <= 128B`，使用 64-bit `kp_bitbuf_refill_tail64` |
| 硬件原语（CRC32 / AES / SHA） | `scalar+hw-ext` | 独立探测 `HWCAP`，不混入 SIMD 档位 |
| `≤ 60` 行无循环短存根 | 精简手写 Plan 9 或 `c2plan9` | 除 `hw-probe` 外均须交付并验证 `*_arm64.s`，严禁回退纯 Go |

- 默认参数 `--opt-level auto`：
  - `c2plan9.py` 默认启用 `auto`，先用 `-O3` 编译并运行 `analyze_unit_health()`；若无 `CODE_BLOAT`/`REG_SPILL` 直接通过。
  - 若出现 `CODE_BLOAT` 或 `REG_SPILL`（`> 1000 WORD`、栈 `> 128B` 或 `spill_ops >= 24`），自动对比 `-O2` 与 `-Os`，在栈降入 `<= 128B`、spill 或体积显著下降时切换。
- NARROW_CAST 窄化核对（生成后必查）：`c2plan9.py` 会用 Clang AST 扫描 C 源中的窄化整型强转并产出 `NARROW_CAST` 告警（含行号与类型对）。出现告警时必须逐一与 amd64 源的存储宽度核对：amd64 `MOVL` 是 32 位存储，对应 C 必须保持 `uint32_t`，严禁 `(uint16_t)`/`(uint8_t)` 截断位置、索引或游标。
- 候选档位强制实测（一次迁移达到最优性能）：按上表生成全部可行档位并逐档实测，拷贝/扫描/归约主体禁止只编译标量档即交付；交付标量档必须有 NEON 档实测劣于它的 ABBA 数据，并通过 `state_manager.py entry --note` 登记实测依据。NEON 档优先复用 `building-blocks/match_ops.h`（距离分档 match-copy、NEON 16B/64B 块拷贝）等资产原语。
- C 原型校验、多参数与多函数导出：
  - `c2plan9.py` 默认通过 Clang AST 校验 `--go-sig` 与 C 原型的参数槽位、类型类别和位宽一致性（省略 `--go-sig` 时自动从唯一导出函数推导；单文件多函数可用 `--export-all` 一次导出）。
  - 支持最多 15 个 GPR/栈传参槽位（超出 8 个自动按 AAPCS64 在 `SUB $S, RSP` 前读取 `FP` 并压栈）；超过 7 个栈槽再打包为结构体指针。
- 局部辅助函数与跳表控制：
  - 同编译单元的 `static` 慢路径辅助函数默认自动降级为文件私有 `CALL __c2p9_...<>(SB)`（总调用链栈深须 `<= 512B`，禁止递归和外部 `BL`；可用 `--forbid-local-calls` 关闭）。
  - 含密集 `switch` 时可传 `--allow-jump-tables`，将 `.LJTI` 跳表降级为固定 4 字节分支跳板表（默认关闭）。
- 严禁重复编译同体变体：`c2plan9.py --batch` 默认拒绝相同编译指纹的多变体（如安全与非安全模式共享等价边界体时，必须在 Go 侧调用同一 `.s` 符号），防止双倍机器码占满 L1 I-Cache。
- 严禁手改 `c2plan9` 帧头与慢路径内联：禁止把零帧 `NOSPLIT, $0-N` 手改放大为 `$128-N`；主循环只内联定长短拷贝（`kp_copy16_fast`），变长/重叠慢拷贝保持常规调用或拆为同文件 `static __attribute__((noinline))` 辅助函数。
- 正例（Good）：保留 `c2plan9` 自动生成的 `NOSPLIT, $0-N`；慢路径拆为同文件 `static` 辅助函数并保持总栈深 `<= 512B`；边界检查等价的变体在 Go 侧调用同一个 `.s` 符号。
- 反例（Bad）：把零帧 `$0-N` 手改放大为 `$128-N`，在 `--batch` 清单中重复编译等价变体，或在未核对 C 原型时随意修改 `--go-sig` 位宽。

## 4. Step 4：验证顺序（先快筛再全量）

严格按以下顺序执行，在收益确认前不要提前跑全包测试与 `-short -race`：

1. 正确性快速检查（~15 秒）：
   - 运行差分对比（锚定纯 Go）+ `go_verify_gate.py render-guard` 尾保护页测试 +（仅 SVE 候选）P0-2 并发压测；
   - 差分语料必须覆盖尺寸阶梯 `16B / 64B / 1KB / 64KB / 256KB` 且至少含 1 个 `≥ 1MiB` 用例（模板 `assets/plan9-arm64/tests/differential_test.go.tmpl` 按环境变量 `KP_DIFF_MANIFEST=<path>` 输出阶梯清单）；< 64KB 语料探不到尺寸相关退化（如哈希表位置截断），`round-trip` 通过不代表压缩输出未退化；
   - 差分与测速输入必须由基线（`-tags <neg_tag>` 纯 Go）或冻结语料产生，禁止由被测变体自身生成；出现 `> 5x` 异常大增益必须核对两侧输入分布一致后再采信；
   - 执行轻量单包检查：
     ```bash
     python3 -B "$S/go_verify_gate.py" pkg --stage fast \
       --project-root "$WORKER_TREE" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
       --asm-file "$ASM_ARM64_REL" --go "$PROJECT_GO" \
       --out "$WORK_DIR/build/verify/${TARGET_SLUG}_fast_gate.json"
     ```
2. ABBA 快速筛选（~30 秒）：
   - 执行 `plan9_verify_entries.py run --mode screen --rounds-adaptive --lock-file "$WORK_DIR/build/bench.lock"` 对比同树 `-tags <neg_tag>` 纯 Go 基线（screen 模式自第 2 轮起对全尺寸大胜提前收，final 模式仍从第 3 轮起判定）；
   - 若宽 SIMD / SVE 首轮未胜出、出现 `CODE_BLOAT` / `REG_SPILL` 或主热点增益 `< 10%`，严禁放弃汇编退回纯 Go，必须在预算内切换或调优至紧凑零帧标量或单调用 ARM64 `.s`：
     1. 热字段升至局部变量（27 GPR），慢路径拆为 `static __attribute__((noinline))` 局部助手，勿 `always_inline`；
     2. 改用 `kp_bitbuf_refill_tail64` 减少 refill 分支（多流保持各流状态独立寄存器驻留、按流展开 refill）；
     3. 把 `ctz` 等长延迟链移出循环携带链；
     4. 切 `--opt-level O2/Os` 并消除重复变体；
     5. 1X 单流采用 4/8 字节寄存器打包写回替代逐字节 `STRB`，随后重跑 `--stage fast` + `screen` ABBA。
3. 胜出者完整检查与加锁确认：
   - 同包全部 `.s` 在快筛净胜后，统一跑 1 次完整单包检查（可重复传 `--asm-file` 汇总检查 `.abi0`；`--diff-manifest` 传差分阶梯清单，缺失时门禁拒绝）。包级 full 门禁只保留双架构 build/vet、`-short` 测试、负向标签编译守卫与 `nm_abi0`；全量测试、`-short -race` 与负向标签测试统一由阶段 5 repo 门禁跑 1 次，需要包级全量时传 `--exhaustive`：
     ```bash
     python3 -B "$S/go_verify_gate.py" pkg --stage full \
       --project-root "$WORKER_TREE" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
       --preflight "$WORK_DIR/reports/preflight.json" \
       --asm-file "$ASM_ARM64_REL" --diff-manifest "$DIFF_MANIFEST" --go "$PROJECT_GO" \
       [--reuse-receipt "$WORK_DIR/build/verify/${PKG_SLUG}_gate.json"] \
       --out "$WORK_DIR/build/verify/${PKG_SLUG}_gate.json"
     ```
   - 同包第二个 `.s` 收尾且已有能覆盖其 `--asm-file` 的通过回执时，必须传 `--reuse-receipt` 复用而非重跑（回执未覆盖当前文件时脚本自动回退全跑）；
   - 运行最终确认测速 `plan9_verify_entries.py run --mode final --rounds-adaptive --gomaxprocs 1 --lock-file "$WORK_DIR/build/bench.lock"`（内置 `>3%` 实用噪声带、`2ns` 底噪及多负载 `geomean <= 0.90` 孤立微输入识别）；
   - 若 `< 128B` 小输入（或 `micro_regressions`）退化 `> 3%`（非单调用全包式短内核时），当场补长度 `cutoff` 复测消除并传 `--cutoff-applied`。
   - 包内各目标分别执行 `state_manager.py entry ... --abba-receipt screen=<path> --abba-receipt final=<path>`，共用该 `--gate-receipt`（脚本按 `asm_results` 自动提取各自校验字段，按 ABBA 回执登记轮次与耗时）登记完成。
