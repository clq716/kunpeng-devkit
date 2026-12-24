---
status: current
covers:
  - scripts/plan9-analysis/plan9_regions.py
  - assets/plan9-analysis/recognition/regions.json
verified: ef740ee4
---
# AMD64 宽乘法与归约判定

阶段 4 区分三件事。指令产生了哪些值，哪些值能由已有原语提供，整个函数的行为能否由标准内核覆盖。前两项成立时，未证明的控制流、访存和其他计算仍须保留。

## L1 和 L2 如何表达两个结果

`assets/plan9-analysis/instructions/amd64.json` 的 `wide_products` 声明输出位置。寄存器名表示隐式写，数字表示从零开始的操作数下标。指令族同时声明隐式输入、读写角色和位宽。布局与角色冲突时停止加载资产。

| 形态 | 输入 a | 输入 b | 低半部 | 高半部 |
|---|---|---|---|---|
| `MULQ src` | 旧 AX | src | AX | DX |
| `MULXQ src, R8, R9` | 旧 DX | src | R8 | R9 |

输入和结果按到达定义区分。同名源与目的可分别引用旧值和新值。两个目的相同、上游有缺口或缺少任一半部时，不得发出完整乘积事实。32 位乘法与 64 位乘法不可共用同一份宽度证明。

`behaviors/limb-product-*.json` 将 `multiplicand`、`src`、`product_lo`、`product_hi` 投影到同一 `limb-product`。对 64 位无符号输入，令 B = 2⁶⁴，则 a × b = lo + B × hi，且两半均在 [0, B) 内。

## L3 怎样保留两条进位链

`patterns/limb-product-adx-*.json` 分别处理乘积作为显式源或旧目的的情况。低半部进入 ADOX，高半部进入 ADCX。规则核对同一乘积、位宽、事件次序和输入值，禁止仅凭指令相邻合并。

`limb-dual-product-sum` 用同一事件和进位值连接已有的 `limb-dual-carry`。设 X 和 Y 为两组双字输入，R 为双字结果，每组按低字加 B 倍高字解释。此时满足

```text
X + Y + a × b + cf_in + of_in = R + B² × (cf_out + of_out)
```

两条进位可能同时为 1，后续还可能单独使用其中一条。即使总和相同也不能交换 CF 与 OF。不得由这一局部事实推导整段大整数运算已完成。

## L4 怎样核对替换范围

`assets/plan9-arm64/atoms/primitives/crypto_storage_ops.json` 中的 `kp_u64_product` 复用 `kp_u64_mul_wide`，返回结构体。其识别契约为

```json
{
  "pattern": "limb-product",
  "parameters": ["a", "b"],
  "input_load_bits": {"b": 64},
  "result": ["lo", "hi"]
}
```

- 该原语的 `binding_role` 是 `advisory-inline`。站点核对通过后写入 `matches.json` 候选的 `advisory_sites`，不占用操作，也不进 `bindable`。下面的规则对占用操作的绑定同样适用。
- `analysis_binding.result` 为单个字段名时沿用单值输出。列表允许 2 至 8 个互异的值字段，与参数名不能重叠，顺序须对应实现的返回成员。
- 多值绑定的 `results` 将每个成员映射到原指令的值 ID。`live_results` 记录切片外、回边或调用方仍使用的成员。若标志等其他结果仍被使用，保留原计算并报告 `shared-output`。
- 当 b 来自内存时，`required_loads` 指出原读取位置、位宽和加载值。实现方必须在该位置保留读取。乘积的绑定不覆盖后续的进位合并。

## 整函数归约需要额外证据

对单切片整数归约，`scripts/plan9-analysis/plan9_regions.py` 检查唯一自然循环的入口、迭代体、返回路径和全部可达块。`recognition/regions.json` 的 `ascending_index_guards` 声明继续迭代的分支边和比较中下标的位置。

1. 参数、结果槽与初始化可证。切片数据和长度来自准确的 FP 槽位，下标和累加器均为零。排除额外读取、写 SP 和部分清零。
2. 入口先比较下标与长度，空切片直接退出。每轮读取当前下标对应的一个等宽元素，合并一次，步长为 1。可以先加载再合并。
3. 退出时直接写入累加器。只在同一站点给出 `iteration_domain=entire-slice`、`initial_value=0` 和 `result_flow=direct`，用 `fold_evidence` 回查指令。内核还要核对签名、合并操作、位宽、所有出口和分析缺口。

例如按长度遍历 `[]uint64` 并逐项相加有机会使用 `u64-sum`。改用容量、先自增、每次加常数、带进位相加或者返回前加工结果都不满足该契约。展开循环及多累加器不在这项证明的范围内，保留局部事实。已登记的展开形态由 `regions.json` 的 `whole_profiles` 按整核模板识别。

## 复测

在仓库根执行以下定向测试，再按[测试文档](AMD64静态分析工具测试.md)运行全量回归和固定语料对比。

```bash
T=migration/source-migration-test/go-kunpeng-migration-selftest
python3 -B -m pytest -q -p no:cacheprovider "$T"/testcases/test_scripts/test_analysis_{limb_assets,limb_composition,product_binding,regions,reduction_contract,contracts,corpus_scores}.py
```

对照 `semantics.jsonl`、`facts.jsonl`、`matches.json` 和 `residuals.json`。一个操作最多属于一份绑定，绑定与剩余操作须完整覆盖可达操作。完整内核必须有相同的所选 ID 和适用性证据，缺口、剩余操作均为零。
