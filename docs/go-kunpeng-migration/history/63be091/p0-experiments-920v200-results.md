# P0 门禁实验实测结果（Kunpeng 920 V200 真机回填）

> 历史档案，来源为 `merge-duo@63be091`。下文保留当时的记录和建议。当前迁移中，已发现且可行的 SVE 路径仍须生成并在真实入口实测。

> 本文件是 [p0-experiments.md](../../../../migration/source-migration/go-kunpeng-migration/simd-sve-migration/references/p0-experiments.md) 的**实测回填**，来源：intel/fastgo 迁移（2026-11）。
> **历史证据边界**：下述数据保持原样；新项目按[语料接入说明](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9-corpus-integration.md)与当前 P0 手册核查实际环境/候选，不沿用历史通过状态。这里没有验证 openEuler 命名路线或 SVE2。
> 目标机：HUAWEI Kunpeng 920 V200 7270Z，HiSilicon，CPU part `0xd02`，2×64 核，2.9GHz，
> openEuler 24.03 LTS SP3，内核 6.6.0，gcc 12.3.1，**VL=256bit**（RDVL=32B，
> `/proc/sys/abi/sve_default_vector_length`=32，两者一致）。

---

## P0-1 工具链 SVE 汇编能力 —— **通过（路线 C）**

| 候选 | 结果 |
|---|---|
| openEuler Golang 分支 | 未在本机验证（无该工具链） |
| 上游 go1.24.6 | **不支持**：`CNTB` → `unrecognized instruction` |
| 上游 go1.16.15 | **不支持**：同上 |
| 官方 stable + WORD 机器码（路线 C） | **通过** |

实测证据：

```
$ go1.16.15 build   # k_arm64.s 含 CNTB
./k_arm64.s:3: unrecognized instruction "CNTB"
asm: assembly of ./k_arm64.s failed

$ go1.16.15 build   # 改为 WORD $0x0420e3e0
exit 0
```

两版本 `src/cmd/internal/obj/arm64` 架构表均无 SVE 助记符。

**结论**：走路线 C（WORD 机器码；编码生成采用 C' 变体——gcc+objdump 提取，见 go116-word-encoding.md）。完整方法、生成器与编码速查见
[go116-word-encoding.md](../../../../migration/source-migration/go-kunpeng-migration/simd-sve-migration/references/go116-word-encoding.md)。

---

## P0-2 抢占安全 —— **通过（零错误，无需关抢占）**

压测设计：

| 项 | 值 |
|---|---|
| 并发 | 32 goroutine × 2000 轮（内核级）/ 16 goroutine × 200 轮（解码级） |
| 抢占压力 | 每 64/16 轮 `runtime.GC()` + `runtime.Gosched()`，不设 `asyncpreemptoff` |
| 校验 | 每轮与标量参考逐字节比对 |
| 重复 | 整体重复 10 轮 |

结果：**零错误**。`GODEBUG=asyncpreemptoff=1` 无需设置。

内核侧防御性写法（已作为约束固化）：

1. 循环体内**无 CALL**；
2. 所有状态放通用寄存器/内存，Z/P 只在单轮迭代内使用；
3. 每轮由 `whilelt` **重建谓词**，不跨迭代复用 P。

> 结论适用范围：该写法在 920 V200 + go1.16.15 上成立。若上游 runtime 后续合入 SVE 保存逻辑，
> 可重新评估约束；本次零错误不构成任意 runtime/候选均安全的证明。谓词复用、多累加链或其他跨迭代活跃状态需独立核查并运行 P0-2。

---

## P0-3 硬件勘察 —— **能力/VL 已测，PMU 待验证**

| 项 | 实测值 |
|---|---|
| SVE 标志 | `sve svei8mm svef32mm svef64mm svebf16 i8mm bf16` |
| RDVL | 32 字节（VL=256bit） |
| `/proc/sys/abi/sve_default_vector_length` | 32 |
| gcc SVE 支持 | 12.3.1，`-march=armv8-a+sve` 可用 |
| 拓扑 | 2 socket × 64 core，2 线程/核，共 256 逻辑核 |
| PMU | 本次未做 perf 采集（未纳入自动流程），`perf list` 需另行确认 |

---

## Skill 3 择优实测数据（供打分函数参考）

环境：1 MiB 混合可压缩负载，`-benchtime=20x -count=2~3`，Go 1.16.15。

### 内核级

| 内核 | SVE | 纯 Go | 提升 |
|---|---|---|---|
| matchLen（x4 展开） | 106.4 ns/op → 21648 MB/s | 257.8 ns/op → 8936 MB/s | **+142%** |
| copyMatch（重叠回引） | 16.11 ns/op → 16018 MB/s | 130.4 ns/op → 1978 MB/s | **+710%** |

### 端到端

| 场景 | SVE | noasmtest（纯 Go） | 结论 |
|---|---|---|---|
| Compress L1 | 161–162 MB/s | 161–162 MB/s | 持平 |
| Compress L2 | 142.0–142.2 MB/s | 143.2–143.4 MB/s | 持平（-0.8%） |
| Decompress | 277–278 MB/s | 273–276 MB/s | **+0.8%** |

### 关键经验（建议写入 Skill 3 打分策略）

1. **微基准收益 ≠ 端到端收益**：matchLen 微基准 +142%，但压缩端到端持平——因为位流打包是串行瓶颈。
   → 打分必须同时看两级，冲突时以端到端为准。
2. **"更先进"的内核可能更慢**：token 反交织（SVE gather）正确性全过，实测 **-3%**。
   → 按 per-kernel 谁快交付谁，落选者保留运行期开关而非删除。
3. **短匹配要留标量快路径**：多数 LZ77 匹配短于一个 8 字节字，直接进 SVE 循环会亏在谓词建立上。
   → 先做 8 字节标量比较，命中即返回；未命中再进 SVE 长尾。
4. **重叠回引必须 `min(块大小, dist)`**：否则会读到未初始化数据，正确性直接挂。

---

## 第二台 920B 实测补充（2026-11-16，fzf indexByteTwo 冒烟验证）

> 机型差异：920B 为 8 核 TSV110 微架构（openEuler 22.03 SP3 / gcc 10.3.1），与 920 V200（2×64 核 / gcc 12.3.1）PMU 与微架构均不同，数据不可跨机比较。

### P0-3 补充：920B PMU 事件清单（armv8_pmuv3_0）

可用：`instructions`、`cycles`、`cache-misses`、`stalled-cycles-frontend/backend`、`cpu-cycles`。
**不可用**：FMA 吞吐 / SVE 专用 PMU 事件（TSV110 无对应 SOG，perf list 无此类别）。
→ 打分函数在 920B 上只能依赖 cycles/instructions/cache-misses/IPC，SVE 吞吐类事件缺席。

### fzf indexByteTwo 微基准（n=1000, match@800, 钉核 core3, GOMAXPROCS=1, -count=6）

| 实现 | ns/op | IPC | 说明 |
|---|---|---|---|
| NEON（上游已有 arm64 实现） | 34.88 | 3.45 | 固定 32B 步进 |
| SVE 变体1（每迭代重建谓词） | 40.49 | 2.36 | 谓词重建在满载段是纯开销 |
| SVE 变体2（满载主循环+谓词尾） | 34.71 | 2.54 | 与 NEON 持平 |

短输入（n=10）：NEON 4.13 vs SVE 11.8 ns/op——**NEON 快 3 倍**。

### 关键经验（补充进 Skill 3 打分策略）

5. **字节搜索/带宽受限类内核默认交 NEON**：1000B 时 SVE 最多持平，100B 以下 NEON 快 3 倍；SVE 的谓词重建成本只有在大窗口、计算密集（非 cmp+break）算子上才能摊薄。SVE 候选仅在无 NEON 资产（路线 D 落空）且 profile 证明长输入占比高时生成。
6. **cache-misses 区分度低**：SVE 与 NEON 同算子 cache-misses 几乎相同（4.12M vs 4.16M），差异全在 IPC / 指令数——打分主判据用 ns/op，计数器只作归因，不进主判据。
