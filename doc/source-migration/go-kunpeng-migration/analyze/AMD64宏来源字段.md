---
status: current
covers:
  - scripts/plan9-analysis/plan9-cfg/macro_origin.go
  - scripts/plan9-analysis/plan9-cfg/preprocess.go
verified: ef740ee4
---
# 宏定义、调用实例与指令来源

[返回工具设计](AMD64静态分析工具设计.md)。Go 前端在提取 CFG 时登记宏定义和调用实例，展开仍由 `gasm-sdk` 完成。去掉下列字段后，指令、操作数、控制流、定位和诊断与新增前逐字节相同。

## 字段

ID 在所属函数内唯一，按指令的源码顺序编号，父调用先于子调用。文件都是相对项目根的显示路径。

| 位置 | 字段 | 含义 |
|---|---|---|
| 函数 | `macro_templates[]` | 本函数的调用引用到的宏定义，以及这些调用的 `inner` 引用到的定义，每份定义只出现一次 |
| 定义 | `id`、`name` | `t1` 起编号，宏名 |
| 定义 | `file`、`line`、`column` | `#define` 里宏名记号的位置 |
| 定义 | `version` | 同名宏的第几次有效定义，从 1 起 |
| 定义 | `parameters` | 形参名，按顺序。对象宏没有这一项，`[]` 表示零形参的参数宏 |
| 定义 | `body` | 语句数组，每条语句是记号文本数组。块注释已删，行注释起截断，续行和分号都是语句边界 |
| 定义 | `text` | 正文的逐字原文 |
| 函数 | `macro_calls[]` | 本函数指令引用到的调用及其祖先 |
| 调用 | `id`、`template` | `m1` 起编号，引用 `macro_templates` 的 `id` |
| 调用 | `file`、`line`、`column` | 调用名记号的书写位置 |
| 调用 | `instance` | 同定义同书写位置的第几个实例，从 1 起 |
| 调用 | `arguments[]` | `parameter` 到实参逐字原文 `value` 的对应。括号内的逗号不分隔实参 |
| 调用 | `attribution`、`inner` | 见下节。`inner` 引用 `macro_templates` 的 `id` |
| 调用 | `parent`、`origin` | 重复宏展开栈里的上层调用和最外层调用，只有预处理器拆分的重复宏才有 |
| 调用 | `first`、`last`、`count` | 归属本调用及其下层的指令区间，指令 ID 连续 |
| 指令 | `macro_id` | 引用本函数 `macro_calls` 的 `id`，普通指令没有这一项 |
| 函数 | `macro_incomplete` | 登记的调用数超过 65536 后为 `true`，之后的指令不再带 `macro_id` |

## 关联依据

SDK 展开宏时把展开记号全部盖上调用名记号的行列，内层调用因此与外层同位置。语句首记号的位置等于某次调用的名记号位置时，这条语句就属于该次调用。前端在 `restore` 改回原始行号之前用预处理源的行列完成关联。

普通参数宏至少能定位最外层实例。`attribution` 说明指令与模板语句的对应程度：

| 取值 | 含义 | 读取方式 |
|---|---|---|
| `direct` | 展开不增减语句：内层只有单语句的对象宏，实参非空且不含分号。每条指令对应模板的一条语句，模板里不是指令的语句（如 `TEXT`、标签）没有对应指令 | 把形参一次性换成 `arguments`，实参里的名字不再按形参替换；再把 `inner` 里对象宏的名字换成各自的 `body`，与 `first` 到 `last` 的指令逐条比较 |
| `traced` | 重复宏（`A; B;` 形式的对象宏）由预处理器逐层拆分 | 下层调用各有记录，按 `parent` 取子女，区间等于子女区间之和 |
| `outer` | 内层有参数宏或多语句对象宏，或实参为空、含分号。指令数可能与模板语句数不同 | 只能定位到本次调用，不得把指令归到 `inner` 里的内层模板 |

`inner` 里的定义随调用一起出现在 `macro_templates`，用来回查缺失的层次。它们只说明这些宏在调用时已定义、并且出现在展开体里，不表示已经逐层展开。`traced` 调用没有 `inner`。

没有 `macro_id` 的指令按普通指令处理。无宏输入不带任何上述字段。

## 正反例

- 正例：`#define APPLY(r) ADDQ $STEP, r` 以 `APPLY(DX)` 调用，`STEP` 是 `#define STEP 3`。归属 `direct`，`inner` 引用 `STEP` 的定义，按模板和别名能还原出 `ADDQ $3, DX`。
- 正例：`MIX(BX, 3); MIX(SI, (1+2))` 同行两次调用，列号 2 和 14 各有一条记录，`arguments` 分别是 `BX`、`3` 和 `SI`、`(1+2)`。
- 正例：`#define PAIR LEAF; LEAF;` 里的 `LEAF` 在 `PAIR` 正文出现两次。两次展开的指令还原后行列相同，靠两条记录区分：书写位置不同，`column` 各异，`parent` 都指向 `PAIR` 的那次调用。
- 反例：`#define OUTER(a, b) INNER(a); INNER(b)` 以 `OUTER(3, 5)` 调用，两条 `INNER` 都盖着 `OUTER` 的位置。只发布 `OUTER` 的调用，`attribution` 为 `outer`，两条指令保留各自的 ID。
- 反例：`#define M(x) x` 以 `M(NOP; INCQ AX)` 调用，实参里的分号把一条模板语句拆成两条指令，归属 `outer`。
- 反例：把 `outer` 调用里的指令按 `inner` 折叠成内层模板的实例，或给未带 `macro_id` 的指令补来源。

## 验证

```bash
T=migration/source-migration-test/go-kunpeng-migration-selftest
python3 -B -m pytest -q -p no:cacheprovider "$T"/testcases/test_scripts/test_zcode_a2.py
```

用例覆盖连续三次参数宏、包含与别名、重复宏、同行两次调用、取消后重定义、失效分支、递归与展开超限、改变语句结构的实参和内层宏、嵌套调用不可定位、无宏对照、重复提取、旧 CPG 重放和构建清单。

`cpg.json`、内存重建和导出都保留上述字段：`function.json` 带函数级的 `macro_templates`、`macro_calls` 和 `macro_incomplete`，宏展开出的操作与图的指令节点带 `macro_id`。缺列号的旧 CPG 把列号记为 0，可以重放，没有宏字段。
