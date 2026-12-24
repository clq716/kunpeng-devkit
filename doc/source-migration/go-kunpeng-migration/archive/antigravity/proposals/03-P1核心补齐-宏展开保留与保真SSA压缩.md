# 建议 P1（S4–S5）：宏展开边界保留与保真 SSA 语义压缩层

> 已归档，仅供追查历史。状态和替代文档见[归档索引](../../README.md)。

[返回总览](../README.md) · [返回总纲](01-第一性原理重构方案与演进顺序.md) · 对应问题：[P1](../problems/01-目标错位与语义压缩缺失.md)、[P4](../problems/03-查询表达力天花板与工作流脱节.md)

本阶段直接补齐当前工具最核心的缺失能力：当函数无纯 Go 对照且未命中整核/骨架时，把数千至两万行 amd64 汇编**无损压缩**成模型可以直接理解并据此编写 freestanding C 的结构化表示，而非输出 15 MB 原始 JSONL 或逼迫模型逐条读汇编。

## S4：前端保留宏展开边界，配合 IR 层同构展开块折叠

### 设计依据

真实 Go 汇编中超过 2,000 行的函数几乎全部来自两类重复展开：一是 Plan 9 `#define` 参数化宏/重复宏展开（密码轮函数、哈希海绵、大数乘法阶梯）；二是 `avo` 或手写生成的 4x/8x 循环展开块。当前 [preprocess.go](../../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/preprocess.go) 已经完整解析了宏定义与原源码行 `raw`，却在扁平输出后丢弃了宏调用身份，迫使下游对 21,888 条展开指令逐条建表和落盘。

### 修改内容与落点

1. **前端保留宏调用元数据**（[preprocess.go](../../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/preprocess.go) 与 [L282-L295](../../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/preprocess.go)、[main.go](../../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/main.go)）：
   - 在 `preprocessor` 中记录非内置用户宏的定义索引（宏名、形参列表、定义位置），并在输出行表 `p.lines` 中附带可选 `macro_call: {id, name, args, call_line}`（对展开出的多条指令共享同一个 `macro_call.id`）。
   - `main.go` 导出指令时透传精简的 `macro_id`，在函数顶层集中存一份 `macro_calls[]` 与 `macro_templates[]`（不向每条指令重复复制宏文本）。
2. **IR 层无宏展开的同构块折叠**（新增独立模块 `scripts/plan9-cfg/lifted_ir.py`）：
   - 对非宏展开（如 `avo` 生成）的超长直行基本块，按指令序列操作码与数据依赖拓扑做窗口化 α-等价检测（允许寄存器名重映射与立即数/偏移量参数化）；
   - 将连续重复 ≥ 3 次的同构子段折叠为 `repeat_template T_k(params...)` + 参数表，并保留原始首尾指令 ID 范围供溯源。

### 正反例

- **Good Case**：32 轮宏展开的分组密码函数（2 万指令）在摘要与提升视图中压缩为 1 份单轮模板（约 30–60 行 SSA 表达式）加 32 行参数表，模型一眼看清每轮数据流与轮密钥偏移，无任何语义丢失。
- **Bad Case**：把仅有相同助记符但控制流出口不同、或中间插入了外部内存写入的两段代码强行折叠成一个模板。同构折叠必须要求控制流边结构、内存副作用个数和寄存器依赖图完全同构。

## S5：在 `static_ir.py` 之上构建保真 SSA 规范化与紧凑伪 SSA 输出

### 核心原则：无损代数投影，而非猜测式反编译

与 Ghidra 反编译不同，保真 SSA 投影**不猜结构体类型、不猜变量语义名、不删除可观察副作用、不隐瞒未知指令**。每条输出语句与原始 L1 操作之间保持可逆的指令 ID 映射。

### 修改内容与落点

在 [static_ir.py](../../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/static_ir.py) 之后新增纯确定性变换管线（`lifted_ir.py`），输出紧凑的 `lifted.txt`（供模型读）与精简结构化 `lifted.json`（供下游查询与模式匹配）：

1. **死标志裁剪**：若某算术/逻辑指令写入的 `CF`/`OF`/`SF`/`ZF`/`PF`/`AF` 在 `reaching_def` 图中无任何使用者，则从提升表达式中省略标志副作用；仅在标志真正流向分支、`SETCC`、`CMOV`、`ADC`/`SBB`/`ADCX`/`ADOX` 时显式保留（通常直接消减 80%–90% 标志噪音）。
2. **常量、清零与整宽复制折叠**：将 `XOR R, R`、`SUB R, R`、`MOV $0, R` 统一归约为 `0`；将单定义整宽寄存器复制穿透折叠，减少临时寄存器接力。
3. **仿射地址表达式归约**：沿 `LEA` 与常量 `ADD`/`SUB` 归约出 `addr(base, index, scale, const_offset)`，并直接供给 [plan9_relations.py](../../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_relations.py) 的 `_interval`，一次性解决 `LEA 8(AX), BX; MOVQ (BX), CX` 与 `8(AX)` 的地址等价/不相交判定。
4. **归纳变量识别**：识别自然循环内形如 `v_next = phi(v_init, v_next + const)` 的标量/指针步进变量，标注步长、初值与出口守卫条件，明确与真实数据累加区分。
5. **结构化视图与未知显式保留**：
   - 按自然循环与支配关系将基本块组织为嵌套的 `loop` / `branch` / `block` 层级，每个块内对单消费者纯计算做有限深度表达式树内联（默认深度 ≤ 4，遇到内存写、多消费者、循环携带或未知指令立即断开为具名 SSA 变量）；
   - 结构已知但无代数公式的指令输出为 `v12 = x86_pabsd_128(v3) // b004/i7`；
   - 存在硬缺口、内存屏障、陷阱条件或不可归因写入的指令保留显式 `[GAP: reason]` 注释。

### 正反例

- **Good Case**：
  ```text
  loop b003 (iv: idx = phi(0, idx+1) < len, carried: acc = phi(0, acc_next)):
    v1 = load64(data + idx*8)          // b004/i0
    acc_next = acc + v1                // b004/i1
  return acc                           // b005/i0 -> ret+24(FP)
  ```
- **Bad Case**：省略可能触发陷阱的 `DIVQ` 注释、把内存读改写折叠掉中间读取时序，或者无限制内联表达式导致单行超过 500 字符难以阅读。

## P1 验收标准

1. **压缩比指标**：对开发集中 ≥ 1,000 指令的代表函数，`lifted.txt` 体积须小于原 `.s` 对应函数文本的 35%，且相对 `semantics.jsonl` 压缩 ≥ 20 倍；对宏展开超大型函数（≥ 5,000 指令），压缩比相对 `semantics.jsonl` ≥ 50 倍。
2. **无损保真指标**：新增确定性单测校验四项硬不变量：每个内存读/写事件在提升输出中恰好对应一次且顺序不变；每个活跃条件码消费点可追溯到精确定义；每个 `GAP`/陷阱/调用边界在 `lifted.txt` 中 100% 显式保留；所有输出行附带可回查原始 `bXXX/iY` 指令 ID。
3. **模型可消费性验证**：挑取 2–3 个无纯 Go 对照的中大型函数做对照实验，让模型仅读取 `briefs.md` + `lifted.txt`（不读原 `.s`）编写 freestanding C，测量一次编译通过率、差分通过率与返工轮数。
