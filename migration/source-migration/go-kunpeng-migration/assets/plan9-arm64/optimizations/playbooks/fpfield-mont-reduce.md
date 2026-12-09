# Playbook: 素数域参数化蒙哥马利宽约减 REDC（`fpfield-mont-reduce`）

> 适用形态：函数名含 `rdcP<位宽>`（如 rdcp503、rdcp751）或 `montReduce`/`REDC` 词干，签名为 `z *Fp` + `x *FpX2`（2n limb 宽输入 → n limb 输出），语义 `z = x * R^-1 mod p`（`R = 2^(64n)`），输入 `x < p*R`，输出半约简 `[0, 2p)`。amd64 入口按 BMI2/ADX 特性分派 MULX 双链或通用实现；arm64 用列式 comba 宏展开 MUL/UMULH 加三字进位。常见于蒙哥马利形式素数域宽乘（mul-wide）之后的约减层。

## 1. x86 到 ARM64 的映射

1. 行乘数 `m = limb * p0inv` 只取低字：amd64 双操作数 `IMULQ`（无符号低字与 `MULQ` 一致，DX 高半舍去）；arm64 `MUL` 取低字，`UMULH` 不写（见 `atoms/isa-mapping.csv` Q01）。
2. 每个 128 位行积同时折入三字进位累加器 `(v,u,t)`：低半 `ADDS` 进当前列，高半经 `u` 落到下一列；amd64 `MULQ`+`ADDQ/ADCQ/ADCQ $0`，arm64 `MUL/UMULH`+`ADDS/ADCS/ADC ZR`（Q02）。`t` 只吸收进位，不会饱和。
3. 宽输入逐 limb 流式折入：`ADDQ (off)(REG_X)` 或 `ADDS R_xk` 接 `ADC $0` 链，x 全程只读；列发射后纯寄存器轮转 `(v,u,t)←(u,t,0)` 并存 `z[k]=v`，不落栈（Q03）。
4. 被丢弃的 limb 不做显式减测：`m = z[k]*p0inv` 使 limb k 关于 `2^64` 同余于零，其进位位 `(z[k]+lo0)>>64` 与积高半直接并入下一列，等价于分支无关的除 `2^64`。
5. MUL/UMULH 两条必须用同一对源寄存器并在任一半覆盖源之前完成；写标志指令不得插进活跃进位链，装载对（`LDP`，一次 2 limb）可与乘法交错隐藏 3～5 周期延迟。
6. amd64 入口按全局特性符号分派（BMI2/ADX 探测）；ARM64 保持单一路径，特性差异交给构建期或调用方。叶例程只读参数与栈槽。

## 2. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：列进位串行传播，NEON/SVE 无 64 位 lane 的 UMULH，向量化只增加跨 lane 搬运；若未来验证出基于 PMULL 组合的特性档位，必须在 `armv8-a` 与完整 920B 两个编译档位下都 0 报错编译后才可入档。
- 编译期常量 limb 数（8 limb、12 limb 等固定模长）用宏生成薄包装（见 `optimizations/skeletons/fpfield-mont-reduce-fixed/skeleton.h`），编译器把各列完全展开成直线 MUL/UMULH/ADCS 链；固定宽度档还可由调用方提供 nlimbs 大小的 scratch 缓存每行乘数，把每积两次乘法降为一次，通用循环不得引入该分配。
- 920B 验收做 scalar 差分与保护页校验即可。

## 3. 边界与校验

- 输入契约：`x` 为 `2n` 个 limb、`x < p*R`（宽乘积域，可含未收尾的加法余量）；`p` 为 n limb 奇数（`p[0]` 为奇），`p0inv = -p[0]^-1 mod 2^64`，可检验不变量为 `p[0]*p0inv` 低字全 1。
- 输出契约：`z` 满足 `z ≡ x*R^-1 (mod p)` 且 `0 <= z < 2p`，半约简而非规范形；需要 `[0,p)` 规范式时顺序组合 `fpfield-reduce-2p`（`kp_fp_reduce_chain_u64`），不得在本算子内联条件减模复制借位掩码逻辑。
- 与宽乘流水配对：`fpfield-mul-wide`（纯乘宽积）→ 本算子（蒙哥马利约减）→ `fpfield-reduce-2p`（终归约），三者是独立算子的顺序组合，match_rules 对 mulp/rdcp/modp 词干双向互斥，不得互相抢占路由。
- `z` 必须与 `x`、`p` 不重叠（列式实现的读序不构成别名安全）；`n = 0` 不写任何内存；`n = 1` 是单 limb 直通路径。
- 差分 oracle 用纯 Go 教科书 REDC（行式：`m = t[0]*p0inv; t = (t + m*p)/2^64` 迭代 n 次后取高 n 字）作参考，覆盖 `x = 0`、`x = p*R-1` 上界、稀疏模数（低段 limb 为 0 或字值相等）与乘-约 roundtrip（`mulWide(x,y)` → 本算子 → 结果与 `x*y*R^-1` 在模 `p` 意义下同余，再接终归约得规范形）。
- 全程无数据相关分支或访存，天然常量时间；调用方不得按 limb 值分支。

## 4. 复用边界与背景教训

- 源家族服务的是一条基于超奇异同源的密钥封装协议，该协议已于 2022 年被公开密码分析攻破并从标准进程下线。本资产只沉淀参数化 n-limb 蒙哥马利宽约减这一层通用域算术，供任何奇模数蒙哥马利形式素数域复用；不得用于重建原协议构造，也不要假设模数常量数组对应某个特定素数。
- 源实现的 `p+1` 稀疏窗口（按 `(p+1)` 前导零 limb 数跳过乘积项）与 `p[0] ∈ {±1}` 特化是按模数特化的档位技巧，依赖具体位形；通用实现必须按 `(n, p, p0inv)` 参数化、逐 limb 读模数数组，稀疏位形优化不得上浮为通用假设。
- 两条迁移教训通用化：其一，叶约减例程引用全局常量符号（配合 MULX 指令选择）曾触发上游编译器误编译，规则是叶例程只读参数与栈槽，模数做成调用方持有的只读数组；其二，同一汇编路径曾并存两个纯 Go 回退构建标签导致回退漂移，规则是全程只用一个规范构建标签。
- 异常全零输入需常量时间 cmov 屏蔽的教训属于选择点，已由兄弟算子 `fpfield-modadd-2p` 的 `kp_fp_cmov_u64` 沉淀；本簇约减无选择点，保持无分支即可。

## 5. 关联资产

- kernel：`optimizations/kernels/fpfield-mont-reduce`（变长通用循环，三字进位列式实现，x 只读免 scratch）。
- skeleton：`optimizations/skeletons/fpfield-mont-reduce-fixed`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_fp_mont_reduce_u64`（本簇新增）与复用的 `kp_u64_mul_wide`、`kp_fp_reduce_chain_u64`。
- 兄弟算子：`fpfield-mul-wide`（上游宽积）、`fpfield-reduce-2p`（下游终归约）、`fpfield-modadd-2p`（模加）、`fpfield-cswap`（条件交换）；各簇 match_rules 对 addp/subp/sulp/adlp/mulp/rdcp/modp/cmovp/cswapp 词干双向互斥（见 manifest.json 的 merge_hints）。
