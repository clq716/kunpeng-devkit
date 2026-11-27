# Plan 9 汇编迁移与向量优化工作流（v7）

本文档定义 **Phase 4（单热点小闭环）** 中手写 Go Plan 9 汇编从语义理解、多档生成（Scalar / NEON / SVE）、动态验证到分级分派合入的标准执行流程。

> `avo` 生成源与 Sonic Native 生成链分别按 [avo-generation.md](../source-migration-scan/references/avo-generation.md) 和 [native-loader-migration.md](../source-migration-scan/references/native-loader-migration.md) 处理，不进入本流程。

---

## 0. 主控调度与单内核子 Agent 分治（无人值守核心纪律）

- **按热度降序逐个清零**：Phase 3 跑完端到端 Profile 后用 `state_manager.py prioritize` 排序，然后主控循环 `state_manager.py next-target` 依次取出最热 `pending` 入口。**严禁中途放弃高占比热点或输出 `CONTINUATION_NOTES.md`**。
- **单内核独立子 Agent 原则**：当 `required_targets >= 2` 或单个 `.s` 文件 `> 300` 行时，主控每次为 1 个目标（超大 `.s` 可按函数族拆分）派发全新上下文 Worker 子 Agent，防止上下文膨胀后退化为半成品。每个 Worker 必须交回：可编译双标签产物、`.abi0` 符号链接证据、5 关验证绿灯、多尺寸 + 端到端基准（无未修 `<128B` 回归），并执行 `state_manager.py entry` 销账。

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

> **强约束**：命中 `standard-kernels/` 时必须编译实测其 `scalar`/`neon`/`sve` 候选；`> 60` 行或含循环/SIMD 的内核默认**必须**以 C Intrinsics + `c2plan9.py` 生成（严禁绕过直接手写低效标量汇编导致 `R15` clobber / 位宽读错 / `memmove` +8 偏移等低级错误）。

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

## 4. Step 4：5 关动态正确性裁决（先正确，再测速）

每个候选在进入性能测试前必须按顺序全部通过以下 5 关（失败时将具体反例/日志反馈修复，单档最多 5 轮，仍失败则淘汰该档）：

1. **双架构编译 & `go vet`**：`arm64`、`amd64` 与 `-tags noasmtest` 三配置构建零错误，且 `go vet`（`asmdecl`）零警告。
2. **独立 Oracle 差分对拍**：
   - Oracle 必须独立锚定目标项目的纯 Go 实现（或原 `amd64` 语义），禁止由被测候选自证；
   - 复用 `assets/plan9-arm64/tests/`（`cases.json` + `writable_calls.go.tmpl` / `writable_states.go.tmpl` 检测底层内存隔离），强制覆盖长度 `0..65`、`VL±1`、`4KB+`、非对齐偏移 `1..15` 与切片别名重叠。
3. **尾部保护页防越界读**：渲染 `assets/plan9-arm64/tests/guard_page_test.go.tmpl`，将输入/输出切片紧贴 `PROT_NONE` 保护页尾运行，拦截任何 1 字节 SIMD 越界访问。
4. **SVE 并发抢占压测（仅 SVE 候选）**：使用 `scripts/p0_stress_main.go.tmpl` 执行 8 goroutine × 3000 迭代 + GC 异步抢占校验（确保无 Z/P 寄存器状态损坏）。
5. **项目包全量回归**：`go test -race ./...` 全绿。

---

## 5. Step 5：多尺寸 + 端到端 Benchstat 择优与分级分派

对通过第 4 节的全部候选（`pure-go`、`scalar`、`neon`、`sve`），在目标鲲鹏服务器使用 `scripts/plan9_verify_entries.py run --rounds-adaptive` 执行**同进程同轮 ABBA** 基准对比：

* **多尺寸梯度 + 退化输入**：覆盖 `16B / 64B / 256B / 1KB / 16KB / 256KB` 以及稀疏/高重复等退化分布，识别不同档位的收益交叉点。
* **端到端裁决**：内核微基准与端到端基准冲突时以端到端为准；端到端无显著正收益时坚决保留纯 Go。
* **分级分派合入（禁止热路径函数变量钩子）**：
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
  既保证 SVE 机型发挥最大吞吐，又保证非 SVE ARM64 机型平滑回退 NEON（绝不 `SIGILL`），同时避免极小输入因 ABI0 调优开销倒挂。
* **小输入退化当场闭环规则**：如果多尺寸实测显示 `< 128B` 输入相对纯 Go 出现 `> 3%` 性能回归（例如 `xxhash Sum64/4B`），**当场补全上述长度阈值分派并重新 ABBA 复测确认归零**（登记 `--cutoff-applied`），禁止以 follow-up 遗留。
* 每次单入口闭环完成后，用 `scripts/state_manager.py entry --target-id <id> --asm-file <path> --project-root "$PROJECT_ROOT" --abi0-verified` 销账，再推进下一个热点。
