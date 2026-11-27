# 普通 Plan 9 的语义匹配与算子迁移

适用于阶段 3 已确认的普通汇编及其直接 Go 宿主。以下命令中 `SKILL_DIR` 是主 Skill，`WORK_DIR` 在原始源码区域外，`PROJECT_ROOT="$WORK_DIR/source"` 指向本轮临时源码树。选取的 `ASM_FILE` 和 Go 宿主均来自该树。一个工作目录中的图对应一次显式选取的源码集合。

avo 生成源的内核在用户选择 avo 生成路线时不进入本流程（见 [avo 生成链迁移参考](../source-migration-scan/references/avo-generation.md)）；选择算子匹配路线的 avo 内核与全部手写 Plan9 内核均按本文执行。

政策基线：性能优先与候选生成要求见主控「核心原则」；入口路由与交付形态见 4.2.2 的普通 Plan 9 段。本文档描述执行过程。

按场景阅读（Plan 9 参考库唯一导航，参考库位于 `source-migration-scan/references/plan9/`）：

- 判断入口路线、P0 门禁、内核分派 → 本文档「SIMD 前置门禁（P0）与内核分派」
- 多档位源档选择与目标阶梯 → [isa-tier-dispatch](../source-migration-scan/references/plan9/isa-tier-dispatch.md)
- 生成候选 → 本文档「匹配、补证和生成」；WORD 编码核验 → [go116-word-encoding](../source-migration-scan/references/plan9/go116-word-encoding.md)；三库未覆盖 → 跳过并入库 backlog（见回炉判据）
- 写内核手法 → [arm64-performance-patterns](../source-migration-scan/references/plan9/arm64-performance-patterns.md)；通用 ABI 与风险 → [Go Plan9 汇编迁移参考](../source-migration-scan/references/plan9/go-plan9-asm-amd64-to-arm64-reference.md)
- 维护算子资产 → [operator-libraries](../source-migration-scan/references/plan9/operator-libraries.md)；查指令语义 → [mapping 语料](../source-migration-scan/references/plan9/go-plan9-amd64-arm64-mapping.md)
- P0 实验复跑 → [p0-experiments](../source-migration-scan/references/plan9/p0-experiments.md)；外部权威查证 → [external-isa-references](../source-migration-scan/references/plan9/external-isa-references.md)

## 阶段 4 生成图和盘点规则

盘点以实际入口为单位检查可达区域，包括已有 ARM64 或纯 Go 路径的入口；`--amd64`/`--arm64` 选取输入文件时按 `EXCLUDED_DIRS` 排除非源码目录（版本库元数据、AI 智能体目录、IDE 状态与依赖缓存，见[原始源码隔离与补丁交付](migration-workspace.md)）。完成 DevKit 扫描后，准备与项目 Go 分开构建的提取器。默认 `vendor/`（随 Skill 内置）供应 gasm-sdk、`--goproxy` 默认走国内可达镜像；离线环境按 [离线依赖预检](offline-dependencies.md) 用 `--build-go` 指向预下载的 go1.27.3 工具链 tarball（也可在 `WORK_DIR/build/plan9-cfg/cache/modules` 预放模块与工具链缓存）。已有本版提取器可直接传给运行入口。

> **提取器准备失败必须升级，禁止静默降级（硬约束）**：`prepare.py`/`run.py` 返回 `status=unavailable` 或提取器缺失时，**不得**绕过算子/三库流程改走手动匹配路线续跑。必须按「子 agent 待确认项输出契约」写入待确认项（选项：按 [offline-dependencies.md](offline-dependencies.md) 预下载工具链后重试 / 指定可用 GOPROXY 镜像重试 / 用户显式确认放弃库匹配路线并接受识别质量降级）。历史上该失败被静默降级后，本轮产生 14 处识别缺陷——网络问题不得转化为质量问题。

```bash
S="$SKILL_DIR/scripts"
mkdir -p "$WORK_DIR/reports"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO"
CPG="$WORK_DIR/cpg/cpg.json"
python3 -B "$S/plan9_pipeline.py" coverage > "$WORK_DIR/reports/rule-coverage.json"
python3 -B "$S/plan9_pipeline.py" match --cpg "$CPG" > "$WORK_DIR/asm_graph/matches.json"
```

重复 `--amd64`、`--arm64` 纳入可达的直接符号目标。使用与所分析源码一致的 `--tags`、`--amd64-level`、`--cgo`。源构建条件不同时分别出图。`--amd64-level` 对应构建时 `GOAMD64`，运行时特性和函数值分派从 Go 宿主确认。输出保留 cfg.json 与 cfg.md。生成时会重读汇编和已选 Go 宿主并核对摘要；源码树迁到其他路径时传 `generate --source-root "$PROJECT_ROOT"`。cpg.json 中的图、区域和 Go 声明分别保留源码坐标、摘要、活跃状态及未解析项。在完整函数中核对循环入口、零次迭代、尾部、返回值和宿主可观察的中间写入。

覆盖清单中，kernels/regions/test_suites 是原资产索引。operators.families 连接算子到其 function/region 实现，structures 与 atomic_blocks 分别记录宿主结构和指令片段。atoms 按稳定的 CSV ID 保留具体形式、父条件和目标展开。has-executable-forms 只覆盖 forms 所列的操作数形态，implementation-gap 是仍待实现的 D/E 项，corpus-gap 是语料未给足通用转换条件的 U 项。某个宽度、前缀或地址形式未列出时，继续记录缺口。助记符族简称单列为 family_names_without_encoding。整函数、局部块、宿主结构和原子展开分别登记。原子命中的 source_effects 列出读写、访存、未定义 flags 以及到达其消费者的定义使用边，生成时另行绑定目标寄存器和仍活跃的 flags。旧的语料关联和模板验证摘要用于溯源。

清单的 `library` 段是[三库架构](../source-migration-scan/references/plan9/operator-libraries.md)审计：`atoms/atoms.json` 原子库、`operators/<family>.json` 算子库（契约 + 识别 pattern + 形状变量/约束/生成参数）、`optimizations/`（kernels.json/regions.json 模板）构成的算子优化库，并给出每族的 pattern 数、三档实现有无和契约一致性。已入库 family 的识别默认先走声明式引擎（`plan9_pipeline.py match --engine default|legacy|library` 可切换）；引擎提案携带 `bindings`（形状变量）与 `derives`（生成参数），后者经模板 `consumes` 声明自动装配进生成绑定。引擎回归（双引擎差分与识别语料）不属于 Skill 内容，Skill 内不维护。识别引擎只产出提案，准入仍由本节的补证与验证规则裁决。

单指令原子从 CPG 指令的有序 `operands` 绑定寄存器、立即数或地址，并与该节点保留的源码拼写核对。生成使用同一组绑定条件，候选的 `source_operands` 可追溯到对应的指令 ID。旧图出现立即数符号矛盾或将寄存器记成符号时，用本版提取器从原源码重新生成图。命令行用文本查询某条语料时，得到的是规则和适用条件；应用时仍需要源图证据。

**Go 指针字段写回。** 用新版提取器从当前源码重新出图。根据 Go 声明的 `gc_pointer_slots` 与汇编中的地址数据流核对写入目标。图中的 `gc_pointer_writes` 指定受影响的字段。选择原子、算子或融合之前，将对应写入移出汇编替换范围。汇编返回可审查的整数进度，Go 宿主在所有相关出口更新带指针字段。例如解码器返回 `consumed`，Go 在分派错误或进入尾部前以其更新 `state.input`。解码热循环、输入游标和纯数值状态可留在汇编。将安全的宿主写回和边界依据写入 recipe 的 `host_evidence.gc_writeback`。已标出的直接写入仍须移出汇编，说明文字不能解除该限制。字段布局或地址来源未知时，核查实际类型和偏移后再迁移写入。

每个计算块在块索引的 `region_match` 声明契约族、必需事实和 ISA。整函数索引通过 `semantic` 或函数族映射关联契约。用源图核对契约和接管范围后，按模板 ID 读取目标实现，整函数在生成时只加载并校验所选模板正文。映射语料 ID 用于追溯具体原子形式、适用条件和目标展开。阶段 5 按已匹配的契约选择项目用例。

查表和写回的图查询检查访存方向、位宽及地址操作数。例如，两级查表先按字节读取索引，再用该值按 4 字节比例读取 uint32 表。引用同一基址、出现相同指令名或存在 may_alias 边，都还需要数据流、边界和输出证据才能接管区域。

AVX 编码入口从新版提取器重新出图。以指令的 `lane_effect` 核对有效掩码位、未激活 lane、跨 lane 的来源和 VSIB 访问。检查 gather/scatter 的掩码更新、故障时的部分完成，以及散写地址重叠时的次序。原子展开仅用于满足相应访存和活跃状态条件的具体形式。

`vector-byte-lookup` 识别全活跃掩码下的字节零扩展、uint32 查表与连续写出，复用现有标量和 SVE 查表模板。生成器按源 lane 数设定固定长度，宿主按匹配记录绑定原读写地址并证明表范围、无可观察的部分访存及输出不重叠。带位写出的 AVX 编码循环通过 `vector-encoder-producer` 召回单表或双表算子。若记录仍含 `graph-ordered-bitstream-writer`，须补齐写入顺序、重叠、容量退出、消费量和残留位的图证明后才能整段替换。

字节等值计数和有界首差扫描共享 CPG 的定义使用、分支和循环边。区分两者要追到可观察结果。计数须消费全部有界输入，每个等于目标的字节恰贡献 1；首差须在第一个不等位置退出，全部相等时给出界长。读取 `result_flow` 的 `comparisons`、`branches`、`writes` 和 `kind`，再核对 Go 声明、结果槽或输出指针。两者均复用现有标量、NEON、SVE 区域模板。只有指令线索时，`graph-observable-result` 表示尚缺机器可核对的结果流，手工补证可用于已识别区域的长度和宿主前提。

遇到守卫下的独立循环臂，检查 `coverage.entry_guard`，保留守卫和另一条路径。通过 `out *int` 写回时，仅接管计算区域；按 `result_flow.pointer_loads` 和 `coverage.host_exits` 保留输出地址的装载、寄存器复制，以及消费结果的最后一次写回。若地址寄存器跨块活跃，绑定时将其对应的 ARM64 寄存器列入 `live_registers`。分段首差扫描还应补齐 `both-readable-for-n` 和源实现需要的长度位宽条件。

### 循环内的首差与有序编码

`coverage.kind=guarded-prefix-window` 复用 `bounded-first-difference`，支持 16、32、64 字节的源比较块。对每个 `match_id`，在 `proofs.json` 的 `obligations` 下登记下列两项证据。

- **`readable-complete-chunks`**。从 `facts` 读取两侧基址 `a/b`、`cursor`、`last_start` 和源块宽 `source_chunk_bytes`。根据入口守卫、游标和上界的定义、Go 调用点的切片或缓冲区长度证明 `0 <= cursor <= last_start`，且两侧从 `cursor` 至 `last_start + source_chunk_bytes` 的区间均可读，右端为开区间。核对偏移计算不会回绕。外层已比较过一段前缀时，沿用其确定的起点。
- **`retained-guard-and-replay`**。引用 `coverage.entries/exits/resume`、原守卫和失配结果消费者的节点。ARM64 宿主在原守卫通过后进入候选，并保留等价的块比较、失配出口和短输入及尾部路径。候选只扫描向下取整到源块宽的 `last_start - cursor` 字节。将匹配量按同一块宽向下取整后推进游标，重放首个失配块或最后一个完整块，恢复精确游标、掩码、flags 及外层活跃值。

组件 `prefix_window.source_registers` 用 `facts` 中四个源寄存器的实际名字作键，绑定对应的 ARM64 寄存器。将 `replay_label` 指向同一目标 `TEXT` 中保留的块比较入口，按 `coverage.live_in/live_out` 核对活跃状态与候选临时寄存器。两项依据齐备后交给现有生成器。

| 契约族 | 源图和宿主需要证明的事实 | 候选接管的结果 |
|---|---|---|
| `packed-fields-extract` | 同一无符号 32 位值的低位掩码与逻辑右移互补，切分位置来自源图 | 两个零扩展字段，可选标量、NEON、SVE |
| `bounded-code-concat` | 第一段在低位，第二段按第一段的长度左移。码字高位为零，两个长度之和最多 32 位 | 合并后的码字和长度，可选标量、NEON、SVE |
| `bitstream-append-lsb` | 按输入顺序追加，恰满 64 位时保留，溢出时有 8 字节容量才提交小端整字 | 标量写入，返回消费量、写入量及残留状态 |
| `table-code-encode` | 每个字节按比例索引 32 位表项，拆出码字和长度，再进入上述有序写入循环 | SVE 查表及拆字段，标量顺序写出 |
| `packed-token-encode` | 从 32 位 token 拆出两级索引与附加位，用两张表和各自长度生成同一个有界码字 | SVE 查表及合码，标量顺序写出 |

复合编码的匹配须追到 writer 的输出地址、容量检查、输入进度和残留字。宿主按当前具体形式核对表长、字段布局、别名、长度约束及返回绑定。生成器从 CPG 绑定码表低位宽度和 token 的两个连续索引宽度；双表首版支持距离表项按 16 位码字、8 位附加位数、8 位长度拆分。组件通过 `bindings.fallback` 绑定同一目标 `TEXT` 中保留的标量入口。超宽时从整个未提交批次按原状态续跑，容量不足时按已消费位置退出。向量临时存储须为宿主私有，容量须覆盖模板所需空间。相邻循环融合仍使用 `fused-sve`；这里的混合实现直接选择命中记录列出的块模板。表布局或提交策略不符时保留原实现。

### AVX 编码写出等价性

对 `vector-encoder-producer` 的单表和双表命中，从 `facts.writer_stores` 沿定义使用边回溯写地址、值与掩码，沿 CFG 追到正常返回和提前退出的状态写回。以同一输入编码序列和初始写入状态比较源实现与候选。

- **散写重叠**。把每个活跃 lane 的存储展开为小端字节区间，按源指令定义和可证明的写入次序求每个可观察字节的最终值。核对未写区域仍保持原值。候选缩窄或省略尾部宽写时，须证明这些字节处于私有空间，且后续读取或调用方均不可观察。遇到无法判明的地址重叠、可见的中间写入或故障时部分提交，保留原写出逻辑。
- **容量与进度**。逐出口记录长度及容量守卫，含整批所需空间和宽存储要求的额外可写空间。核对同一容量下实际消耗的是哪个输入前缀，区分输入字节、token 数和输出字节。若新内核接管范围更小，保留原宿主守卫，并在确切的未提交位置续跑，比较真实入口的最终结果。
- **残留状态**。在各出口比较 `(已消费输入数, 已写入字节数, 残留字, 残留位数)` 与可观察输出。沿进位依赖核对 LSB-first、恰满一字的提交时机，以及跨字后保留下来的位。用容量恰足/差一字节、恰满一字和跨字三个边界检查证明覆盖。

上述等价性由图匹配确认。存在 `graph-ordered-bitstream-writer` 时，整段候选保持待验证。已独立证明的查表子区域可单独生成候选。

### CRC32C 与相邻窗口哈希

- **等价指令迁移。** x86 寄存器形式的 `CRC32L` 复用 [V45 原子与 `crc32c-word`](../source-migration-scan/references/plan9/go-plan9-amd64-arm64-mapping.md#kr27) 生成 ARM64 `CRC32CW`。核对低 32 位初值、4 字节输入顺序、无隐式取反、结果零扩展和 flags 保留。内存源先核对原访问范围与读取时机。目标分派单独检查 CRC32 能力，并保留适用的回退。
- **更换哈希算法。** 乘法哈希改为 CRC32C 按新算法候选登记。先从宿主证明哈希用于筛选候选，命中后仍比较实际输入，并核对桶索引范围、覆盖旧表项的规则及对外输出约束。匹配选择允许变化的项目，用解压往返、压缩体积上限和端到端吞吐验收。要求输出逐字节一致的入口按原契约比较。
- **相邻窗口算子候选。** CPG 中有相同基址及连续偏移时，核对从一次加载提取相邻窗口、预计算后续哈希的可行性。记录加载宽度和可读边界、窗口偏移与字节顺序、循环携带的游标和哈希、查表与写回次序、命中或尾部或容量退出时哪些值要重算。已证明的区域可在宿主配方组合 CRC32C 原子与项目循环逻辑。同次改动中的 literal 合并、token 格式、直方图和续跑状态由项目配方负责。
- **独立比较。** CRC32C 哈希和预计算流水属于标量优化，可与公共前缀的 NEON 或 SVE 路径组合。按同一入口和输入分别比较哈希算法、相邻窗口流水和前缀实现，固定其他条件。

## 阶段 4 优先选用源向量版本

> 同一入口存在多档位（GOAMD64 变体 / `ArchV<n>` 命名 / 档位分发）结构时，先按 [isa-tier-dispatch.md](../source-migration-scan/references/plan9/isa-tier-dispatch.md) §2 用 `plan9_tier_select.py` 机械排序并只深读被选档位；本节保留契约核对、代表性负载与登记要求。

同一实际入口有可达的 AVX、AVX2、AVX-512 等向量变体时，核对其与入口契约等价，并优先用实际向量工作区域作为 SVE 候选的源参考。核对构建选中、CPU 分派和输入守卫。直接调用可查看 CPG 的 Go 调用和控制依赖，函数值分派要追到赋值和调用点。只有符号声明或尚未解析的分派时，补查构建条件与宿主调用。

按代表性负载、实际向量计算区域和等价性证据选参考。核对向量结果的使用点、有效 lane、掩码和异常访存、尾部、写入顺序、退出和续跑状态。遇到标量 VEX 形式或向量寄存器暂存时，继续查实际并行计算。AVX2 路径若更容易保持语义和覆盖代表性负载，可以优先迁移该路径——与 isa-tier-dispatch §2 的语料 E 覆盖默认链一致（E 覆盖并列时 agent 可按语义保持难度显式降档，在 `source_changes.txt` 登记理由）。SVE 按目标向量长度及谓词处理批次，固定长度特化须有相应守卫。没有源向量版本的入口仍可从源图发现可向量化的区域。

在 `$WORK_DIR/reports/source_changes.txt` 按入口和候选代次登记所选源符号、指令范围、实际分派证据、合并覆盖的其他源符号及契约等价依据。保留各源符号的作用域、适用回退和未迁移的原因。候选 recipe 的 `reference` 引用对应记录和差分对照，`dispatch` 记录目标 CPU 能力、输入守卫及回退。验证范围覆盖各源路径的可观察行为，也覆盖共用目标实现时各自的入参和守卫。

## SIMD 前置门禁（P0）与内核分派

> 适用于含 SIMD 指令（SSE2 及以上）的手写 Plan 9 入口；标量汇编入口跳过本节直接走「匹配、补证和生成」。性能优先全局约束自动触发（见主控「核心原则」），不经用户确认。

门禁三实验（未通过前禁止生成 SVE/NEON 候选；详细步骤见 [p0-experiments.md](../source-migration-scan/references/plan9/p0-experiments.md)，更换机型必须复跑，微架构/VL 不同的历史数据不可迁移）：

| 编号 | 实验 | 决定的东西 | 执行时机 |
|------|------|-----------|---------|
| P0-1 | 工具链 SVE 汇编能力：候选工具链上手写最小 SVE Plan9 函数（`whilelt`+`LD1W`+`ADD`）编译运行通过 | 候选产物形态与语法标准（见工具链路线表）；结果回写阶段 1 环境报告的 Go 版本决策 | 本阶段，可与 P0-3 并行 |
| P0-2 | 抢占安全：多 goroutine 并发压测 SVE 函数（开 GC、异步抢占） | 候选安全约束；是否需要 `GODEBUG=asyncpreemptoff=1` | 静态核查本阶段；压测在阶段 5 |
| P0-3 | 硬件勘察：`/proc/cpuinfo` 的 `sve` 标志、RDVL 实测、perf PMU 可用事件清单 | 择优打分事件表；SVE 相对 NEON 收益上限 | 本阶段，按目标机每轮实测 |

历史校准：首轮已在鲲鹏 920 真机验证——go1.16.15/go1.24.6/go1.26.11 均无 SVE 助记符（WORD 编码可行；1.27 需 GOEXPERIMENT=simd）、32×2000 轮抢占压测零错误、VL=256bit；历史数据不可迁移。

工具链路线表（P0-1 的结局；通过哪条路线，语法标准就按哪家的写，禁止混用）。openEuler Golang 分支不在路线表内：实际项目无落地，不考虑。

| 路线 | 适用条件 | 候选产物形态 |
|------|---------|-------------|
| B. 上游 Go 原生 SVE 助记符（go1.26.11 实测稳定线仍无；1.27.3 需 `GOEXPERIMENT=simd`，默认未开启；语法按上游 `arm64sveenc.s`，即 `plan9_sve_syntax.py` 的 `go-simd` 方言）；调用须 `env -u GOROOT`（宿主 GOROOT 泄漏会串工具链，实测致编译失败） | 项目工具链开启后 P0-1 探针通过 | 常规 `.s` 文件，SVE 指令直写；`plan9_emit` 逐条探针，未通过的形式落 WORD |
| C. sve-as 生成 opcode 字节，以 WORD 常量嵌入 `.s`（klauspost/reedsolomon 生产先例） | 官方 stable 工具链且不能等 | 字节码嵌入的 `.s` + 生成脚本 |
| C'. **gcc + objdump 提取编码（实测推荐，当前常态路线）** | go1.16~1.26 实测均无 SVE 助记符（go1.16.15/go1.24.6/go1.26.11 实测报 unrecognized，GOROOT arm64 指令表无 SVE） 的官方工具链；本机 gcc 支持 `-march=armv8-a+sve` | 同 C，编码由 binutils 权威生成、三重校验，见 [go116-word-encoding.md](../source-migration-scan/references/plan9/go116-word-encoding.md) |

失败回退：P0-1 无可用路线或 P0-3 确认目标机无 SVE → 回退常规流程（手写 arm64 NEON 汇编或纯 Go 回退），`fix_history.txt` 记录回退原因，不强行继续 SVE。

### 内核类型 → 候选分派矩阵（写死，未覆盖类型升级用户）

> 背景：历史实测证明"逐内核翻译现有 SIMD 汇编"即使全部择优成功，端到端也只有 +0.8%——被翻译的不是端到端瓶颈。先做端到端 profile（阶段 5 产物或项目已有 benchstat），再分派；无 profile 时按"该内核在 amd64 全量汇编中的占比 + 是否串行位流依赖（见矩阵检测属性）"静态预估，端到端占比 <5% 的内核只做记录不投入转换。

**匹配总则**：矩阵按**检测属性**匹配，"内核类型"名只是示例标签——属性描述与本行示例冲突时以属性为准。属性可从源图/CPG 静态识别：循环携带依赖边、位宽操作指令族、访存形态、cmp+提前退出结构。属性不落任何一行 → 升级用户。"历史实测"数字是校准时机型/项目证据，不作为规则常量复用；换机换源按「阶段 5 及 6」复测。

| 内核类型 | 特征 | 路线 | 依据 |
|---|---|---|---|
| 串行位流内核（循环携带逐位/逐字节状态依赖，主干不可并行；示例：Huffman 表解码、bit-reader、token 打包） | 串行依赖、定宽数据、寄存器驻留表 | **NEON 候选**，禁走 SVE | 历史实测：此类内核汇编化后端到端大幅提升；工具链事实：NEON 助记符原生支持，无 WORD 维护成本 |
| 哈希/校验指令（CRC32、Adler 类） | 单指令硬件原语 | **逐指令等价映射**（CRC32L→CRC32CW 等，见 plan9 参考 §2.4），禁改标量 | 详见 plan9 参考 §2.4（含"多项式/字节序不同"误判教训） |
| 变长批量吞吐内核（变长比较/拷贝、大块 gather/copy，批次宽度由输入分布决定；示例：LZ77 长匹配） | 数据并行、宽度可变收益 | **SVE 候选（路线 C'）** | VLA 一次覆盖未来机型 |
| 查找表/散列桶遍历（gather/scatter） | 不规则访存 | 谓词化 ld1w/st1w | 实测验证路线 |
| 标量敏感/控制密集（跳转表、启发式） | 分支为主 | **保持 Go**，不动 | 向量化收益为负 |
| 定宽宽乘内核（AVX2 源含 vpmuludq 类零扩展宽乘，32×32→64 无 SVE 单指令对应物） | 位宽乘依赖链长、SVE 需 sel+谓词 mul 模拟 | **NEON 候选（umull/umull2 位宽乘）**，禁走 SVE | 历史实测（鲲鹏 920，PMU 硬计数器）：NEON IPC 1.99 vs SVE 1.09，后端停顿 64.7% vs 80.7%，NEON 稳定快 21%——归因：指令集能力差异，非写法可修；复测要求见「阶段 5 及 6」 |
| 短窗口带宽受限内核（一次比较即提前退出的扫描；示例：memchr/index 类 cmp+break） | 短输入为主、每窗口一次比较提前退出 | **NEON 候选**，已有 arm64 资产直接复用；仅 profile 证明长输入占比高时生成 SVE 候选 | 历史实测（鲲鹏 920）：100B 以下 NEON 快 3 倍，1000B 最多持平——谓词重建成本只有在大窗口、计算密集算子上才能摊薄；复测要求见「阶段 5 及 6」 |
| 已有 arm64 参考实现（NEON 或 SVE） | 项目内或关联仓库存在验证过的 arm64 汇编，且未命中上方内核类型行 | **SVE 转换（路线 C'）**；参考实现仅作数据流参照与真值对照，不整体搬运 | 参考实现降低数据流理解与真值构造成本，但仍按多候选生成、实测择优交付，不复制粘贴式搬运 |

矩阵纪律：矩阵已覆盖的内核**不再逐项提问**；未覆盖或 profile 与静态预估矛盾时，随阶段 3 迁移范围确认一并追加提问。全部候选择优完成后必须汇报**端到端 benchstat**，禁止只拿微基准交付。

**路线列 ≠ 生成授权**：矩阵的"路线"列只是 ISA 方向预置；生成授权仍受「三库未覆盖处置」与回炉桶 4a/4b 约束——某行（如串行位流→NEON）命中但优化库/配方未覆盖该内核时，按桶 4b 跳过并登记 backlog（两现原则），**不因矩阵给了路线而转为库外手写**。

## SVE/NEON 候选生成约束（写死，不可协商）

适用范围：amd64 Plan9 汇编，SSE2 及以上任意 SIMD 代际（SSE2/SSE4.x/AVX/AVX2/FMA3/AVX-512）。Go amd64 基线是 SSE2，stdlib 与历史内核多为 SSE2 写法 + 运行期特性分发，纯 AVX 起手是少数——识别输入属于哪一代后按同一流程转换。真值基准：原始 amd64 内核在同代指令集上的输出。

1. **必须使用 VLA（向量长度无关）范式**：`whilelt` 谓词驱动循环 + `incw`/`incd` 步进。禁止手动固定步长 + 单独 tail 分支。
2. **禁止硬编码通道数**：不允许出现 `.4s`、`.8d` 等定宽后缀思维，禁止假设 VL=128/256/512。
3. **禁止从 NEON 实现复制循环结构**：NEON 候选仅作数值真值对照，SVE 侧的循环步进、分块、展开因子完全独立推导。
4. **SVE 内核中禁止 CALL，且单一入口单一出口**：调用其他函数会触发 goroutine 调度点，Go 1.16 runtime 不保存 Z 高位与 P 寄存器（P0-2 已在鲲鹏 920 服务器真机验证），CALL 前后状态不一致。所有计算状态放内存。**GAS 内核体内同样禁止出现多个 `ret`**，所有出口收敛到单一标签（如 `9f`），由生成器统一补 Go 尾声（生成器的 ret 剥离、置位变体与比对规则见 [go116-word-encoding.md](../source-migration-scan/references/plan9/go116-word-encoding.md) §2.3）。
5. **对齐处理**：amd64 AVX 依赖非对齐访问（`MOVU*`），SVE 连续加载（LD1W/LD1D）要求元素对齐。入口必须有对齐探测 + 标量 prologue，对齐后再进入向量主循环。
6. **正确性分级**（全路线统一标准，禁止一刀切 bitwise）：
   - 逐元素运算（对位 FMA 结构保持）：输出与 AVX 基准 bitwise 一致，不过即淘汰。
   - 归约/横向操作（FADDV 等）：结合顺序与 AVX 必然不同，采用标量参考值 + 容差判定（`|x-ref| ≤ tol`，tol 按算子精度需求在用例中显式声明）。
7. **产物与测试**：`_arm64.s` 文件（build tags 保护）+ 单元测试（与原始 amd64 输出比对的测试用例，含边界长度：0、1、VL-1、VL、VL+1、非对齐起点）。非对齐维度必须覆盖起点偏移 1..7 的每个切片偏移（实测教训：仅测长度边界不足以暴露谓词窗口类 bug）——边界清单与 `plan9_tests.py`/cases.json 的用例集对齐，不另设一套。真值测试必须附**状态变化哨兵断言**：n 超过块阈值时输出/state 必须发生变化（实测教训：谓词残留型静默 no-op——候选不 crash、不脏写、state 原样返回，等值测试虽能兜住但定位极难；哨兵断言直接钉死症状，常见根因是生成器把 "sub+条件跳转" 直译为非置位 sub，条件分支消费调用方残留 flags）。
8. **AMX 排除**：输入若含 AMX tile 指令（TDPBF16PS/TDPBSSD 类），拒绝转换并报告——arm64 侧对应物是 SME（矩阵扩展），目标鲲鹏服务器不具备，AMX 内核需算法级重写而非指令级翻译。同理，SSE 之前的 MMX/x87 时代的代码不在迁移范围。
9. **FMA 结构保真**：已融合的 `vfmadd*` → SVE `fmad`/`fmla`；分立的 `vmulps`+`vaddps` 必须保持分立，禁止顺手融合（单次舍入 vs 两次舍入，bitwise 直接挂）。融合状态跟随源码，不可改变。
10. **接线顺序与验证归属（强制，实测教训）**：集成接线按数据流依赖串行；正确性验证归属阶段 5——verify_entries 按接入顺序逐入口执行（功能差分 + P0-2 压测），全量 `go test ./...` 作回归兜底。实测教训：多内核全部接线后才跑全量测试时，上游内核的数据损坏会在下游无关位置以异常形态爆炸（越界 panic、GC 崩溃），定位被迫逐内核二分——因此验证按接入顺序执行，失败先查最近接入的内核。分派开关修改与临时 debug 驱动集中登记（fix_history），debug 驱动交付前删除。
11. **差分 oracle 锚定独立契约（强制，实测教训）**：差分 oracle（仿真参考、debug 驱动对拍、test_cache 结论）必须锚定**独立契约**——原始 amd64 内核输出，或从 amd64 原语义/项目 Go 参考独立推导的参考实现；**禁止由被测骨架/候选自身或同一推导链自证**（含仿真 oracle 复用骨架的状态机结论、共享同一处边界语义缺陷）。实测案例：一个尾边界缺陷最初"差分干净"，正是因为仿真 oracle 与骨架共享了同一处错误推导——缺陷最终靠压缩比异常而非差分暴露。配方路线的 assertion_manifest 必须写明 oracle 锚定来源（参见 recipes/lz77-parse/recipe.json 的 differential 字段）。

runtime 抢占说明：P0-2 结论"无需关抢占"成立的前提是硬约束 4（SVE 内核禁止 CALL、单一入口单一出口）的防御性写法——runtime 抢占保存不覆盖 Z 寄存器高位与 P 谓词寄存器，任何引入调度点的写法（CALL、栈增长可能）都可能破坏 SVE 状态。因此硬约束 4 长期保留；择优判定无需"N≥10 次重复跑"协议，常规一次通过 + 抽样复跑即可。

**P0-2 并发压测（阶段 5 组成部分）**：SVE 候选在阶段 5 通过最小压测：8 goroutine × 3000 迭代（约 30 秒），开 GC + 异步抢占，逐次校验可观察状态（n/idx/bits/bitLen/output[:idx]）。未通过 → 候选撤回。

**双候选与范式隔离**：默认同时生成 SVE 与 NEON 两份候选（政策见 [isa-tier-dispatch.md](../source-migration-scan/references/plan9/isa-tier-dispatch.md) §4），per-kernel 谁快交付谁。NEON 候选规范：固定 128 位宽度范式 + 标准 tail 处理（剩余不足一个向量时标量收尾）；正确性与 AVX 基准 bitwise 对齐（NEON 逐元素结构可控，比 SVE 更严格）。**范式隔离**：NEON 候选是独立交付物，永不自动喂给 SVE 生成器；禁止其循环步进、分块、展开因子、谓词策略出现在 SVE 产物中；允许的用途是数值真值对照（`--use-neon-truth` 开关；关闭为默认，只用原始 AVX 输出当真值；打开为调试模式，SVE 正确性难调时启用二次交叉比对）。交付目标含仅支持 NEON 的老鲲鹏 920（TaiShan V110，`/proc/cpuinfo` 无 `sve`）时，NEON 候选是唯一可用的向量交付路径。

**WORD 编码主从**：SVE WORD 生成的**主链是本仓库 `plan9_emit.py`（`plan9_sve_syntax.py` lowering + llvm-mc/clang 汇编器核验）**；[go116-word-encoding.md](../source-migration-scan/references/plan9/go116-word-encoding.md) 的 gcc + objdump 流程定位为**编码权威第三方核验 SOP**（P0-1 选定 C' 路线时使用），两者不得各自为政。

**三库未覆盖处置**：优化库模板未覆盖的内核**跳过**（纯 Go 官方回退保持），登记算子匹配报告桶 4 层与算子库 backlog（[operator-libraries.md](../source-migration-scan/references/plan9/operator-libraries.md) §5），库补充（新增模板/算子入库，见该参考 §5）后回阶段 4 二轮；**不进行库外手写**（内核类型的 ISA 方向预置见「内核类型 → 候选分派矩阵」，矩阵路线不构成生成授权）。范式素材（[sve-idioms.md](../source-migration-scan/references/plan9/sve-idioms.md)）仅供模板作者与评审参考，不再作为手写入口。

## 匹配、补证和生成

1. 从 `matches.json` 读取函数、`match_id`、指令范围、候选和 `requirements`。单条原子按操作数和位宽绑定。复合原子按规则中的寄存器、逐项 flags 和控制依赖连接各节点。查看 `atoms[].flow_proof` 的 `value_edges`、`branches`、`interleaved` 和 `standalone`。合法的独立调度可用于识别算子；有穿插指令或仍活跃的中间输出时，由更大区域或宿主负责保存这些效果。REP 前缀和组成同一条机器指令的编码字节仍须物理连续。算子用 `coverage` 记录接管边界；`loop-with-tail` 含已证明的尾部，`main-loop` 记录主循环消费进度。
2. 对自动归纳无法确定的事实，核对项目的源码、调用点、前驱及退出路径。补证 JSON 使用 `schema_version: 1`，复制图的 `source_sha256` 和 `go_source_sha256`。每条 `regions[]` 提供 `function_id`、CPG 的 `region_id` 和 `facts`。事实按 `{"value":值,"nodes":[证据节点ID],"reason":"这些节点怎样证明这个条件"}` 记录。只需补当前结论用到的事实。对 matches 已列出的缺证项，用 `obligations[match_id][具体条件]` 登记 nodes、reason。用同一份 `--proofs` 重新匹配并生成。没有证据时保留原区域。
3. 用 recipe 将具体候选接回宿主。字段包括 `schema_version: 1`、`function_id`、`entry`（实际业务入口）、`candidate_id`、Go 包名 `package`、生成符号 `symbol`、目标 `features`、`reference`、`baseline`、`dispatch`、`host_evidence`（signature、bounds、effects）及 `components`。可固定 `cpg_sha256`。同一 recipe 内的替换范围必须互斥。
4. 整函数使用 function 范围，核对 Go 声明与目标模板的参数、结果和 ABI。签名不同或缺少声明时，在 host_evidence.signature_adapter 中指明真实包装入口及参数、返回值如何转换。整函数组件指定 `match_id` 和 `conditions_checked`（键为该函数模板的约束原文）。通过 `template_id` 指定实现，也可按下段的 `source_vector` 规则选择 SVE。局部组件在 recipe 旁提供 `asm_source`、`go_source`。汇编每个 `// SLOT: slot` 正好对应组件的 `id`。块的 `bindings` 逐项绑定 parameters，`conditions_checked` 的键对应块的 conditions，`live_registers/live_flags` 声明区域后仍要保留的目标状态。Go 和汇编宿主可用 `{{FUNCTION}}`、`{{PACKAGE}}`。仅做兼容迁移时用原子命中的 `instruction_id/rule_id`、bindings、evidence。宿主代码可保留未替换的控制逻辑。
5. 首版相邻融合支持同宽的逐元素浮点加、乘和字节 AND、OR、XOR，允许传递上一段产生的值。相邻循环融合使用 `template_id: fused-sve`。按命中的 fusion.parts 绑定两段的 spans、constants、counts 和 scratch，给出 label、fallback、done。fallback 对应覆盖原语义的续跑入口。只有证明相同执行域、可重排读写和中间状态之后才使用。生成代码为长度、重叠和尾部保留必要守卫。宿主维护仍活跃的 GP 寄存器、谓词、向量和 flags，核对模板声明的破坏范围。
6. 用已有 `match_id` 从源向量区域生成候选时，在组件的 `source_vector` 中填写 `instructions` 和 `reason`。`instructions` 列出该匹配中经核对的、互不重复的可达向量工作指令 ID。`reason` 记录可达性和选择依据。省略 `template_id` 时，生成器从已证明的匹配中选择符合声明目标 `features` 的唯一 SVE 模板。存在多个 SVE 模板时，按约束显式指定。暂缺适用模板时，按生成缺口记录，并可显式选择适用的非 SVE 候选。生成清单的对应组件保存 `source_vector`。
7. 运行生成器。它重新匹配源码、绑定实现，检查完整目标汇编，输出独立候选目录与 candidate.json。缺少现成模板时，先补充等价实现和绑定证据。目标汇编器支持的 SVE 形式发助记符，缺失形式直接由独立编码器生成并核验 `WORD`，同一函数允许混合。缺少编码工具时先补齐工具。候选中记录各组件的目标行、逐行编码、符号内偏移、工具和对象摘要。在 `WORK_DIR` 下独立的候选项目树中安装输出，按 candidate.json 核对摘要，并将实际 CPU 分派和保底路径接回入口。

```bash
python3 -B "$S/plan9_pipeline.py" generate --cpg "$CPG" --proofs "$WORK_DIR/proofs.json" \
  --recipe "$WORK_DIR/recipe.json" --output "$WORK_DIR/build/variant-1" \
  --go "$PROJECT_GO" --build-cwd "$PACKAGE_DIR" --encoder "$LLVM_MC"
```

若项目设置了包级 asmflags，逐项传 `--asmflag=参数`。普通汇编错误返回原诊断。SVE 运行能力由业务入口分派保证。完成阶段 4 前，逐入口核对可行 SVE 方案的生成与接入记录、基线以及阶段 5 的测试和 benchmark。证据或运行环境仍缺失的项目按具体原因记录待验证，并保留可执行的后续验证命令。

### 阶段 4 并行分派（多内核可选）

多函数/多内核迁移时，阶段 4 内部按数据流存在一个**天然并行窗口**，主编排可用并行子 agent 加速（实测：生成+对拍约占阶段 4 的 2/3 且按组完全独立，4 组并行理论上限 ~3 倍）：

| 环节 | 并行性 | 依据 |
|---|---|---|
| DevKit 扫描 / CPG / match / auto-proof / 源档选择 / 桶 4a 判定 | ❌ 全局单点 | E 覆盖排序、同族判定是跨内核决策；产物一份，后续只读共享 |
| **候选生成（compose）→ WORD 落地（emit CLI）→ 差分套件准备（diff_test_gen + 候选树）** | ✅ 天然并行 | 每配方独立目录独立产物；emit CLI 独立于编排器；差分套件 per-kernel 独立（套件的运行在阶段 5） |
| 语义参数推导（hash/margin 类） | ⚠️ 上收主编排 | 各 agent 独立推导会不一致——主编排从项目 Go 参考一次性推导，写入任务卡下发 |
| 集成接线（宿主 .go + 源码树 + 标签升级）/ 全量测试 / fix_history | ❌ 收敛串行 | 硬约束 10；共享文件多处写冲突 |

**分派协议**：
- **开启条件**：源档选择与桶 4a 判定完成（主编排持有 matches.json 与配方路由表）。
- **并行单元** = 入口×配方组；子 agent 调 `plan9_migrate.py run --only <配方名>` 各跑各组（--resume/state 机制防越界重跑）。
- **任务卡契约**（每个子 agent 一份）：目标配方路径 + 变体清单 + 主编排统一推导的语义参数（附项目源码推导来源行号）+ 差分纪律（固定种子、oracle 锚定独立契约（硬约束 11）、候选树内对拍全过才算完成）+ 产物路径（各自 `build/<group>/` 与 `reports/<group>.md`）。
- **子 agent 边界**：沿用阶段 1/2 契约（不向用户提问、待确认项写中间文件）；**不写 PROJECT_ROOT、不动共享文件**。
- **收敛协议**：主编排按依赖序（数据流上游先接，如 lz77→encode→huffmanonly→decode）**串行接线**（硬约束 10 不放松），合并 per-group 报告到 fix_history，负向标签一次升级完成，全量测试兜底。

## 失败处置（最终产物测试失败时）

阶段 5 对最终产物测试失败时，按三步处置：

1. **定位生产资产**：配方路线读 `compose-result.json` 对应变体的 `lineage`
   （渲染消费的 skeleton/emit-block/shared 文件名与 sha256、recipe.json 摘要、
   变体参数）；组件路线读 `candidate.json` 内 binding 记录的
   `template_sha256`/`rendered_sha256` 与 CPG 源摘要。
2. **登记**：把失败用例、上述血缘与所用脚本入口记入 `fix_history.txt`。
3. **手工更正最终结果**：直接修正产物；`plan9_word_audit.py`（WORD 行审计）与
   `plan9_emit.py --input/--output`（严格基址声明与编码诊断）为手工诊断工具。
   修正确认后随补丁交付；资产层面的修正走既有回写流程。

## 阶段 5 及 6

**验收分层（先分层再差分，防假性差分失败）**：
- **内核级验收** = 差分 oracle 逐 token / 逐字节一致（硬约束 11 锚定独立契约：项目 Go 参考或 amd64 原语义，二选一并写入 assertion_manifest 的 differential）。
- **宿主级验收** = 流合法性 + round-trip 通过 + **块切割点差异定性**：宿主的 maxToken-N 预留会使内核提前 N token 退出 → 块切割点位移 → 动态 Huffman 块内容不同——这是与上游 amd64 asm 同类的行为差异，**非正确性缺陷**（z2 案例：flate.NewWriter(2) 输出比纯 Go 大 0.04%，定性后放行）。跨级比较（拿宿主级输出做逐字节断言）是假性失败的典型来源。

对阶段 4 优先生成的 SVE 候选，从同一实际入口验证快路径确实处理了数据；同一入口中已被一份等价 SVE 候选覆盖的区域合并验证，不重复验证。检查禁用能力后的回退、短输入、尾部和容量守卫后的状态交接，再在目标机用相同输入比较 SVE 与通过差分的基线及其他候选。采用基于相应负载的正确性、真实分派和性能证据。若只在部分输入范围有收益，按实测阈值准备分派候选并复验。将源符号到目标候选的归并、采用范围、回退及未采用原因随 `source_changes.txt` 和候选清单汇总。

按实际业务入口复用现有 Go 测试及 benchmark；需要补测时的流程：
- 选例：`plan9_pipeline.py test-subject --cpg ... --proofs ... --match-id ...` 输出语义记录，`plan9_tests.py select --semantics ...` 选例；局部区域另传 `--region <match_id>`；融合候选按各成员算子 ID 分别选例，最后用同一真实入口做差分。可传 `--reuse` 指向已覆盖用例的具名测试和输入摘要、`--vl-bytes` 指定实际 VL。
- 生成与安装：核对后用 `plan9_tests.py render --selection ... --bindings ... --work-dir ... --project-root ...` 生成缺少的测试，按 manifest 的 overlays 安装到参与对比的各源码树。
- bindings：package_dir/package/test_name/actual/reference/reference_evidence 绑定项目内可调用的独立参考与实际入口；"独立"指锚定独立契约（硬约束 11：amd64 原语义或独立 Go 参考，不由被测候选自证）。可写切片由两侧分别新建，比较差分返回值及写后状态。
- 复杂宿主：包含指针、map 或嵌套切片的可写宿主传 `"storage": "states"`，由两侧适配器分别列出状态根并检测共享可写存储。源契约允许时覆盖空输入、VL 两侧、全相等/末元素失配、回绕及错位重叠。

内部首差要比较最终游标及重放后的外层可见状态。混合编码复用项目原测试，补测一个批次及实际 VL 边界两侧、恰满 64 位、容量 7/8 字节、停止后续跑。分别新建两侧输出及状态，比较完整字节（含未写哨兵）、输入消费量、输出长度、残留字和位数。阶段 6 记录 SVE 负责的字段/查表段、标量写出段及守卫失败后的续跑位置。性能样本取完整业务入口，含这些边界和宿主分派。

验证清单按 `(package_dir, entry)` 唯一。以下为字段示例，项目测试名与路径换成实际值。tree 和 manifest 相对清单文件，install_dir 相对各源码树。基线树与候选树均由工作区内的副本提供。选型后仅将选中实现接入 `$PROJECT_ROOT`。已有 benchmark 可直接写函数名，包含多个 sub-benchmark 时自动按各个 workload 比较。

```json
{"schema_version":1,"entries":[
  {"package_dir":"internal/asm/f64","entry":"AddConst","tests":["TestAddConst"],
   "benchmarks":["BenchmarkAddConst1","BenchmarkAddConst10000"],
   "baseline":{"id":"base","tree":"baseline"},
   "candidates":[{"id":"sve","tree":"candidate","manifest":"build/variant-1/candidate.json",
                  "dispatch_tags":["plan9trace"], "dispatch_tests":["TestAddConstSVEDispatch"]}]},
  {"package_dir":"codec","entry":"readHeader","tests":["TestReadHeader"],
   "candidates":[{"id":"scalar","tree":"candidate","migration":"atom-only"}]}
]}
```

```bash
python3 -B "$S/plan9_verify_entries.py" plan --spec "$WORK_DIR/entries.json"
python3 -B "$S/plan9_verify_entries.py" run --spec "$WORK_DIR/entries.json" \
  --go "$PROJECT_GO" --matches "$WORK_DIR/asm_graph/matches.json" --output "$WORK_DIR/reports/entry-run"
python3 -B "$S/plan9_verify_entries.py" report --spec "$WORK_DIR/reports/entry-run/results.json" \
  --operator-report "$WORK_DIR/reports/plan9_operator_optimization_report.md"
```

在阶段 4 接入候选后，用 plan 输出逐入口功能清单及 benchmark 清单。run 或 report 为每份本轮 CPG 传入对应的 `--matches`，据此核对实际接入 ISA 和待补证事项。能产生 SVE 候选却未接入时，回阶段 4 补齐。已接入的 SVE 候选必须纳入同入口比较，优先与可信 ARM64 基线及其他已接入的 NEON、标量候选使用相同 workload 比较。可运行测试均应执行。缺实际 SVE 目标机时继续完成构建和可执行的功能验证，实机性能保留为待验证，QEMU 可用于功能差分。先跑具名功能和分派测试，再对功能通过的基线和候选轮换顺序采样。分派探针所需的标签放在 dispatch_tags 中，只用于具名分派测试；计时使用正常构建。SVE 候选还会在正常标签下链接真实包的测试程序，按符号和偏移核对机器字并保存 ELF 摘要。默认十轮，每个 workload 以配对符号检验和耗时中位数比判断方向。至少一个 workload 显著改善且没有显著退化时进入优选；多个合格实现继续逐对比较，无显著差异保留既有选择。保留不同规模之间的结果，便于决定是否另建带长度分派的候选。阶段 6 按[迁移总结流程](../migration-summary/SKILL.md)引用独立算子优化报告，汇总选型和日志证据，并从 matches 记录未能生成或接入的缺口。

功能差分或分派测试失败的候选：先按症状归因——生成侧缺陷（模板、绑定或守卫）→ 回阶段 4 修正 recipe 或模板后重新生成；手写候选 → 按「SVE/NEON 候选生成约束」修正后重跑；同一候选两轮修正仍失败 → 记录撤回，候选留档，不再自动重试。性能不达标不适用本条（按择优纪律记“择优后仍不落地”或撤回，不回炉）。

择优纪律（真机专项，SVE/NEON 候选适用；执行器为 `plan9_verify_entries.py`）：

**测试复用三级优先（z04 强制）**——置于一切新测试编写之前，逐入口依序判定：

**阶段 4→5 交接物**：阶段 4 的完成条件 = 全部候选已生成 + **entries.json 已就绪**（含项目已有测试/基准/基线/候选树路径，`plan9_recipe_gen.py entries` 可自动聚合）。差分测试套件的编写和候选树搭建属阶段 4（测试材料的生产）；阶段 5 执行 verify_entries（功能+择优+接入）与 P0-2 压测，对最终产物裁决。

| 级别 | 来源 | 操作 |
|---|---|---|
| 1 | 项目已有测试（清点 `_test.go` 与入口登记表匹配） | 直接填入 entries.json 的 tests/benchmarks，跳过差分渲染 |
| 2 | 用例库 cases.json（`plan9_tests.py select --semantics`）+ test_cache.json 结论缓存 | 同入口已 pass 的 case_ids 不重跑；只跑增量 + 新候选差分；跨项目同族结论直接引用（标注 cross-project） |
| 3 | 最小手写差分（1/2 均不覆盖时） | `plan9_tests.py render` 生成（必须引用用例库 case 模板，仅绑定项目 actual/reference，禁止从零发明测试结构）；**完成后测试文件+case_ids+结论回写 test_cache.json**——下次同族免写 |

**停滞检测（强制）**：所有长操作（测试 / 基准 / 差分）>5min 无新产物更新 → 中止该操作、报告已完成部分、标记"运行停滞"——**禁止无限等待**（实测教训：后台任务死亡后 agent 无限 TaskOutput 循环，挂死 39 分钟且拖垮 sshd）。`plan9_migrate.py` 的 `run_step()` 内置此检测（`STALL_TIMEOUT_S=300`）。

**自适应轮次（强制）**：基准首轮 3 轮探测，所有 workload 呈同向显著差异（中位数比 <0.90 或 >1.10）即停；不明确时补至默认轮次；关键交付结论用"隔离重跑复核"确认。`plan9_verify_entries.py --rounds-adaptive` 实现此逻辑。

- **必须在交付目标鲲鹏服务器本尊执行**，不可在其他 SVE 开发机上替代（微架构、VL 可能不同，打分不可迁移）；先记录环境真值：`RDVL` 实际向量长度、`/proc/sys/abi/sve_default_vector_length`、核绑定的 NUMA 节点。
- **多候选择优必须同进程同轮跑**，禁止跨进程拿数字直接比——进程级布局/热噪声实测可达 10%（首轮单独进程 4.73 GB/s vs 同进程复测 5.20 GB/s，会得出错误结论）。同进程长跑仍有**轮内位置效应**（基准在序列中的先后位置影响实测 ~8%，隔离重跑消失），关键交付结论须用"隔离重跑复核"确认后方可定稿。
- 打分主判据用 ns/op；perf PMU 计数器（IPC、cache misses）只作归因不进主判据，事件清单按 P0-3 在目标机 `perf list` 确认可用性后再进打分函数；打分权重（吞吐 vs cache vs 稳定性）按 PMU 实际可用事件定稿。
- 内核微基准与端到端基准冲突时以端到端为准，落选内核保留运行期开关而非删除（历史案例：内核微基准 +142% 但端到端持平——被择优的内核不是端到端瓶颈）。选定产物进源码树，其余候选留档 `$WORK_DIR/reports/sve-candidates/`。
- **匹配/拷贝类内核的基准必须覆盖输入分布关键统计量三档**：从源 workload 实测分布（匹配长度、距离、重复度等）取代表性分位点构造短/中/长三档，再用该分布加权端到端落地；示例值 16/64/256B 仅为单峰匹配长度分布（LZ77 类）的参考。历史实测：同一批候选在长匹配分布下纯 VLA +91%、短匹配分布下 -14%（标量基线反超），只测单一档会得到方向性错误结论。加权后无正收益时按"择优后仍不落地"记录（候选留档，源码树不动）。
- **回退/退化输入基准强制**（凡内核带输入守卫或回退路径）：构造触发回退的输入分布——退化形态按内核契约选：数据稀疏、高重复、边界长度、守卫阈值两侧。历史案例：常规基准正则（如 `^Benchmark(Encode|Decode)$`）测不到回退路径回归，稀疏输入场景残余 -40%。
- 可选交付形态：VLA 主版本 + 按实测 VL 特化版本（运行期 HWCAP + RDVL 分发）；最终交付产物必须包含 VLA 版本。

### 端到端 profile 复查（回炉判据）

全部入口实测完成后，对最终构建做一轮端到端 profile（真实负载或代表性 benchmark），把残余瓶颈按四类桶归类并写入 `fix_history.txt`（桶 1 未匹配与桶 2 已识别未生成的清单来源 = 阶段 6 归并入算子优化报告的「算子库匹配情况」章节）：

1. **新算子形状**——瓶颈代码存在可声明契约的循环/查表/位流形状：记入算子库 backlog（family 名 + 实证来源 + 频次），按 `operator-libraries.md` §5 入库后回阶段 4 二轮。
2. **已识别未生成**——提案存在但缺实现档位（no-region-implementation / no-function-implementation）：补 SVE/NEON 模板后重生成。
3. **已生成无收益**——候选实测无显著改善：在候选清单记录撤回依据与 workload，不回炉。
4. **状态机内核**——拆分为两个子桶：
   **4a 有配方**——同族判定两步走，两步均过才组合生成：
   1. 机械查形状：`python3 scripts/plan9_recipe_gen.py list --family <形状族> [--trait <特征>]`。形状族以配方库实际声明为准——先不带 --family 运行 list 枚举全部（当前库含 serial-bitstream-decode / serial-bitstream-encode / hash-chain-matcher / block-entropy-coder / copy-engine-loop / table-scatter-build / serial-format-convert；旧词表中的 sequence-execute 在库中无配方，实测曾因按文档词表查询漏检全部 zstd 序列配方）；配方在 recipe.json 的 `kernel_shape.family` + `traits` 声明，新配方必填。
   2. agent 覆核：对命中候选按 CPG 检测属性核对 traits 与 ABI/表结构（如两级 Huffman 表 + match-copy → flate-decode 而非 huff0-decode），并确认包形态可套（compose 是 project-agnostic 的）。
   3. 组合生成四要素：骨架（手写状态链，配方声明 carried_state 与 exits）、子区域模板渲染（引用优化库 regions，配方声明 skeleton_regions 与对应 template，compose 校验分支存在）、常量表驱动（配方声明 constants_table，从 Go 类型定义机械推导）、差分锚定（assertion_manifest 的 differential 字段写明阶段 5 oracle 来源，锚定按硬约束 11）。使用 `plan9_recipe_gen.py compose` 生成骨架框架；首次配方建设 = 从已有分析资产按 schema 重组；后续同族内核直接消费配方，骨架部分由 agent 填充非模板区域。
   4. 接线判断锚定产物证据：对任何候选的接线/拒绝判断，引用 `build/migrate/build/<配方>/` 产物文件路径并附实测计数（compose 输出 JSON 的 `sve_markers`/`bl_count` 字段自动携带）；判断只基于当前产物的实测计数（曾发生：含 52 处 SVE WORD、BL=0 的变体被凭印象判为"无向量指令"而错误拒绝接线）。SVE 骨架产物的 `sve_markers` 为 0 即接线不合格信号。
   5. **接线前宿主契约门禁（强制）**：`python3 scripts/plan9_host_contract.py --recipe <recipe.json> --project-root "$PROJECT_ROOT"`——核对配方 `host_contract` 声明：Gate-2 宿主符号/文件存在性（SKILL-10 类）；Gate-1 结构体偏移探针断言（SKILL-01 类——同名字段偏移错在覆核与测试前都不可见，实测曾致 seqdecode 首序列全线失败）。声明与宿主不符时禁止接线：先修模板偏移或 host_contract（canonical 见各配方声明；旧 fork 基线如 3 字段 bitReader 树按声明内 overlay 说明处理）。配方无 host_contract 声明则跳过本门禁（新配方建议必填）。

**差分 harness 用生成器起步**：`scripts/plan9_diff_test_gen.py --recipe <recipe.json> --output <dir> --package <pkg> --oracle amd64|pure-go` 生成差分测试骨架（固定种子语料、oracle 桩、比较函数桩、P0-2 压测骨架），agent 只填 oracle 实现与调用适配两个 TODO，直接从生成器起步（手写同类骨架实测约 700 行，占阶段 4 耗时大头）。

配方候选参与同入口性能择优：entries.json 的候选行声明 `"perf": true` 并给出入口 benchmarks（verify_entries 对无 operator/fusion 组件的候选择此显式开关放行 perf），NEON/SVE 双骨架变体（variants_spec 的 `skeleton` 键）同机同轮实测。
   **4b 无配方**（`list --family` 零命中，或命中候选的 traits/ABI 覆核全不匹配）：跳过（纯 Go 官方回退保持），登记配方需求到算子库 backlog（family 名 + 实证来源 + 频次 + kernel_shape 词）——同族内核第二次出现时触发配方建设（两现原则）；内核类型的 ISA 方向见「内核类型 → 候选分派矩阵」，矩阵路线不构成绕过本桶的生成授权。

桶 1 或桶 2 非空时触发回阶段 4 二轮；全空则归档。禁止在未做端到端 profile 前宣布迁移完成。
