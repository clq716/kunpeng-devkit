# arm64 性能实现定式（写新内核前必读，实测提炼）

> 来源：原 SIMD 专项性能路线归并至算子路线时抽出，适用全部 Plan 9 迁移路线（手写 arm64 / NEON / SVE）。各定式为通用 arm64 性能实现知识，与具体指令集路线无关；内核分派见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md)「SIMD 前置门禁（P0）与内核分派」。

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

// ❌ 反式：函数变量钩子——init() 里替换函数变量 → 每次调用多一次间接跳转
var byteCopyFn = byteCopy
```

- 分发三要素：**build tags 定架构、ArchLevel 定档位、直接调用定路径**。
- 必须保留的运行期开关（负收益落选内核）放**冷路径**或用布尔变量 + if 包住直接调用，不用函数变量。
- 实测教训：Go（尤其 1.16 一类无内联闭包优化的版本）中，热路径函数变量间接调用在稀疏/小包场景可放大 20-40% 回归——钩子抽象本身就是性能回归源。
- 完整的目标档位阶梯（L0 纯 Go / L1 NEON / L2 SVE VLA / VL 特化带守卫）、逐路径档位保留原则（源侧停低档的热路径目标侧也不追高档）与 HWCAP 门控约定，见 [isa-tier-dispatch.md](isa-tier-dispatch.md) §3。

### 定式 2：asm/Go 分工契约——"asm 做稳态，Go 做边界"

1. **Go 侧预检查**：缓冲余量（`outBufferSlop`/`inBufferSlop`）+ 档位，不满足直接走 Go 路径。
2. **asm 只处理稳态主循环**（示例：整块字面量 run、完整距离码匹配）；遇到边界符号、畸形输入、缓冲尾部**提前返回**，不硬扛。
3. **errno 整数协议**：asm 返回 errno（0=完成、1=输入尽、负数=各类错误），Go 侧 switch 映射成 error，禁止 asm 内部调用 Go 运行时。
4. **尾部留给 Go**：`output[:len(output)-outBufferSlop]` 截断传入，asm 永远不会写越界，Go 负责收尾。

迁移任何 x86 asm 到 arm64 时先抄这个契约骨架，再填指令——契约错了正确性门禁（-race、对拍）很难兜住。

### 定式 3：指令集按瓶颈选，不按"显眼程度"选

| 瓶颈属性 | 指令集 | 写法与实测 |
|---|---|---|
| 串行位流依赖（示例：Huffman 表解码、bit-reader） | NEON 定宽 | 原生助记符；历史实测：此类内核汇编化端到端大幅提升 |
| 定宽打包逻辑（示例：token 打包、批量取位） | NEON | 原生助记符 |
| 变长批量吞吐（示例：变长 copy/compare、大块批处理） | SVE | WORD 编码（go1.16~1.24 cmd/asm 均无 SVE 助记符，见 go116-word-encoding.md）；仅在宽度收益处用 |
| 滚动哈希 | CRC32CW（需 FEAT_CRC32） | 原生助记符；历史实测为 LZ77 类匹配内核主收益来源；**先查逐指令等价映射再判断"语义不同"**（见 plan9 参考 §2.4） |

- 判断法：端到端 profile 按"耗时占比 × 可向量化程度"排优先级；串行位流类优先级最高（汇编化收益最大、向量化无收益）。

### 定式 4：匹配扫描类内核分级调度（档位 × 输入分块两维；以下代码以 LZ77 匹配为示例）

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
- 安全边界常量随内核版本走，禁止跨版本共用。
- 变长产出（示例：匹配串、变长 run）只在输出/提交预算能完整收尾时才留在 asm，否则回 Go——避免可恢复状态中途撕裂（历史案例：LZ77 mid-match 状态撕裂）。
- 分级调度缺失（只带高档内核）造成的档位差距在报告中显式声明为"预期差距"，不当回归追修。

### 定式 5：验证闭环（每轮迁移的固定动作序列）

1. **正确性门禁**（顺序固定）：`go build` → `go vet` → `-tags noasmtest` 对拍 → SVE 全套用例 → 全包测试 → `-race`。
2. **性能三口径**：对照参数逐项对齐（-cpu、-count、benchtime、档位/环境 hint），口径不齐会产生 +15% 量级的假差距，掩盖真实 ±2% 内的结论。
3. **回退/退化输入基准必跑**（凡带输入守卫或回退路径的内核强制）：执行规范与历史案例见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md)「阶段 5 及 6」择优纪律。
4. **残余差距二分定位法**：对热路径所有文件逐个 diff；**内容相同的文件直接排除**，第一个语义差异即为嫌疑点。
5. 结论只认端到端 benchstat geomean；判定细则（配对符号检验、同进程同轮、隔离复核）见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md)「阶段 5 及 6」。

### 定式 6：迁移工程的诚实报告规范

- 整体搬运已签收 arm64 资产与自研翻译**分开声明**——打平标杆证明的是验证体系，不是翻译能力。
- 未达标杆的残余差距如实量化并定位归因，不得以"微基准全面领先"替代端到端结论。

### 定式 7：稳态循环架构镜像（超大状态机内核的手法迁移）

LZ77 parse、Huffman 构建这类多状态机内核不做算子化，迁移时以"架构镜像"为质量标尺。**落第一行 arm64 汇编前，三表必须齐备**（v9 实测：翻译语义陷阱的定位成本远高于书写成本，三表缺失是返工主因）：

1. **寄存器角色表**：amd64 寄存器 → 语义角色 → arm64 归宿，全函数一张表。禁止靠局部记忆续写——实测教训：data 与 len1 先后落位同一寄存器（R10），中段按旧角色取值即产生错误匹配，修正 4 TEXT × 3 处模式。
2. **跨块活值表**：沿 CPG 定义使用边核对每个跨基本块活值，**含向量寄存器 spill 槽**——amd64 用 X0 同时承担 lookahead 与 data 恢复源（`SHRQ $+24, R9` 破坏 data 后 `MOVQ X0, R9` 隐式重载），逐指令表漏掉该重载即产生大量错误匹配；arm64 侧显式 `VMOV V0.D[0], R6` 重载。
3. **常量表**：结构体偏移与多常量变体参数**从 Go 类型定义机械推导**（如 `histogram{distanceCodes[31]uint32; literalCodes[287]uint32}` → +124B），禁止手工誊写——实测教训：level1/level2 直方图基址誊写错位（8192/8316/9332/10364 vs 65536/65660/66676/67708），靠生成变体时的常量 diff 才暴露；若项目只有单档，将静默写穿内存。

三表齐备后沿用既有规则：

4. **对等设计**：每个 amd64 手法（如 distance extra 预合并、token 预算分级、双 offset 稳态循环）在 arm64 侧找到对应表达（LSL/ORR 合并链、CBZ 分派、双指针稳态），不逐指令直译；**逐指令对应表仅作对照底稿，必须配数据流核对**（每个跨块活值的 def-use 逐条过），未核对即视为翻译未完成。
5. **策略可换**：回填策略允许不同（如 amd64 批量 x2 回填 vs arm64 按需展开），但必须满足同一契约（表内自洽 + 命中后全值比较）。
6. **变体生成必须脚本化且输出前断言**：多常量变体（如 4k/32k × L12/L15）以常量表驱动一个内核体生成多个 TEXT，脚本内置断言（替换计数、TEXT 数、标签唯一性）——静默的部分成功比彻底失败危害更大（实测：正则少一个空格导致 0 替换仍输出 "variants written"，产出无 TEXT 头的裸指令体）。
7. **同寄存器"移位加"陷阱**：amd64 `LEAQ (SI)(DI*4)` 直译为 `ADD R13<<2, R13, R13` 时源/目的重合，语义变为 (R13<<2)+R13 = 5×len——统一先 `LSL` 再 `ADD`，或确认源目的互异。
8. **实测为准**：镜像后的内核与其他候选同 workload 比较，无显著改善则撤回；接线前先用小输入 debug 驱动直调内核、逐值对拍真值（实测：62 字节良构输入一次性暴露角色混用/漏重载/次序颠倒三类缺陷）。

### 定式 8：位流解码状态机的模板组合配方

串行位流解码内核（Huffman 12 位查表 + 多符号解码 + 位缓冲续装）不做整内核模板化（状态机无法泛化），迁移时用**现有区域模板组合 + 手写状态骨架**：

| 解码阶段 | 复用模板/区域 | 说明 |
|---|---|---|
| 位缓冲续装 | `bitbuf-refill64` | 64 位缓冲 + 位计数的续装序列，编码已核验 |
| 表项提取与消费 | `bitfield-extract-consume` | 从缓冲拆 code/len 与符号位域 |
| 符号查表 | `u8-indexed-u32-lookup-sve` / `u32-indexed-lookup-sve` | 12 位查表即 2 级 8 位索引或直接 32 位索引 |
| 位缓冲提交 | `bitbuf-commit-le64` / `bitbuf-commit-le-exact` | lsb-first 提交与精确尾部 |
| 位流写出 | `bitstream-append-lsb-scalar` / `bounded-code-concat` | 编码方向复用 |

组合纪律：

1. **状态骨架手写、区域走模板**：主循环的分派/续跑状态（phase 游标、end-of-block）是 Go 层职责，asm 只接管"refill→lookup→emit"稳态序列；每段替换后以同入口差分验证（契约见定式 2）。
2. **分场景快路是解码收益主源**：短 entry 连续命中时用寄存器内位缓冲的 short literal burst；distance=1 用 broadcast copy 专路；通用 match copy 按距离选 16/8/4/2/1 字节块防越界读（`min(块, dist)`，见 sve-idioms 重叠回引约束）。
3. **组合分支优化以端到端为准**：单项分支优化（如 lit 分支重排）常为噪声级收益，组合后整体为正才保留；落选路径保留运行期开关（定式 5）。
4. **NEON 优先**：串行位流是定宽串行依赖，按内核分派矩阵走 NEON 助记符；SVE 候选仅在同入口实测反超时交付。

---

## 待补项清单（按目标机环境补齐）

- [ ] sve-idioms.md 中的模板从骨架补为可编译完整示例（路线 C' 的编码速查已补，见 go116-word-encoding.md）
- [ ] 择优打分函数权重默认值定稿（依赖典型目标机的 PMU 事件清单；每轮迁移按 P0-3 实测事件现算）
- [ ] NUMA 绑核方案（P0-3 中确认目标机多路拓扑，基准前绑核）
- [ ] perf PMU 事件清单按目标机实测（P0-3 每轮执行）
- [ ] 与 DevKit 天成 Code Optimizer（`--simd-target=sve`）的交叉验证流程
- [ ] 内核矩阵检测属性的 CPG 辅助识别（循环携带边/位宽指令族/访存形态；与 `plan9_tier_select.py` 同思路的机械辅助）
