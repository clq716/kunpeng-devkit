# Plan 9 汇编迁移与向量优化工作流（v7）

本文档定义 **Phase 4（单热点小闭环）** 中手写 Go Plan 9 汇编从语义理解、多档生成（Scalar / NEON / SVE）、动态验证到分级分派合入的标准执行流程。

> `avo` 生成源与 Sonic Native 生成链分别按 [avo-generation.md](../source-migration-scan/references/avo-generation.md) 和 [native-loader-migration.md](../source-migration-scan/references/native-loader-migration.md) 处理，不进入本流程。

---

## 0. 包级并行 Worktree 调度、测速互斥锁与三级预算（无人值守核心纪律）

- **冷热点自动剪枝**：Phase 3 跑完端到端 Profile 后调用 `state_manager.py prioritize --auto-prune-cold`，自动将 `cpu_pct < hot_threshold`（默认 `5.0%`）且已有纯 Go 回退的入口结案为 `pure-go-verified`；无纯 Go 回退的刚需入口保留处理。
- **按 Go 包并行分治**：当待迁移 `required_targets >= 2` 时，主控执行 `state_manager.py next-batch --max-parallel 3` 领取至多 3 个**互不重叠的 Go 包**目标，为每个目标通过 `migration_workspace.py wt-add --name <worker>` 创建独立 `$WORK_DIR/wt/<worker>` 并派发全新上下文 Worker 子 Agent；同包内多 `.s` 文件保持顺序合入。每个 Worker 在独立 Worktree 完成分析、生成与单包门禁，仅在 ABBA 测速区间抢占 `$WORK_DIR/build/bench.lock` 独占 CPU，结束后由主控 `wt-merge` 合入 `PROJECT_ROOT` 并刷新下一批。**严禁中途放弃热点或输出 `CONTINUATION_NOTES.md`**。
- **三级时间与调优预算（防“性能炼丹”与超时空转）**：
  - **L1（标准内核快路径，`fast_path=true`）**：严格按 `briefs.json` 锁定的档位编译验证与门禁，目标 **`≤ 10 分钟`**。
  - **L2（普通独立内核，`≤ 1000` 行）**：最多 `2` 轮性能优化（正确性排错 `≤ 5` 轮），目标 **`≤ 20 分钟`**。
  - **L3（超大复杂状态机，`> 1000` 行）**：最多 `2` 轮性能优化，可按函数族拆分并按需选用 `--opt-level O2/Os` 控制代码膨胀，目标 **`≤ 40 分钟`**。到达阈值后若已有正收益且无未修 `<128B` 回归则直接冻结收口，若端到端无收益则果断回滚保留纯 Go。

---

## 1. 核心原则与资产体系

资产根目录 `$SKILL_DIR/assets/plan9-arm64/` 按“跨项目通用性”分为 6 层（详见 [operator-libraries.md](../source-migration-scan/references/plan9/operator-libraries.md)）：

1. **`standard-kernels/`**：零宿主耦合的通用纯函数原语（`u64-sum`、`bytes-xor`、`bounded-first-difference`、`crc32c`、`xxhash64`、`utf8-ascii-valid` 等），以 freestanding C Intrinsics 存储，经 `c2plan9.py` 直接生成多档 `.s`。
2. **`building-blocks/`**：高频可复用微构件（`bitbuf_ops.h`、`match_ops.h`、`hash_ops.h`、`flush-icache.s.tmpl`）。
3. **`playbooks/`**：复杂宿主耦合状态机的项目无关优化蓝图（`lz77-hash-matcher`、`huffman-bitstream-decode`、`bitstream-token-encode`、`zstd-fse-sequence`）。
4. **`contracts/contracts.json`**：40 项算子语义契约（别名、溢出、舍入、边界、重哈希契约），指导正确性测试选例。
5. **`isa-corpus` & `abi-examples/`**：393 条 `go-plan9-amd64-arm64-mapping.csv`（用 `scripts/isa_lookup.py` 按需查坑）与 6 个 Go Plan 9 ABI0 样板。
6. **`tests/`**：通用差分与内存安全测试底座（`cases.json`、`writable_calls.go.tmpl`、`writable_states.go.tmpl`、`guard_page_test.go.tmpl`、`benchmark_test.go.tmpl`）。

**开放世界原则**：命中 `standard-kernels` 或 `playbooks` 时走快路径；**未命中时允许开放世界合成**（基于纯 Go 参考实现 + CPG Brief + `c2plan9` / 短标量直写），由第 4 节的 5 关动态门禁裁决准入。

---

## 2. Step 1：轻量 CPG 摘要与结构偏移探测

离线构建 `plan9-cfg`（使用宿主机任意 Go ≥ 1.23 + 内置 `vendor/`，无需联网下载工具链），对目标 `.s` 提取 CPG 并生成紧凑 `Function Brief`：

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" \
  --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --amd64 "$ASM_FILE" --project-go "$PROJECT_GO"
python3 -B "$S/plan9-cfg/brief.py" \
  --cpg "$WORK_DIR/cpg/cpg.json" \
  --project-root "$PROJECT_ROOT" \
  --output-json "$WORK_DIR/reports/briefs.json" \
  --output-md "$WORK_DIR/reports/briefs.md"
```

* **变体自动归组**：`brief.py` 会自动把 `*_amd64` / `*_bmi2` / `*_avx512` 聚成同族并标出 `redundant-x86-tier`（如 `_bmi2`），ARM64 只需围绕 `primary` 入口生成，无需机械重复翻译 x86 ISA 分身。
* **GC 安全红线**：若 `briefs.md` 报 `GC SAFETY ALERT`（汇编直接写 Go 指针字段），**必须将指针写回移到 Go 宿主层**，汇编只返回整数消费量/状态码。
* **实时结构体偏移**：若内核需要读取宿主结构体，禁止手算或硬编码偏移，直接用 `go_layout_probe.py` 探测：
  ```bash
  python3 -B "$S/go_layout_probe.py" inspect \
    --project-root "$PROJECT_ROOT" --pkg "$PKG_REL" \
    --types "$TYPE_LIST" --format header --out "$WORK_DIR/build/layout.h"
  ```

---

## 3. Step 2 & 3：语义路由与多档代码生成

### 3.1 候选档位决策（结合目标机 `preflight.json` 能力）

| 检测属性（来自 `brief.md`） | 目标候选档位 | 说明 |
| :--- | :--- | :--- |
| 数据并行 / 变长扫描拷贝 / 数值归约 / 批量校验 | `scalar` + `neon` + `sve` (VLA) | 目标机无 SVE 时仅生成前两档；SVE 严禁硬编码 VL |
| 串行位流状态机（Huffman/FSE 解码）或定宽宽乘（`VPMULUDQ`） | `scalar` + `neon`（**禁 SVE**） | 串行依赖/指令集差异导致 SVE 负收益 |
| 硬件原语（CRC32 / AES / PMULL / SHA） | `scalar+hw-ext`（单独探 `HWCAP`） | 例：CRC32 独立检测 `HasCRC32`，不挂在 SIMD 档位下 |
| 控制密集 / 跳转表 / 占比 < 5% 且有纯 Go 回退 | **保持纯 Go** | 向量化/ABI0 收益为负 |
| `<60` 行极短标量或 Go runtime 系统指令（`g` 指针、icache 刷新） | 直接手写精简 Plan 9 | 参考 `isa_lookup.py` 与 `abi-examples/` |

> **强约束**：
> - **标准内核快路径（`fast_path: true`）**：当 `brief.json` 命中 `standard-kernels/` 时，`recommended_tiers` 已强绑定至 `index.json` 声明的档位与源 `.c` 文件（如纯标量原语仅声明 `scalar` 时只编译 `scalar`），**严禁额外发明或强试未声明的 NEON/SVE 变体**；小输入分派阈值尽量收敛在 Go 侧，避免手改 `c2plan9` 产物头部注释。
> - `> 60` 行或含循环/SIMD 的内核默认**必须**以 C Intrinsics + `c2plan9.py` 生成（严禁绕过直接手写低效标量汇编导致 `R15` clobber / 位宽读错 / `memmove` +8 偏移等低级错误）；超大规模状态机出现 I-cache 膨胀时可传 `--opt-level O2` 或 `Os`。

### 3.2 主力通道：Clang `c2plan9.py`（单变体 & `--batch` 多变体合并）

将 freestanding C 源码放于工作目录 `$WORK_DIR/build/csrc/`（**切勿把 `.c` 文件直接放在非 CGO 的 Go 包目录下**），调用 `c2plan9.py` 一次完成编译、安全门禁、ABI0 序言生成、原生 `SUB/ADD RSP` 帧兼容、全量 `WORD $0x...` 编码（向下兼容 Go 1.16+，双 build tag）与 `go tool asm` 校验：

```bash
# 单函数入口
python3 -B "$S/c2plan9.py" \
  --input "$WORK_DIR/build/csrc/kernel_sve.c" \
  --output "$WORK_DIR/build/cand_sve/kernel_sve_arm64.s" \
  --emit-go-decl "$WORK_DIR/build/cand_sve/kernel_sve_arm64.go" \
  --package "$PKG_NAME" \
  --go-sig "func KernelSVE(dst, src []byte) int" \
  --march "armv8-a+sve" \
  -I "$SKILL_DIR/assets/plan9-arm64/building-blocks" \
  --go "$PROJECT_GO"

# 多变体状态机家族（如 seqdec safe/56、huff0、s2 encodeBlock）-> 合并为单一 *_arm64.{s,go}
python3 -B "$S/c2plan9.py" \
  --batch "$WORK_DIR/build/csrc/seqdec_batch.json" \
  -I "$SKILL_DIR/assets/plan9-arm64/building-blocks" \
  --go "$PROJECT_GO"
```

* 生成纯标量对照时附加 `--no-vectorize`（否则 Clang `-O3` 会自动 NEON 向量化）。
* `c2plan9.py` 默认开启 `-ffixed-x28 -ffixed-x18 -ffixed-x30 -fno-jump-tables -mno-outline-atomics`：机械硬拦截 `BL`/`BLR`/外部重定位与 `x28`/`x18`/`x30` 触碰；仅在检测到高寄存器压力函数对 `fp (x29)` 做了成对栈保存/恢复时才放行，且自动把栈帧调整转译为原生 `SUB/ADD $N, RSP` 以保证 Go `cpuprofile`/异步抢占下的 `pcsp` 精确。
* 遇到大块无 `memmove` 拷贝或重叠回引，直接 `#include "match_ops.h"` 复用 `kp_copy_nonoverlap_neon` / `kp_match_copy_exact` / `kp_match_copy_wild16`，绝不手写 `CALL runtime.memmove(SB)`。
* **VLA 原则**：所有 SVE C 代码必须使用 `svwhilelt_*` + `svcnt*()` 编写向量长度无关循环，禁止假设固定 VL=128/256/512。

---

## 4. Step 4：单包正交动态门禁（先正确，再测速；严禁跨包与 `-race` 膨胀）

每个候选进入测速前必须通过以下最小单包门禁（失败反馈修复 `≤ 5` 轮，否则淘汰该档）：

1. **独立 Oracle 差分 + 尾保护页测试**：
   - Oracle 锚定项目纯 Go 实现（覆盖 `0..65`、`VL±1`、`4KB+`、非对齐偏移 `1..15` 与重叠边界）；
   - 用 `python3 -B "$S/go_verify_gate.py" render-guard --package <pkg> --test-name <TestName> --call '<call>' --out <pkg_test.go>` 一键生成 `PROT_NONE` 保护页防越界读测试（零手拼 JSON）。
2. **仅 SVE 候选 — P0-2 并发抢占压测**：使用 `scripts/p0_stress_main.go.tmpl` 运行 8 goroutine × 3000 迭代 + GC 压测。
3. **一键正交单包门禁（`go_verify_gate.py pkg`）**：
   ```bash
   python3 -B "$S/go_verify_gate.py" pkg \
     --project-root "$WORKER_TREE" \
     --work-dir "$WORK_DIR" \
     --pkg "$PKG_REL" \
     --preflight "$WORK_DIR/reports/preflight.json" \
     --asm-file "$ASM_ARM64_REL" \
     --go "$PROJECT_GO" \
     --out "$WORK_DIR/build/verify/${TARGET_SLUG}_gate.json"
   ```
   脚本自动严格执行：`arm64/amd64` `build+vet`、`go tool nm` `.abi0` 与双标签校验、当前单包全功能测试（不加 `-race`）、当前单包 `go test -short -race`、以及自动检出负向标签的 `build/vet` + `go test -short`（**绝不加 `-race`**）。

> **4 条测试硬禁令（Phase 4 违禁操作）**：
> 1. **严禁冒泡跑父包或 `./...` 全量 `-race`**（如改 `pkg/internal/leaf` 只允许测 `./pkg/internal/leaf`，全仓回归统一留待 Phase 5 跑 1 次）。
> 2. **严禁对 `noasm` / `noasmtest` / `nounsafe` / `purego` 负向回退标签开启 `-race`**（纯 Go 兜底只需编译/静态检查 + `-short` 冒烟）。
> 3. **严禁子 Agent 自发追加耗时 `go test -fuzz`、`-asan` 或 `nohup` 后台长循环等待脚本**。
> 4. **确认保持纯 Go 并回滚删除汇编文件后，严禁再重跑耗时全量 `-race`**。

---

## 5. Step 5：两阶段 ABBA 择优（互斥锁）与分级分派

对通过第 4 节的全部候选，在目标鲲鹏服务器使用 `scripts/plan9_verify_entries.py` 执行**同进程同轮 ABBA** 基准对比（优先在同一工作树通过 `-tags <neg_tag>` 对比纯 Go 基线，无需重复拷贝整仓）：

* **Phase A — 快速筛选（多档候选对比时）**：`--mode screen --rounds-adaptive`（默认 `3` 轮、`150ms`、`60s` 预算，遇几何均值显著退化直接提前淘汰）。
* **Phase B — 最终加锁确认**：胜出候选执行：
  ```bash
  python3 -B "$S/plan9_verify_entries.py" run \
    --spec "$VERIFY_SPEC" \
    --output "$WORK_DIR/build/verify/${TARGET_SLUG}_abba" \
    --mode final --rounds-adaptive --gomaxprocs 1 \
    --lock-file "$WORK_DIR/build/bench.lock" \
    --go "$PROJECT_GO"
  ```
  （默认 `6` 轮满足双侧符号检验 $p = 0.03125 < 0.05$、`300ms`、硬预算 `180s`，几何均值 `≤ 0.90` 且无 `> 3%` 回归即可早停，多并行 Worker 自动排队独占 CPU）。
* **多尺寸梯度 + 端到端裁决**：覆盖 `16B / 64B / 256B / 1KB / 16KB / 256KB` 与端到端基准；冲突时以端到端为准，端到端无显著正收益坚决保留纯 Go。
* **分级分派与小输入当场闭环**：
  ```go
  //go:build arm64 && !noasmtest
  // +build arm64,!noasmtest

  func Process(dst, src []byte) int {
      if hasSVE && len(src) >= sveCutoff {
          return processSVE(dst, src)
      }
      if len(src) >= neonCutoff {
          return processNEON(dst, src)
      }
      return processGo(dst, src)
  }
  ```
  如果 `< 128B` 相对纯 Go 退化 `> 3%`，**当场补全长度阈值 `cutoff` 并复测确认消除回归**（传入 `--cutoff-applied`）。闭环完成后用 `state_manager.py entry --target-id <id> --asm-file <path> --project-root "$WORKER_TREE" --gate-receipt "$WORK_DIR/build/verify/${TARGET_SLUG}_gate.json"` 销账。
