---
status: current
covers:
  - scripts/plan9-analysis/plan9-cfg/lift.py
verified: c28fd647
---
# 函数行为视图 lifted.txt

[返回工具设计](AMD64静态分析工具设计.md)。`Report.write` 为每个函数生成 `lifted.txt`，与索引一起发布。它把已算出的操作、数据流边、区域、写点、事实和缺口排成可读的语句，供按区域阅读和回查。它不解析汇编，不重新匹配，也不改动任何事实。选择、覆盖、缺口和绑定在生成它之前已经确定。

## 读法

- 每条语句以 `bNNN/iMM` 开头，后跟源行号和原助记符。值沿用现有 ID：`bNNN/iMM:单元`、`entry:单元`、`bNNN:in:单元`（块入口的合流值，来源列在 `merge` 行）。内存操作数写成 `load位宽[地址]`，地址后给出基址和变址的值。常数写成 `#值`。
- 整宽、单定义的寄存器复制在后续引用处直接写成来源值，复制语句本身保留。结果后的 `.32` 表示只写入该单元的低 32 位。
- 有公式的运算写成赋值：算术与逻辑运算、移位与旋转、宽乘的低半和高半、除法的商和余数、扩展加载、地址计算。向量运算带通道位宽和个数。
- `类别名(...)`、`X formula unknown(...)`、`unknown X` 三种形式只列原操作、输入和输出，没有公式，不能当成已理解的函数。
- 分号后是说明：`gap`、`may trap`、`site`、`bound`、`state-write`、`abi-return`、`stack-local`、`read`、`caller reads`、`lane`。

## 结构

函数头给出 ID、宿主签名、帧、规模、标志省略口径、出口返回情况、跨调用方守卫交集 `preconditions`（若非空）、多指针参数写读重叠 `alias-risks`（若存在）和函数级缺口。其后按程序顺序列出入口块、循环、普通块和出口块，每块只出现一次，嵌套循环单列。

| 行 | 内容 |
|---|---|
| `preconditions` | 在完整且无未知调用的 Go 调用方集合上求交得到的守卫前置条件 |
| `alias-risks` | 多切片/指针参数并存且存在经参数写入外部状态时的重叠风险提示 |
| `loop` | 循环头、直接成员、嵌套循环；若识别到优化证据则在行尾附加 `[role=... stride=...B unroll=...x]` |
| `in`、`out`、`back` | 进入边、出口边（条件出口给出分支和判别式）、回边 |
| `carried` | 循环携带值的初值、回边来源、已证的步进或累加关系，以及寻址、数据、出口后使用三类用途 |
| `merge` | 块入口合流值的全部来源和前驱 |
| `risks` | 直接成员里的调用、陷阱、排序屏障、未知操作、状态写、返回槽写和未解析控制流 |
| 块头 | 前驱、后继、控制依赖 `guard`、出口缺失的结果槽 |
| `macro` | 宏实例的模板定义、调用位置、实参和覆盖的指令范围 |

归纳变量只在初值唯一、写入唯一且步进是常数时出现。回边上有多个写入时只列候选集合。

条件码使用 `architecture/amd64.json` 的 `conditions` 定义，`predicate` 中的标志与 `reads` 必须一致。单标志且来源明确时可附等价解释。复合条件保留全部判别式和来源，例如 `JGT` 为 `ZF==0&SF==OF`，不得简化为 `!=`。`SBB` 从差中再减去输入借位，`ADC` 向和中加入进位。

## 省略规则

没有读者的标志写入省略，省略数记入 `summary.json` 的 `lifted.flags_omitted`。函数有未解析的控制边或跳出函数的尾跳时，每个标志写入都列出，没有读者的记为 `unread flags`。合流值、读改写的两个事件、调用、陷阱和缺口始终保留。列表超过 16 项时给出数量，完整集合在原始明细里。

## 索引与接口

`summary.json` 和 `index.json` 的函数项带 `lifted`：`file`、`lines`、`bytes`、`flags_omitted` 和 `defects`。`defects` 是投影丢失或出错的操作数，必须为 0。旧导出没有这个字段，按视图不可用处理。`briefs.md` 的函数小节用 `Behavior view` 一行给出该文件的位置，旧摘要没有这一行。

投影模块是 `scripts/plan9-analysis/plan9-cfg/lift.py`。`project(function, ops, edges, regions, gaps, facts, bound)` 只接收 `Report.write` 已有的事实，返回 `View`：`text` 是全文，`lines` 逐行给出所属区域、操作、事件和值，`stats` 是展示计数。输入与导出目录里的 `function.json`、`semantics.jsonl`、`dataflow.jsonl`、`regions.json`、`gaps.json`、`facts.jsonl` 及 `matches.json` 的绑定同构，按目录重放得到相同文本。
