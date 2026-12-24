> 已归档，仅供追查历史。状态和替代文档见[归档索引](README.md)。


> 被测 Skill：`go-kunpeng-migration`
> 被测项目：compress、gomonkey、mockey、pid
> 测试环境：【鲲鹏920B、Go 版本】
> 测试日期：【2026-11-25】
> 测试使用模型：GLM-5.3


## 一、测试结果说明

- 性能口径：提升 =  基于amd64版本的迁移实现 VS 官方实现 。只录入目标鲲鹏服务器上的实测数据。
- 数据来源：优化点与同入口实测取自 `WORK_DIR/reports/plan9_operator_optimization_report.md`。
- 测试方式：对于官方已有 arm64 实现的项目，fork远程仓库，删除 arm64 路线。使用迁移Skill进行迁移，再去和官方的 arm64 实现进行bench测试和性能比对。

## 二、优化点与性能提升

### 2.1 compress

> 使用AVO生成器来生成5个汇编产物，另外skill迁移手写3个无AVO源头的汇编文件
- 首次迁移版: 使用skill一次迁移操作后的产物
- A2调优版：在首次迁移版基础上，检测到官方调优参数进行了二次优化
  - 在avo的生成指令上添加调优指令：`-arm64-promote-stack-slots`，`-arm64-pair-vector-moves`
  - 首次迁移的时候使用 avo 生成没有添加这两个标志

**优化点**

| 入口 | 产物来源 | 差异内容 | 首次迁移 vs 官方 | A2 vs 官方 |
| --- | --- | --- | --- | --- |
| zstd sequenceDecs_decode/decodeSync/executeSimple（6 函数） | 【AVO】 | 默认参数 → 官方同款标志生成 | 文本类落后 3~7% | 与官方生成物逐字节一致，追平 |
| zstd buildDtable_asm | 【AVO】 | 同上 | 持平（±1.4%） | 同左（±1.4%） |
| huff0 decompress{4x,1x}_main_loop（6 函数） | 【AVO】 | 同上 | 1X 持平、4X +0.6~1.6% | 全部追平 |
| s2 encodeBlockAsm 系列（16 函数，含 better/snappy 全变体） | 【AVO】 | -arm64out 降级生成（含 DECQ 习语 64 处等价替换） | 领先 2.3%（better 档 8.9%） | 相同（A2 未触碰 s2） |
| s2 s2Decode | 【手写】 | 三级前向拷贝 + 16B 快路径移植 vs 官方 2020 手写版 | 领先 8.1% | 相同 |
| zstd matchLen | 【手写】 | RBIT+CLZ 移植（官方无 asm，走纯 Go） | 补齐，无回归 | 相同 |
| zstd/internal/xxhash Sum64/writeBlocks | 【手写】 | 标量轮函数移植 vs 官方手写版 | 持平 | 相同 |

**性能提升**

| 基准（热路径构成） | 层级 | 官方 ns/op | 首次迁移（vs 官方） | A2（vs 官方） | 结论 |
| --- | --- | --- | --- | --- | --- |
| TwainDecode1e4/default【手写 s2Decode 主导】 | 端到端 | 3,306 | 3,062（-7.4%） | 同（-7.4%） | 两版均显著加快 |
| TwainDecode1e4/better【手写 s2Decode】 | 端到端 | 4,761 | 4,379（-8.0%） | 同（-8.0%） | 两版均显著加快 |
| TwainDecode1e4/best【手写 s2Decode】 | 端到端 | 5,057 | 4,630（-8.5%） | 同（-8.5%） | 两版均显著加快 |
| TwainDecode1e4/snappy-input【手写 s2Decode】 | 端到端 | 5,174 | 4,740（-8.4%） | 同（-8.4%） | 两版均显著加快 |
| TwainEncode1e4/better【AVO encodeblock 主导】 | 端到端 | 39,930 | 36,390（-8.9%） | 同（-8.9%） | 两版均显著加快 |
| TwainEncode1e4 geomean【AVO encodeblock】 | 端到端 | 64,530 | 63,040（-2.3%） | 同（-2.3%） | 两版均显著加快 |
| Decoder_DecodeAll/alice29.txt【AVO seqdec+huff0，手写 xxhash】 | 端到端 | 232,200 | 249,000（+7.2%） | 229,500（-1.2%） | 首次迁移落后 → A2 反超 |
| Decoder_DecodeAll/geo.protodata【AVO seqdec+huff0】 | 端到端 | 60,230 | 61,970（+3.0%） | 58,470（-2.9%） | 首次迁移落后 → A2 反超 |
| Decoder_DecodeAll/urls.10K【AVO seqdec+huff0】 | 端到端 | 625,400 | 656,100（+4.9%） | 615,100（-1.5%） | 首次迁移落后 → A2 反超 |
| Decoder_DecodeAll/html_x_4【AVO seqdec+huff0】 | 端到端 | 92,310 | 89,690（-2.8%） | 85,790（-7.1%） | 两版均快，A2 扩大 |
| Decoder_DecodeAll/paper-100k.pdf【AVO seqdec+huff0】 | 端到端 | 18,160 | 17,180（-5.4%） | 16,710（-8.0%） | 两版均快，A2 扩大 |
| Decoder_DecodeAll/fireworks.jpeg【AVO seqdec+huff0】 | 端到端 | 11,970 | 9,997（-16.5%） | 10,000（-16.4%） | 两版均大幅领先 |
| Decoder_DecodeAll/comp-data.bin【AVO seqdec+huff0】 | 端到端 | 6,964 | 7,231（+3.9%） | 6,995（+0.4%） | 落后 → 基本追平（唯一微幅回归） |
| Decoder_DecodeAll 12 文件汇总【AVO 为主】 | 端到端 | 基准 | 3 快 9 慢（geomean +1.7%） | 11 快 1 微慢 | 略慢 → 反超 |
| Encoder_EncodeAllTwain【手写 matchLen+xxhash 为差异项*】 | 端到端 | 4,378,500 | 4,552,000（+4.1%） | 4,533,000（+3.4%） | 两版均落后（与标志无关，来源=手写件/布局） |
| Decompress4XNoTable/twain/262143【AVO huff0 主循环】 | 内核 | 274,000 | 277,800（+1.4%） | 273,900（~0%，p=0.704） | 微落后 → 追平 |
| Decompress4XNoTable 28 条【AVO huff0】 | 内核 | 基准 | +0.6~+1.6%（p=0.000） | 26 持平、3 条 ≤+0.11% | 微落后 → 追平 |
| Decompress1XNoTable 36 条【AVO huff0】 | 内核 | 基准 | 全部持平 | 未复测（A 已持平） | 持平 |
| BuildDtable/litLength【AVO fse_decoder】 | 内核 | 355.1 | 360.1（+1.4%） | 360.0（+1.4%） | 微幅落后（两版一致） |
| CustomFiles/fasta【AVO seqdec+huff0，手写 xxhash】 | 端到端 | 208,900 | 未测 | 188,500（-9.8%） | 仅 A2 测，显著加快 |
| CustomFiles/gob-stream【AVO seqdec+huff0】 | 端到端 | 1,135,000 | 未测 | 1,200,000（+5.7%） | 仅 A2 测，落后（待复测） |

**迁移报告**

```markdown
================ 鲲鹏迁移完成 ================
**状态：编译成功 · 全量测试通过 · 总耗时 120分42秒（6 个阶段）**

【各阶段时长】
- 1 环境检测与准备：3分22秒
- 2 依赖分析与静态兼容性评估：7分8秒
- 3 用户确认与切换：5分14秒
- 4 源码迁移扫描与适配：56分55秒
- 5 编译验证循环：48分3秒

【迁移内容摘要】
- **生成器双架构输出**：zstd/huff0/s2 三个 `_generate` 启用 `-arch arm64`（avo fork 原生降级能力），重新生成 4 个 arm64 汇编文件（含 634KB 的 s2/encodeblock_arm64.s）；s2 生成器新增 `-arm64out` 标志并修复「DECQ 跨进位」x86 习语（64 处 JA→JNE/JNA→JE，逐处证明等价，amd64 输出仅此 128 行变化，其余逐字节不变）
- **手写汇编移植**：matchlen、xxhash、s2Decode 三个文件按语义逐条重写为 arm64（经 12 项探针验证指令语义：CMP 反向、SUBS 置标志、MOVBU 零扩展、memmove ABI0 布局等）
- **标签改造**：移除 3 个 arm64_disabled.go 守卫；24 个文件标签改造（排除式兜底 `!amd64`→`(!amd64 && !arm64)` 防重声明）；internal/le 启用 arm64

【验证结果】
- 构建 **12/12**（arm64+amd64 × 6 标签组合）；vet 双架构通过
- 全量测试默认+noasm 双配置通过（zstd 315s、s2/snappy/huff0 全绿）；fuzz 冒烟 223 万次执行 PASS
- **同机 ABBA 基准（81 条目，73 条 asm 更快）**：zstd 解压 **1.24–1.65x**、huff0 **~2.2x**、s2 better/best 解压 **2.55–2.66x**
- 产物确认 `ELF 64-bit, ARM aarch64`

【产物】
- 总结报告：`/home/clq716/Workspace/without-arm64/compress-arm-migration/reports/migration_summary_report.md`
- 算子优化报告：`/home/clq716/Workspace/without-arm64/compress-arm-migration/reports/plan9_operator_optimization_report.md`
- 迁移 patch：`/home/clq716/Workspace/without-arm64/compress-arm-migration/reports/migration.patch`（42 个文件、3.4 万行，含生成汇编）
- 原始源码校验：**与本轮起始基线一致**（未改动任何原始文件）
- 编译命令：`CGO_ENABLED=0 go build ./...`（ARM 原生）；amd64 交叉 `GOARCH=amd64 go build ./...`
- 编译产物路径：`/home/clq716/Workspace/without-arm64/compress-arm-migration/build/s2c-arm64`

【修改统计】
- 修改文件 42 个：生成器 4 + 生成汇编 5 + 手写汇编 3 + 声明/标签 27 + 删除守卫 3
- 编译 1 次成功；修复 3 处（标签互斥冲突、立即数写内存、SUB→SUBS 标志位死循环）

【必须执行】
- [ ] **x86 双架构验证**：在 x86 机器对独立副本应用补丁后执行 `go build ./... && go test ./...`（本机仅能交叉编译+vet amd64）
- [ ] **合入时同步 AGENTS.md 与 CI**：本补丁按你的授权推翻了 fork 的 "never reintroduce arm64 output" 约定，AGENTS.md 相关段落与 CI 矩阵需随之更新（治理决策，未包含在补丁中）

【建议关注】
- zip 包 3 个 Zip64 大内存测试（设计上分配 ~4GB）在 3GB 可用内存的本机被 OOM 杀死（**noasm 对照同样被杀**，属环境问题；内存 ≥6GB 环境可跑）
- Go 1.26 的 cmd/asm 无 SVE 助记符；SVE 优化已登记算子库 backlog（本机 SVE1），待二轮
- avo 降级打印机标注 EXPERIMENTAL，建议关注 fork 更新；另有可选调优开关（默认关闭）可实测评估

================================================
```

### 2.2 gomonkey

**优化点**

| 入口 | 优化内容 | 实现形态 | 结果 |
| --- | --- | --- | --- |
| gomonkey buildCorePatchDirective（arm64 路由） | 弃用 amd64 式 256×16B 槽位中转机制（其为规避 x86 JMP rel32 ±2GB 限制的正确性手段），改走 default 绝对地址直接跳转：被补丁函数经 1 跳直达 double，省去“槽位→double”的第二次间接跳转及其分支预测/I-cache 开销 | 标量（控制流，无向量） | 已采用（互斥核查 + 全量测试通过） |
| gomonkey buildJmpDirective（jmp_arm64.go） | 3 指令/20B 紧凑序列（LDR X26,#12 字面量 + LDR X16,(X26) + BR X16），对比官方 master 的 6 指令/24B（MOVZ/MOVK×4 建址 + LDR + BR）：指令数减半、对目标函数前导的破坏 footprint 更小；代价是多一次字面量访存（见下表 +1.35%） | 标量 | 已采用（已测：vs 官方基线差异见性能表） |
| gomonkey modifyBinary/flush_arm64.s | 新增 ARMv8 规范要求的指令缓存维护（DC CVAU + IC IVAU + DSB ISH + ISB，逐 64B 行），属于正确性增强而非性能优化（官方 master 在 linux/arm64 无任何缓存维护，存在取旧指令的偶发失效隐患）；经 benchstat 验证其成本不可测 | 标量 | 已采用（成本淹没于 mprotect，p=0.165） |
| — | 本项目迁移范围内无 SIMD 汇编入口（既有 .s 均为 amd64/darwin 专属，不在 linux/arm64 编译集），故无 NEON/SVE 向量化项 | 不适用 | 不适用 |
**性能提升**

| 基准                       | 层级                      | 迁移前 ns/op   | 迁移后 ns/op   | 提升                           | 结论                           |
| ------------------------ | ----------------------- | ----------- | ----------- | ---------------------------- | ---------------------------- |
| BenchmarkUnpatchedCall   | 对照锚点                    | 3.188n ± 0% | 3.185n ± 0% | ~ (p=0.164)                  | 差异不明确（环境稳定，数据有效）             |
| BenchmarkPatchedCall     | 内核（补丁跳转热路径）             | 3.148n ± 0% | 3.191n ± 0% | -1.35%（迁移版慢 0.043ns，p=0.000） | 统计上显著变慢、工程上无感（≈0.1 个 CPU 周期） |
| BenchmarkPatchResetCycle | 端到端（Apply+Reset 补丁生命周期） | 9.613µ ± 2% | 9.553µ ± 1% | +0.6%（p=0.165）               | 差异不明确（icache 维护成本不可测）        |
| geomean                  | 整体                      | 45.87n      | 45.96n      | -0.21%                       | 差异不明确                        |


**迁移报告**

```markdown
================ 鲲鹏迁移完成 ================ **状态：编译成功，全量测试通过** 总耗时：37分46秒（6 个阶段）

**【各阶段时长】**

- 1 环境检测与准备：5分54秒（go1.26.11 arm64 原生、纯 Go 无 CGO、DevKit 26.2.RC1 就绪）
- 2 依赖分析与静态兼容性评估：12分48秒（含 21:06 外部删除事件恢复）
- 3 用户确认与切换：5分48秒（4 项决策）
- 4 源码迁移扫描与适配：7分16秒（DevKit 扫描 0 规则 0 建议 + 4 新增/28 剥离）
- 5 编译验证循环：6分00秒（2 轮，含 1 处 SIGSEGV 根因修复）

**【核心成果】**

- **`jmp_arm64.go`（新写）**：20 字节跳转 `LDR X26,#12 / LDR X16,(X26) / BR X16 / .quad funcval`，严格镜像 amd64 `MOV rdx,double; JMP [rdx]` 的间接跳转语义，并把 funcval 装入 **R26（arm64 REGCTXT 闭包上下文寄存器）**。首轮 SIGSEGV 的根因正是缺失这两点（工具链源码 `REGCTXT=REG_R26` 与 `reflect/asm_arm64.s` makeFuncStub 读取 R26 双重佐证）
- **`flush_arm64.s`（新写）**：指令缓存维护 `DC CVAU + IC IVAU + DSB ISH + ISB`（`IC IVAU` 无 Go 助记符，WORD 编码经 GNU objdump 独立复核）
- **`modify_binary_linux_arm64.go`（新写）**：mprotect → 拷贝 → **icache 维护** → 还原权限
- 28 个文件剥离/拆分 `!arm64` 负向标签；双架构文件集对拍确认 **amd64 集与迁移前逐字节一致**

**【产物】**

- 总结报告：`gomonkey-arm-migration/reports/migration_summary_report.md`
- 迁移 patch：`gomonkey-arm-migration/reports/migration.patch`（32 文件/499 行，无二进制）
- 原始源码校验：**与本轮起始基线一致**（全程只读，`check` 通过）
- 编译命令：`CGO_ENABLED=0 go build ./...`（鲲鹏原生）+ `go test -count=3 -gcflags="all=-N -l" ./...`
- 测试产物：`build/gomonkey_{root,integ}.test`（反汇编复核用）
- 完整证据链：`reports/fix_history.txt`、`logs/`（含失败轮日志）

**【修改统计】**

- 修改文件 32 个：新增 Go 源码 3 / Go 汇编 1 / 标签剥离 27 / 文档 1
- 编译尝试 2 次，修复错误 1 处
- 测试：16 用例全通过（覆盖率 80.2%），`-count=3` 稳定；基准：补丁调用仅 +3%（3.29 vs 3.19 ns/op）

**【必须执行】**

- [ ]  x86 双架构兼容性**运行**验证：本机无 x86（amd64 已交叉编译+vet 通过、文件集零扰动），建议在任意 x86 机器跑一次 `make test` 复核

**【建议关注】**

- darwin/arm64、windows/arm64 仍不支持（超范围，迁移前同样不可用，报告已披露）
- `creflect` linkname 在 go1.26 下已验证可用，但超出项目声明的 go 1.14 验证范围，Go 版本变更时建议复跑
- 21:06 WORK_DIR 曾被外部进程删除（疑并行会话轮转），迁移产物请及时归档，避免其他工具触碰该目录

**【本次迁移产出】**

- kunpeng_confirmed.md 新增登记：无（纯 Go 项目，无 ARM 专属依赖）

================================================
```



### 2.3 mockey

**优化点**

| 入口                                    | 优化内容                                                                                                                             | 实现形态                                   | 结果                                              |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------- | ----------------------------------------------- |
| inst/proxy_arm64.go · b.cond 栈检查分支    | 对被拷贝前缀中指向 morestack 的 b.ls 重编码为页内 veneer 绝对跳转（amd64 为原样拷贝，栈检查失败时分支跳飞），这是正确性增强，代价是构建期多一层重定位计划（+22 allocs/次）                         | 标量（imm19/26/14 位域重编码 + 16B 绝对跳 veneer） | 已采用（全量测试 4 配置全绿）                                |
| inst/inst_arm64.go · BranchInto       | 入口补丁以 MOVZ/MOVK 四条指令嵌入 funcval 地址 + X26 装载闭包上下文，全指令序列可被二次解码（支撑分层补丁），每调用开销与官方无显著差异                                                | 标量                                     | 已采用（LayeredPatch 测试通过，MockedCall p=0.072 无显著差异） |
| mem/write_linux_arm64.s · write 路径    | 完整缓存维护序列（DC CVAU 循环 → DSB ISH → IC IVAU 循环 → ISB，WORD 编码）+ 64KB NOP 雪橇隔离；对照侧（官方 main）同场景 2/10 轮执行到全零 proxy 页 SIGILL，本实现 10/10 全绿 | 标量（系统指令）                               | 已采用（稳定性收益实测；官方崩溃根因未归因，仅记录现象）                    |
| inst/disasm_arm64.go · GetGenericAddr | ADRP 页基对齐（(addr &^ 0xFFF) + PCRel）+ ADRP+ADD/BL 模式匹配，泛型字典定位一次命中，无 fallback 二次执行开销                                                | 标量                                     | 已采用（泛型测试全过，fallback 统计 0/N）                     |
| inst · buildRelocationPlan            | 建议项（未实施）：该计划目前在 PatchSize 与 BuildProxy 各执行一次，合并为单次并预估容量可回收构建路径约一半的额外 allocs（132→~118 预估），预期将 PatchCycle +3.95% 回退收窄至 ~+2%        | 标量                                     | 待验证（仅建议，未生成未实测）                                 |
**性能提升**

| 基准                               | 层级  | 迁移前 ns/op    | 迁移后 ns/op    | 提升     | 结论                                           |
| -------------------------------- | --- | ------------ | ------------ | ------ | -------------------------------------------- |
| PatchCycle（Build+UnPatch 完整流程）   | 端到端 | 369,800（±1%） | 384,400（±2%） | -3.95% | 显著变慢（p=0.000；绝对差 ~15µs/次，属 setup 期成本）        |
| LayeredPatch（两层嵌套构建）             | 端到端 | 759,700      | 786,600      | -3.54% | 显著变慢（p=0.000）                                |
| ConcurrentPatch-8（8 worker 并发构建） | 端到端 | 415,200      | 430,700      | -3.73% | 显著变慢（p=0.000）                                |
| MockedCall（补丁热调用）                | 内核  | 3,393        | 3,483        | -2.65% | 差异不明确（p=0.072 > 0.05）                        |
| OriginCall（hook→proxy→原体）        | 内核  | 5,272        | 5,291        | -0.36% | 差异不明确（p=0.264；对照侧 2/10 轮 SIGILL 崩溃，仅 8 有效样本） |
| GenericMockCall（泛型调用）            | 内核  | 6,478        | 6,444        | +0.52% | 差异不明确（p=0.315）                               |

**迁移报告**

```markdown
================ 鲲鹏迁移完成 ================
**状态：编译成功 · 全量测试通过（4 种配置全绿）**   总耗时：59 分 30 秒（6 个阶段）

【各阶段时长】
- 1 环境检测与准备：5 分 10 秒（鲲鹏 920 原生 aarch64，Go 1.26.11，DevKit 26.2.RC1，0 待确认项）
- 2 依赖分析与静态兼容性评估：10 分 03 秒（6 依赖全开源纯 Go，0 CGO/0 vendor，0 待切换）
- 3 用户确认与切换：1 分 49 秒（确认迁移；go1.26+go1.24 双版本范围）
- 4 源码迁移扫描与适配：17 分 43 秒（DevKit 扫描 0 规则/0 建议；按入口登记完成 9 文件 arm64 适配）
- 5 编译验证循环：24 分 45 秒（4 轮迭代，6 项 arm64 ABI 根因修复，最终全绿 + 3 轮基准）

【产物】
- 总结报告：`/home/clq716/Workspace/without-arm64/mockey-arm-migration/reports/migration_summary_report.md`
- 迁移 patch：`.../reports/migration.patch`（9 文件、1079 行，含 8 新增 + 1 构建约束修改）
- 原始源码校验：**与本轮起始基线一致**（原始仓库全程只读，未做任何修改）
- 编译命令：`GOTOOLCHAIN=local GOOS=linux GOARCH=arm64 go test -count=1 -gcflags="all=-N -l" ./...`（ARM 原生编译，鲲鹏 920 实机）
- 测试产物：`$WORK_DIR/build/root.test`（ELF 64-bit ARM aarch64）

【修改统计】
- 修改文件 9 个：源码 .go 6（5 新增+1 修改）/ Go 汇编 .s 3（新增）/ 构建配置 0
- 核心交付：`inst`（disasm/proxy/inst 三件套 + duff 降级）、`mem/write`、`sysmon` 蹦床、`getG`、gcflags 检测
- 编译尝试 6 次，修复错误 6 处（arm64 ABI 六大陷阱，全部留痕 fix_history.txt）

【测试与基准】
- ✅ go1.26.11 全量（7 包 ok）、✅ go1.26.11+`mockey_disable_ss,mockey_disable_stw`、✅ go1.24.6 全量（8 包，含 exp/iface，同时覆盖旧版 sysmon 偏移与 duff 降级路径）、✅ amd64 交叉构建+vet 无回归
- 基准（3 轮稳定，方差<2%）：打补丁+还原 ≈405µs/op、走补丁调用 ≈3.45µs/op、原生调用 ≈2.68ns/op
- 六项关键修复：usleep 蹦床参数槽+LR 自存、DC/IC 循环下溢、**BranchInto 闭包上下文 X26**（对应 amd64 RDX）、**MOVZ/MOVK 纯指令序列**（分层补丁可再解码）、**ADRP 页基语义**（泛型字典定位）、unsafe 模式容忍解码

【必须执行】
- [ ] x86 双架构兼容性验证：在 x86 环境执行 `GOOS=linux GOARCH=amd64 go test -gcflags="all=-N -l" ./...` 收口（本轮已完成 amd64 交叉编译+vet，源码层 amd64 仅一处构建约束修改，运行行为不受影响）
- [ ] 应用补丁：`git apply migration.patch`（基于 without-arm 分支 d2b2df9 基线，应用前确认工作区干净）

【建议关注】
- `-race` 配置未实测（race 符号在 arm64 存在且构建通过，建议 CI 补跑 race 任务）
- 目标平台为 linux/arm64；darwin/windows/arm64 不在鲲鹏目标内（与 riscv64 后端平台策略一致，迁移前该平台本就不可构建，非回归）
- go1.19~1.23 旧代码分支未实测（共享常量在 64 位布局下与 amd64 一致，风险低）；go1.27 建议条件允许时补验

【本次迁移产出】
- kunpeng_confirmed.md 新增登记：无（全部依赖为开源纯 Go，无切换诉求）
================================================
```

### 2.4 pid

**优化点**

| 入口                                     | 优化内容                                                                                                                                                                                              | 实现形态                                                      | 结果                                                |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- | ------------------------------------------------- |
| goid.Get()（github.com/choleraehyq/pid） | 新增 arm64 快路径汇编 goid_go1.5_arm64.s（3 条指令：读 R28 g 寄存器 → 按偏移取 goid 字段 → 存回返回值），配合 goid_slow.go 约束互斥切换。原 arm64 回退实现每次调 runtime.Stack 生成栈快照文本再字符串解析出 ID，有函数调用 + 栈快照 + 解析 + 堆分配四层开销；新实现直接读内存固定偏移，全部开销消失 | 标量（原 amd64 亦为标量指针链，无数据并行可向量化；SIMD P0 门禁不触发，无 NEON/SVE 候选） | 已采用（arm64 默认路径；TestGet 快慢对拍验证；nm 确认 Get.abi0 已链接） |


**性能提升**

| 基准                                          | 层级  | 迁移前 ns/op                                                          | 迁移后 ns/op                   | 提升          | 结论                                                               |
| ------------------------------------------- | --- | ------------------------------------------------------------------ | --------------------------- | ----------- | ---------------------------------------------------------------- |
| BenchmarkGet（Get() 单次调用，-benchmem -count=5） | 内核  | 3266~3319（64 B/op，1 alloc），实测 getSlow()，即迁移前 arm64 上 Get() 的真实实现 | 2.423~2.433（0 B/op，0 alloc） | ≈1365×，分配归零 | 显著加快（5 轮采样波动 <0.5%，方向第 1 轮即明确）                                   |

**迁移报告**

``` markdown
================ 鲲鹏迁移完成 ================
状态：编译成功   总耗时：43分41秒（6 个阶段，2026-11-23）

【各阶段时长】
- 1 环境检测与准备：21分31秒
- 2 依赖分析与静态兼容性评估：12分55秒
- 3 用户确认与切换：1分32秒
- 4 源码迁移扫描与适配：5分21秒
- 5 编译验证循环：2分22秒

【产物】
- 总结报告：/home/clq716/Workspace/kunpeng-migration/pid-arm-migration/reports/migration_summary_report.md
- 迁移 patch：/home/clq716/Workspace/kunpeng-migration/pid-arm-migration/reports/migration.patch（3 个文件，无二进制）
- 原始源码校验：与本轮起始基线一致，零修改（全部工作在隔离副本完成）
- 编译命令：GOTOOLCHAIN=local CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build ./...（原生 + amd64 交叉双验证）
- 编译产物：ELF 64-bit LSB executable, ARM aarch64（$WORK_DIR/build/goid_arm64.test；纯函数库，无独立可执行产物）

【修改统计】
- 修改文件 3 个：源码（.go）2 / Go 汇编（.s）1 / 构建配置 0
  1. 新增 goid_go1.5_arm64.go：Get() 声明（arm64 && gc && go1.5）
  2. 新增 goid_go1.5_arm64.s：arm64 快路径汇编（MOVD g,R14; MOVD g_goid(R14),R13; MOVD R13,ret+0(FP)）
  3. 修改 goid_slow.go：四个版本子句追加 !arm64（互斥处理，防重声明）
- 编译尝试 1 次，修复错误 0 处（一次通过）

【必须执行】
- [ ] x86 双架构兼容性验证：在 x86 机器的临时副本应用 migration.patch 后执行 go build ./... && go test ./...
  （amd64 源码零改动、交叉 build/vet 已通过，风险极低；运行回归需 x86 环境）
- [ ] Go 1.27+ 升级时按 fix_history 记录做布局前置检查（当前 go1.26.11 已实测通过）

【建议关注】
- 无遗留扫描风险项（DevKit 0 规则 0 建议）；无 Native/SVE 待验证缺项
- 待验证：Go 1.27 布局实测（signalSecret 字段差异不在 Get/GetPid 依赖路径，已静态核对）
================================================
```