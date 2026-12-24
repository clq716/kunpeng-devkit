# 阶段 4 的 AMD64 静态分析优化方案

> 已归档，仅供追查历史。状态和替代文档见[归档索引](../README.md)。

范围限于 Go Plan 9 源码迁移。沿用现有 CPG、算子库、优化库及其映射，保留六阶段流程。
固定项目集只作为回归输入，分析产物写入独立目录。

## 要解决的问题

- 汇编操作缺少读写角色会使依赖它的指令全部失去证据。优先复核多目的寄存器、条件码和隐式读写。
- 同一基本块、相同值 ID 和期间无任何写入这三个条件过严，漏掉跨块、循环合流和无关写入。
- 同一函数内的多个查表站点可能来自不同分支。仅用模式名或指纹不能确认某个实现的替换范围。
- 语义事实、原语绑定、整函数替换分别计数。局部命中不应吞掉未覆盖部分。

## 分工与顺序

| 层 | 引擎维护 | 文本资产维护 |
| --- | --- | --- |
| L1 | 从可达定义得到值、操作、访存事件、区域、控制边。未建模的副作用保留缺口 | 指令形状、角色、位宽、隐式寄存器和条件码 |
| L2 | 按字段类型校验、索引连接、检查值流和控制顺序 | 清零、乘移、带掩码校验、变址读写等基础行为 |
| L3 | 有限关系求证、来源归并、按依赖顺序复用已证事实 | 同址读后写、散列查表、历史位置差和二次访问等组合 |
| L4 | 在同一站点核对证据、契约、外部使用和覆盖冲突 | 算子所需模式、参数、边界和实现引用 |

先修复 L1，再统一 L2/L3 查询，最后收紧 L4。已有事实名称及下游参数尽量保留。
识别算子与实现适用性分别报告。无充分证据时允许仅识别到基础行为。

## 查询边界

资产只能在有限关系上选择、连接、投影。不同实现可输出同一种事实，字段类型必须一致。
禁止脚本、任意调用、递归、用户循环及自定义路径。所有图计算固定在引擎。
规则按依赖拓扑排序。每次求证返回 proven、disproven 或 unknown，只有 proven 产生事实。
操作、索引、候选、图访问和结果均消耗函数预算。耗尽时保留已证事实并标明中断位置。
诊断与证据可按函数独立回放，合流来源与被匹配的操作分开保存。

## 验收

1. 先通过资产严格校验。类型错误、循环引用、无连接键、未声明语法均须拒绝。
2. 用合成正反例检查分支旁路、循环初始化、不同掩码、未知别名、中间写入和共享结果。
3. 冻结 CPG 回放按实际读写站点去重。多个到达定义不得产生多份同一查表更新，且不得推断整函数可替换。
4. 在外置完整回归通过后，对同一清单、构建上下文和文件摘要复测。分别比较直接缺口、传播缺口、各级覆盖、唯一绑定、未决关系和预算耗尽数。抽查新增绑定及降级原因。
5. 新算子优先补 JSON 和正反例。仅当缺失通用指令语义、关系或求证能力时改引擎，新增关系需说明类型、真值条件、未知条件及成本。

参见[工具设计](../../analyze/AMD64静态分析工具设计.md)和[测试方式](../../analyze/AMD64静态分析工具测试.md)。

## 最小回归样例

在仓库根目录执行下列命令即可单测关系和资产，不需要 Go 环境。输入模拟两个定义合流后，以同一地址完成读取、减法和写入。对照组依次改变掩码、引入未知入口、插入可能别名写入以及耗尽预算。

```bash
python3 -B - <<'PY'
from pathlib import Path
import sys
base = Path("migration/source-migration/go-kunpeng-migration")
sys.path.insert(0, str(base / "scripts"))
from plan9_patterns import load_patterns, match
program = load_patterns(base / "assets/plan9-analysis")

def op(i, kind, **kw):
    return dict(id=f"i{i}", kind=kind, block="body", **kw)

def sample(mask=255, other="b", extra=()):
    ops = []
    for i, value in enumerate(("a", "b")):
        ops += [
            op(i*2, "crc32c", width=32, old_constant=0, src=f"k{i}", result=f"h{i}"),
            op(i*2+1, "and", width=32, old=f"h{i}", constant=mask if i else 255, result=value),
        ]
    addr = dict(base="table", index="slot", offset=0, scale=2, width=16)
    return ops + [
        op(4, "sub", memory="read", merged={"slot": ["a", other]}, loaded="old",
           src="old", old="current", result="delta", **addr),
        *extra,
        op(5, "copy", memory="write", store="current", **addr),
    ]

def hits(**kw):
    facts, gaps = match(program, sample(**kw))
    assert not gaps
    return [f for f in facts if f["kind"] == "history-distance"]

hit, = hits()
assert hit["operations"] == ["i4", "i5"] and len(hit["sources"]) == 2
assert not hits(mask=127) and not hits(other="entry:DX")
assert not hits(extra=[op(6, "copy", memory="write", base="unknown-base", offset=0, width=16)])
assert match(program, sample(), budget=1)[1][-1]["reason"] == "budget-exhausted"
print("PASS")
PY
```
