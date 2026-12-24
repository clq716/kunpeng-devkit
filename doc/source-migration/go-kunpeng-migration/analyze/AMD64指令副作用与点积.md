---
status: current
covers:
  - scripts/plan9-analysis/plan9_isa.py
  - scripts/plan9-analysis/plan9-cfg/effects.py
  - scripts/plan9-analysis/plan9-cfg/avx_effects.py
  - scripts/plan9-analysis/plan9-cfg/static_ir.py
verified: ef740ee4
---
# AMD64 指令副作用与点积

阶段 4 的 L1 从类型化操作数和指令表提取读写，L2、L3 按事实连接值，L4 只为满足实现契约的站点生成绑定。这里的路径以 Skill 根目录为基准。

## 如何判断一条指令是否能使用

- `assets/plan9-analysis/instructions/amd64.json` 描述操作数角色、位宽、隐式读写、条件码和通道属性。读取架构表时展开形态并检查冲突。编码约束由 `scripts/plan9-analysis/plan9_isa.py` 和 `scripts/plan9-analysis/plan9-cfg/avx_effects.py` 核对。
- `scripts/plan9-analysis/plan9-cfg/effects.py` 在重放时重新生成副作用。`cpg.py` 按可达路径计算定义、活跃值和未定义条件码。`static_ir.py` 生成局部值 ID，并将缺口传播给实际使用者。
- 一条操作可同时有正常路径的读写和未解决的条件。先查 `semantics.jsonl`，再查 `gaps.json`。没有未知指令仍可能缺少返回、异常、写入或输入范围的证据。
- 只声明读写结构和编码约束的指令族以 `formula-unknown` 为操作名，如 `XGETBV`。命中后照常展开读写、访存与栈变化，并带 `unmodelled-instruction-formula:<助记符>` 缺口，不生成常量、通道公式或可绑定结果。未知只沿该指令的输出传播，结构未知的指令仍按可能改写全部寄存器处理。该缺口在 `gaps.json` 归入 L1/G6/P1；公式未建模时保持缺口，不补造公式。

| 形态 | 能证明的事实 | 必须保留的条件 |
|---|---|---|
| `DIV`、`IDIV` | 正常返回的商和余数。字节除法写 AL、AH，其他宽度写 AX、DX 对应位段 | `traps` 包含除数为零和商溢出。不得据此替换可能触发异常的站点 |
| `BSF`、`BSR` | ZF 反映输入是否为零 | 零输入的扫描结果未定义。局部先按源宽度检查常量，无法证明时保留 `result_requires_nonzero`，并记 `result-requires-nonzero-source` |
| 移位与旋转 | 数据结果和条件码分开。有效计数为零时传递旧条件码 | 变量计数可能产生未定义的 OF，窄逻辑移位还需检查 CF。仅使用相应标志的操作继承该项缺口 |
| `PUSHQ` | 使用压栈前的源地址和值，按隐式栈变更计算新 SP。立即数按编码符号扩展 | 内存源有两个访问。不得折叠成单地址，也不得自动视作已有栈槽的逆操作 |

正例中，`DIVQ` 后先执行 `CLC`，后续 `ADCQ` 得到确定的 CF。若改用 `SHRQ $0, BX`，则 CF 延续此前的不确定性，BX 的数据结果仍可用。`ROLB $8, BL` 数据旋转一整圈，CF 来自旋转结果，OF 未定义。

`undefined_flag_inputs` 记录到达使用点的未定义标志。工具不做叶函数摘要，调用按保守读取集合处理。跨函数限制见[调用与访问边界](AMD64调用与访问边界.md)。

## 从原始字节恢复指令

`raw_encodings` 可变位填零，拼接完整的小端 `BYTE/WORD/LONG` 后复用助记符校验。续接须有 `raw_prev_id`，不得跨对齐或标签。DATA 引用的函数不拼接。重放核对 `encoding_evidence` 与节点和边，缺证须重提。

- 无 REX 的 `PABSD`、`PMINUD`、`PSRLL` 限 X0 至 X7，保留 XMM 以上旧值。4×32 位通道取绝对值保留最小负数位模式，最小值按无符号比较。移位计数 0 至 127，≥32 时结果为零。
- `0f 01 d0` 只恢复 `XGETBV` 读写，保留公式缺口。`plan9_source_disposition.py` 判断探测函数在 ARM64 上是否用得到时，逐字节一致才认作这条指令。
- `PREFETCHW`（`0f 0d /1`）仅认基址加有符号 disp32，禁前缀和 SIB。只读基址，无数据访存。
- `66 0f 72 d2 0c` 还原为 `PSRLL $12, X2`。未登记寻址、跳入中段或未知字节均保留整函数原始控制流，严禁猜解后缀。

## 从点积到绑定

对于无掩码寄存器形式 `VPDPBUSD X1, X2, X3`，每个 32 位通道执行以下运算。输入为有符号字节向量 S、无符号字节向量 U 和旧累加器 A。

```text
S = X1, U = X2, A = old(X3)
new(X3)[j] = (A[j] + sum(U[4*j+k] * S[4*j+k], k=0..3)) mod 2^32
```

1. L1 核对目标旧值、源顺序、寄存器宽度和编码。直接助记符与 `BYTE`、`LONG` 拼成的 VEX 形态保留不同证据。后者仅接受完整的五字节寄存器编码，禁止跳入拼接中间。
2. L2 的 `behaviors/vector-dot-u8-i8.json` 绑定 `old`、`src2`、`src` 和 `result`。三者不能投影成普通二元运算的两个输入。带掩码或内存源时不得套用此寄存器契约。
3. L3 的 `patterns/vector-dot-u8-i8-chain.json` 要求第二次累加读取第一次的结果。`vector-dot-u8-i8-sum.json` 要求两项不同的结果直接进入等宽 32 位通道加法。两条规则都约束同块顺序。
4. L4 的 `assets/plan9-arm64/atoms/primitives/quant_ops.json` 映射到同名头文件。128、256、512 位各有独立形参和返回类型。绑定前核实掩码、位宽、活跃高位和站点外读取。不得据此推断整个函数的归约方式。

反例中，两次点积写同一个寄存器，但中间完整覆盖过它。可以保留两个独立的 L2 行为，不能发布累加链。另一个反例是将同一结果加到自身，不能据此发布两个不同点积的求和事实。

## 提取诊断与复测

`inactive_diagnostics` 只保留已核实当前构建未选中文件的诊断。构建约束不明、活动输入损坏和缺少必要头文件仍需报告。无活动入口与未能分析须分别统计。

在仓库根执行定向检查。测试使用合成输入，包含 Go 编码对照、CPG 重放、错误匹配拒绝、Clang 交叉编译和标量结果对照。主机支持 ARM64 时另行执行原生点积测试。

```bash
T=migration/source-migration-test/go-kunpeng-migration-selftest
python3 -B -m pytest -q -p no:cacheprovider "$T"/testcases/test_scripts/test_analysis_{raw_encodings,simd_dot,dot_assets,divide,shift_flags,conditional_values,push_inputs,call_memory,call_liveness,abi_forwarding,inactive_diagnostics}.py
```

维护规则参见[资产维护](AMD64静态分析资产维护.md)。修改后仍须按[测试步骤](AMD64静态分析工具测试.md)运行全量回归和固定语料对比。交叉编译与常量折叠不证明目标机运行等价。
