---
status: current
covers:
  - scripts/plan9-analysis/plan9_relations.py
  - scripts/plan9-analysis/plan9_patterns.py
verified: ef740ee4
---
# AMD64 行为与组合资产的关系规范

路径相对 `assets/plan9-analysis/`。L2 放在 `behaviors/`，L3 放在 `patterns/`。两者使用同一查询格式，示例取自 `patterns/masked-crc32c-table-update.json`。

```json
{
  "schema_version": 2,
  "id": "masked-crc32c-table-update",
  "emits": "hash-table-update",
  "match": {"pair": "indexed-read-before-write"},
  "where": [
    ["uniform_source", "$pair.index", "masked-crc32c", "result", ["mask"]]
  ],
  "emit": {
    "event": "$pair.event", "update": "$pair.update",
    "index": "$pair.index", "base": "$pair.base", "width": "$pair.width",
    "loaded": "$pair.loaded", "store": "$pair.store", "result": "$pair.result"
  }
}
```

## 有限关系

每个函数独立计算。对每个别名，从其类型的有限行集中选一行。所有约束成立后，按 `emit` 投影字段。具有相同类型、操作序列、绑定和来源的事实只输出一次。事实可重叠，唯一绑定按操作 ID 另计。

- `id` 唯一。`emits` 是输出类型，同层多个生产者的字段名和类型必须一致。依赖图必须无环。L2 只读 L1，L3 至少依赖一种已声明的事实。
- `match` 按文件中声明次序连接 1 至 16 个别名。顺序决定索引方向和证据排列，程序执行顺序须用关系求证。禁止重复键。
- `where` 最多 64 个条件，全部按逻辑与解释。可用多个生产者表示不同变体。只差左右操作数次序的变体写可选字段 `symmetric`，最多 4 组 `[别名, 字段, 字段]`，编译时展开并以同一 `id` 去重。`emit` 投影 1 至 32 个字段，禁止拼接或执行表达式。
- `$别名.字段` 是类型引用。值 ID、事件、整数、访存方向不能混用。缺失字段不能通过比较，`ne` 同样要求双方已知。
- `eq/ne` 用于同类型比较，`lt/le/gt/ge` 限整数。`in` 接受 1 至 32 个同类字面量。字面量只允许整数或规定的访存方向。
- `sum_eq(a,b,c)` 仅检查三个已知整数字段满足 a + b = c。它不能生成新字段或建立索引。例如向量左右移位数之和须等于通道位宽，另须核对方向、来源和非零范围。

操作包含值角色 `src/old/result`、地址 `base/index/offset/scale`、宽度 `width/write_width` 及已证常量 `constant/src_constant/old_constant/constant_result`。同名寄存器的不同定义具有不同值 ID。

`src/src2/src3` 对应 Go 操作数的第一至第三个位置，仅投影纯读角色。`old` 是读改写前的值。`cf_in/cf_out` 和 `of_in/of_out` 按标志分别连接，未定义的输出不得用作进位证据。

`lhs/rhs` 统一未掩码、同宽向量寄存器的数学输入顺序。破坏式双操作数运算的左值为旧目的，独立目的形式取靠近目的的源为左值。`lane_bits` 描述通道位宽，不能用整个寄存器宽度代替。

`prefix_event` 引用同块的重复前缀。`source/destination/count/direction` 是传送的输入值 ID。以 `direction` 连接 `df_out` 可确定方向。填充取源寄存器的低 `width` 位，复制取源地址。动态总范围不得投影为普通定长访存事件。

`memory-access` 以 `memory` 区分读写，`event` 指向所属操作。`loaded` 是读入的内存值，`store` 只记录已知写入值。复制读的 `result` 取寄存器结果，算术读则取 `loaded`。例如从内存减去一个数和用内存值作减数的读写角色不同。

## 六类固定谓词

以下参数中 `v`、`w` 为值引用，`a`、`b` 为事件引用。方括号内的可选参数仅用于指定位数或字节偏移。

| 谓词与参数 | 成立条件 |
|---|---|
| `value_flow(v,w,mode[,n])` | 从 w 的全部定义反向追溯至 v。identity 接受同一值和整宽复制。zero_extended、sign_extended 要求相应扩展。low_bits 保留低 n 位，1 ≤ n ≤ 64。address_offset 表示单基址加固定 n 字节，立即数按 imm32 符号扩展 |
| `uniform_source(v,kind,result,keys)` | 所有可达来源组成非空集合，每个来源都有 kind 事实的 result 与之相等。所有匹配行投影到 keys 后只有一个元组。入口来源未决、缺口或无初始化的环不能通过 |
| `precedes(a,b,scope)` | block 为块内严格在前。function 要求严格支配。iteration 还要求同层且无需跨回边。carried 要求能证明跨相邻轮次，所有相关回边均经过起点 |
| `guarded_by(a,b,outcome)` | 分支 b 的 taken 或 fallthrough 边支配 a。两侧都可到达的汇合点不能通过 |
| `memory_relation(a,b,mode)` | 基址和变址在本块内沿整宽复制、取址和 imm32 符号扩展的常量加减归约后比较半开字节区间，按模 2^64，跨回绕点同样适用。equal 相等，contains 左含右，overlap 交集非空，disjoint 交集为空。合流值与跨块定义不归约，各自作为独立符号。根、索引或比例不同只得 unknown |
| `memory_stable(a,b)` | 同轮 a 严格先于 b，所有路径上的中间写入均与 a 不相交。起点为读改写时，读后的写入也会阻断。不能代替端点同址判断 |

## 代价与证据

每个后续别名必须能按值或事件等值、等址、从源到目标的值流、从分支到受保护事件的控制关系之一建立索引。数字相等和程序顺序不能独立连接两个集合。引擎不展开迭代次数，不允许资产编写循环或图遍历。

每函数默认 250000 个工作单位，按操作、索引行、候选、图访问和输出证据计费。耗尽时在 `gaps.json` 报告 `budget-exhausted` 及规则 ID，已有事实保留。函数有两个以上自然循环时，再给主预算的四分之一作尾段：排除耗尽点所在的分组，其余循环和循环外的代码平分配额继续查询，尾段用尽的缺口带 `phase: tail`。其他情况停止余下的查询。

`relations.json` 只统计实际调用的谓词。未进入索引、缺字段或较早被过滤的候选不计入。proven 可以继续，disproven 表示反证，unknown 表示证据不足。后两者均不能产生该条事实。

同址读后写必须同时满足等址和稳定性。若中间仅写了可证明不相交的字节，可以命中。若中间可能经其他指针写入同址，则保留独立读写事实。掩码不一致时保留读后写，不能升级为统一的散列查表更新。

`sources` 引用来源事实，`source_operations` 列出其起始操作。二者均与本站点的 `operations` 分开。历史位置差只证明减法及关联的查表更新，无法单独证明压缩格式、读写边界或整函数等价。
