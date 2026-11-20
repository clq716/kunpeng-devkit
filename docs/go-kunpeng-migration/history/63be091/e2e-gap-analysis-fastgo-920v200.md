# fastgo 端到端复盘 + arm64 性能定式（合并版）

> 历史档案，来源为 `merge-duo@63be091`。下文保留当时的记录和建议。当前迁移中，已发现且可行的 SVE 路径仍须生成并在真实入口实测。

> 沉淀时间：2026-11-12/13（五轮 920B 真机验证后合并整理）
> 来源：`fastgo-codex-arm64-sve-word.zip`（14-patch 客户签收系列）与 920B 迁移成果的逐项对照。
> 结构：§1-§4 为历史复盘与决策经验；§5 为该项目提炼的实现定式，供阶段 4/5 按需参考。
> **适用边界**：本文件保留 fastgo 历史数据与项目名称。执行时先读[语料接入说明](../../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9-corpus-integration.md)；以下“写死/必须/禁止”只描述该案例约束，不覆盖当前项目源语义、用户方案、工具链和验证计划。noasmtest、TestSVE、ArchLevel、路径和签收包均是案例资产，不假定随 Skill 提供。

---

## 1. 核心教训：微基准收益 ≠ 端到端收益，SVE 也不是唯一武器

| 指标 | codex 签收版 | 首次 Skill 迁移 |
|---|---|---|
| Decompress 端到端 | **+49.18%**（239.5→357.2 MB/s，benchstat geomean，12-huffman-decode 步） | +0.8% |
| Encode 端到端累计 | **+93.66%**（LZ77 +54.99% → dynamic token 再 +24.95% → decode 后 +93.54%） | 持平~微降 |
| 内核微基准（首次迁移） | — | matchLen +142%、copyMatch +710%（但端到端几乎不动） |

**差距来源不是 SVE 写法**（双方 WORD 编码路线同族，均为"仅 SVE 用 WORD、标量/NEON 用助记符"），而是**内核选错了主攻方向**：

1. **DEFLATE 解码的真瓶颈是串行 Huffman 位流**，不是 copy/matchLen 数据搬运。首次迁移向量化了 copy 类内核（显眼但非瓶颈），端到端只拿到 +0.8%；codex 版把位读取器 + 双 Huffman 表驻留寄存器整体汇编化（`decode_arm64.s`，393 行 **NEON**，零 WORD，不依赖 SVE），一步拿到 +49.18%。
2. **压缩端主收益在 LZ77 整体汇编化**（`lz77_arm64.s` 3689 行：level1/2、双候选、4K/32K、SVE 仅用于长匹配一步），而非单个 matchLen 内核。
3. codex 版 87 条 WORD vs 首次迁移 215 条：**SVE 指令数量与收益不成正比**——大量收益来自 NEON 位操作与标量汇编，SVE 只用在宽度敏感的长匹配。

## 2. 可迁移的决策规则（写死进流程）

1. **开工前先跑端到端 profile**（perf/flamegraph 或分阶段计数），按"端到端耗时占比 × 可向量化程度"排内核优先级，禁止按"汇编里显眼的 SIMD 内核"排序。
2. **位流串行逻辑（Huffman/bit-reader）优先向量化**，即使它看起来"不可并行"——批量取位、多符号驻留寄存器、表预取都是已证实的 +49% 量级路线。
3. **指令集按瓶颈选**：定宽逻辑（位读取、token 打包）用 NEON 助记符（工具链原生支持）；宽度敏感的吞吐内核才用 SVE（须 WORD 时走路线 C'）。不要为用 SVE 而用 SVE。
4. **哈希类指令先查逐指令等价映射**（如 CRC32L→CRC32CW，见 go-plan9-asm 参考 §2.4），禁止凭"直觉语义不同"放弃硬件指令。
5. **每步以端到端 benchstat 出正式结论**，微基准只作淘汰依据；端到端负收益的内核保留运行期开关而非删除（token 反交织 -3% 案例）。

## 3. 四轮验证：标杆复现与稀疏回归发现（2026-11-12，920B：8 核 2.9GHz / openEuler 22.03 SP3 / gcc 10.3.1 / go1.16.15）

> 完整数据见该轮 `migration-verify-report.md`。

### 3.1 标杆在本机复现成功（跨机可信度确认）

- codex 三档 geomean（48 项基准，-count=6，taskset+GOMAXPROCS=1）：NEON **-31.45%**、SVE **-37.76%**（vs 纯Go）。与 §1 首轮方向一致且本机收益更大，属跨机正常差异。
- 稀疏解压：codex **+180%** vs gostandard（116.6µs vs 326µs，~8990 MB/s），历史 +161.8% 同量级复现。**codex 包可直接作为跨机对标基准**。

### 3.2 稀疏回归在本机复现且加重 → 升级为 P0 门禁项

- 迁移版 InflateSparseData：3,675,733 ns/op（~285 MB/s），**-91.2% 吞吐 vs gostandard**（历史 -62.7%，本机更重），比 codex 慢 **31.5 倍**。
- 根因在源码坐实：`lz77_arm64.go` 注释明确记载错误判断"x86 CRC32L has no polynomial-equivalent…"→ 放弃硬件哈希走标量 hash4 乘移位；codex `lz77_arm64.s` 用 12 处 `CRC32CW` + 全量 NEON 位流解码。
- **新决策规则（写死）**：guide 的 bench 正则 `^Benchmark(Encode|Decode)$` 测不到该回归；**任何 DEFLATE 类迁移的验证清单必须显式包含稀疏数据基准**（如 `InflateSparseData`），否则验证不完整。稀疏输入使标量哈希/逐字节路径被高频命中，是哈希误判类缺陷的放大器。

### 3.3 迁移版端到端差距（路线 D 移植前量级预期）

| 对比 | geomean(ns/op) |
|---|---|
| 迁移版 vs codex 纯Go(v0) | 仅 -3.63%（SVE 内核收益被串行瓶颈稀释，§1 结论再次复现） |
| 迁移版 vs codex NEON(v1) | codex 快 33.94% |
| 迁移版 vs codex SVE(v2) | codex 快 40.02% |

B/op 与 allocs/op 两版完全一致（无内存漂移）→ 差距纯在内核实现，路线 D 移植可直接归因。

### 3.4 环境备注（跨机迁移时注意）

- 旧机记忆库记录的 DevKit 离线包路径（`/home/docker_data/overlay2/...`）与 `/usr/sbin/devkit` 在本机均不存在——**记忆库中的路径型经验跨机不可复用，需逐项重验**；Go 离线包在 `/home/xiaozz/go1.16.15.linux-arm64.tar.gz`（两台机同路径，可用）。
- 本机 gcc 10.3.1（另一台验证机 12.3.1），`-march=armv8-a+sve` 生成 WORD 编码不受影响。
- 离线机无 benchstat 二进制且不能 `go install`：用本地脚本替代（中位数 + 传播度显著性近似），或从旧机拷贝二进制。

## 4. 五轮：路线 D 移植后的稀疏残余差距与二次修复（同一台 920B）

> 背景：路线 D 整体移植 codex 14 个 arm64 文件后，48 项端到端 geomean 已与 codex 持平（-1.10%），但 `InflateSparseData` 仍比 codex 慢 39.6%（162.8µs vs 116.6µs）。

### 4.1 根因：decode.go 热路径被"看似更优"的 Go 层钩子拖慢

- 解码核心 `decode.go` 中 codex 使用直接调用 `copy()` / `byteCopy()`；迁移版引入了 `copyBytesFn` / `byteCopyFn` **函数变量钩子**（意图：让 SVE 内核在 init 时替换之），所有 Go 回退路径的字面量拷贝与回引用拷贝都要多付一次间接调用 + 闭包开销。
- 稀疏数据解压大量命中 `decodeHuffmanLargeLoop` 的 Go 回退路径（asm 入口在 `outBufferSlop`/`inBufferSlop` 之外的尾部块），这些路径上钩子的间接开销被高频放大 → 39.6% 差距。
- **注意 asm 主路径不受影响**（`decode_arm64.s` 两版 md5 完全一致），这解释了为什么 48 项端到端已持平而稀疏基准仍落后——差距只在 Go 回退路径。

### 4.2 修复方式与结果（二次迁移）

- 修复 = **放弃 flate 层 SVE 拷贝钩子**：删除 `compress/flate/sve_arm64.go/.s` 及其测试（5 个文件），`decode.go` 直接替换为 codex 版（直接调用 `copy`/`byteCopy`）。deflate 侧 SVE 资产保留不动。
- 正确性门禁全绿：build / vet / noasmtest / TestSVE 全套 / 全包测试 / -race。
- **稀疏解码：162.8µs → 115.8µs（中位数）**，与 codex 116.6µs 持平（快 0.7%，在噪声内），vs gostandard +176%（2.76x）。
- 端到端三档（-cpu 1，与 codex 同口径）：
  - v2(SVE) vs codex v2：**-2.16%（快于 codex）**，单项最差仅 +1.6%（1e4 小缓冲场景，噪声量级）；Encode/Huffman 系列快 5-13%。
  - v0/v1 vs codex：+6.5% / +18.2% —— **这两档落后是预期的**：codex 树含 V1/V2 两套 LZ77 汇编分级调度，本树按"已签收资产整体搬运"原则只带 V1+SVE 路径，NEON-only 档位少了 `lz77Asm*V2`。此差距不构成回归（各档 vs 自身 v0 仍是 -23.95% / -42.84%）。
  - 复测口径教训：go1.16 默认 `-cpu` 会带 GOMAXPROCS 后缀导致 benchstat 名字失配；**必须 `-cpu 1` 且对齐 codex 原始跑法**。

### 4.3 新增决策规则（写死）

1. **禁止在解压热路径加函数变量钩子**（copy/hash 类"可替换内核"抽象）：Go 1.16 无内联闭包优化，间接调用在稀疏/小包场景可放大到 20-40%。跨架构搬运已签收实现时，**钩子抽象本身就是性能回归源**——直接调用 + 编译期 build tags 分发才是对的。
2. **"移植后微基准领先的内核"若挂在回退路径上，端到端反而变慢**：判断一个钩子是否值得保留，必须跑稀疏基准（见 §3.2 规则），稀疏输入是回退路径开销的放大器。
3. **对照口径必须逐参数对齐**（-cpu、-count、benchtime、LEVEL_HINT），否则 +15% 量级的假差距（本例 -8 核 vs 1 核口径差）会掩盖真实 ±2% 内的结论。
4. 分级调度缺失（只带 V1 不带 V2 NEON 内核）造成的档位差距要在报告中显式声明为"预期差距"，不要当作回归追修。

---

## 5. arm64 性能实现定式（从 codex 已签收实现提炼；写新内核前必读）

### 定式 1：分发用"编译期 build tags + 运行时档位门"，禁止热路径函数变量钩子

```go
// ✅ 定式：build tags 选文件，ArchLevel 选档位，直接调用
//go:build arm64 && !noasmtest
func decodeHuffman(...) {
    if cpu.ArchLevel >= 1 && len(output)-written > outBufferSlop && ... {
        written, errno = decodeHuffmanAsmArchV1(...)  // 直接调用
        ...
    }
    return decodeHuffmanLargeLoop(...)  // Go 回退，直接调用
}

// ❌ 反式：函数变量钩子（根因与实测数据见 §4.1/§4.3）
var byteCopyFn = byteCopy   // init() 里替换 → 每次拷贝多一次间接调用
```

- 分发三要素：**build tags 定架构、ArchLevel 定档位、直接调用定路径**。
- 若必须保留运行期开关（负收益内核），放在**冷路径**或用布尔变量 + if 包住直接调用，不用函数变量。

### 定式 2：asm/Go 分工契约——"asm 做稳态，Go 做边界"

codex 所有 asm 入口遵循同一契约：

1. **Go 侧预检查**：缓冲余量（`outBufferSlop`/`inBufferSlop`）+ 档位，不满足直接走 Go 路径。
2. **asm 只处理稳态主循环**：整块字面量 run、完整距离码匹配；遇到 end 符号、畸形输入、缓冲尾部**提前返回**，不硬扛。
3. **errno 整数协议**：asm 返回 errno（0=完成、1=输入尽、负数=各类错误），Go 侧 switch 映射成 error，禁止 asm 内部调用 Go 运行时。
4. **尾部留给 Go**：`output[:len(output)-outBufferSlop]` 截断传入，asm 永远不会写越界，Go 负责收尾。

该骨架适用于此类分段编解码器；其他函数先保留其原签名、返回/错误协议、边界和 ABI，不能直接改成 errno 或 Go 收尾接口。`-race` 和对拍不能替代汇编访存及状态合同核查。

### 定式 3：指令集按瓶颈选，不按"显眼程度"选

| 瓶颈类型 | 指令集 | 写法 | 实测证据 |
|---|---|---|---|
| 串行位流（Huffman/bit-reader） | NEON 定宽 | 原生助记符 | decode 汇编化一步 +49%（§1） |
| 定宽逻辑（token 打包、批量取位） | NEON | 原生助记符 | — |
| 宽度敏感吞吐（长匹配 copy/compare） | SVE | 本案例上游 go1.16.15/1.24.6 所测形式走 WORD；其他实际分支按 P0-1 核查，不排除 openEuler 命名支持 | 仅在宽度收益处用，数量与收益不成正比（§1 条 3） |
| 滚动哈希 | CRC32CW（需 FEAT_CRC32） | 原生助记符 | lz77 主收益来源（§3.2）；**先查逐指令等价映射再判断"语义不同"** |

- 判断法即 §2 规则 1：端到端 profile 按"耗时占比 × 可向量化程度"排优先级；位流串行逻辑优先级最高。

### 定式 4：LZ77 类内核分级调度（档位 × 窗口两维）

```go
if cpu.ArchLevel == 0 || !cpu.ARM64HasCRC32 {
    return lz77(...)                       // 纯 Go
}
if cpu.ArchLevel >= 2 {
    // V2 内核（SVE 长匹配一步到位）
} else {
    // V1 内核（NEON + CRC32CW 哈希）
}
// 内部再按 windowLevel==12 分 4K/32K 两路
```

- **CRC32 独立于 ASIMD/SVE**，必须单独探测（`ARM64HasCRC32`），不能挂在 ArchLevel 下。
- 安全边界常量（`safeLZ77Boundary=4`）随内核版本走，禁止跨版本共用。
- 长匹配只在 token 预算能完整收尾时才留在 asm，否则回 Go——避免 mid-match 状态撕裂。

### 定式 5：验证闭环（每轮迁移的固定动作序列）

1. **正确性门禁**（顺序固定）：`go build` → `go vet` → `-tags noasmtest` 对拍 → TestSVE 全套 → 全包测试 → `-race`。
2. **性能三口径**：参数逐项对齐标杆（见 §4.3 规则 3）。
3. **稀疏基准必跑**（根因见 §3.2/§4.3）：`^Benchmark(Encode|Decode)$` 正则测不到回退路径回归。
4. **残余差距二分定位法**：对热路径所有文件逐个 diff；**md5 相同的文件直接排除**，第一个语义差异即为嫌疑点（本例：asm 全同 → 锁定 decode.go 钩子）。
5. 结论只认端到端 benchstat geomean；微基准只作淘汰依据（§2 规则 5）。

### 定式 6：迁移工程的诚实报告规范

- 路线 D（整体搬运已签收资产）与自研翻译要**分开声明**——打平标杆证明的是验证体系，不是翻译能力。
- 刻意不搬的资产（如 V2 NEON 内核）造成的档位差距，报告里写"预期差距 + 原因"，不当回归追修（§4.3 规则 4）。
- 每轮修复必须回答三个问题：改了什么、为什么（根因证据）、门禁数据在哪。
