# Playbook: 宽域加法进位链标量化（`bigint-add-carry`）

> 适用形态：函数名含 `addVV` / `addCarry` / `wideAdd` 等词干，或形如 `adlp<位宽>` 的固定宽度族；热循环为逐 64 位 limb 的 `z = x + y + carry` 串行进位链，常见于任意精度算术、模p域与二次扩域双宽 limb 缓冲的底层加法。

## 1. x86 到 ARM64 的映射

1. 进位链首个 limb 必须用无进位加并置标志：amd64 `ADDQ`，arm64 `ADDS`；链中后续 limb 换带进位形式（`ADCQ`/`ADCS`）。把首 limb 写成带进位形式会让链在未定义进位标志上传播，结果随机化（见 `atoms/isa-mapping.csv` W01、W02）。
2. 零立即数带进位加（`ADCQ $0` 吸收进位）在 arm64 无立即数形式，用零寄存器作源（`ADCS ZR, dst`）实现（W03）。
3. 相邻两 limb 用 `LDP`/`STP` 成对装载存储，偏移按 16B 步进（W04、W05）。`STP` 与 `MOV` 均不写标志寄存器，可直接插在 `ADCS` 链中间隐藏存储延迟；但在链中插入任何算术或比较类指令都会静默破坏进位（W06，高危改写点）。
4. 顶 limb 加完即丢弃更高位进位，和按 mod 2^(64n) 截断；arm64 惯例链尾一条不带 S 的 `ADC`。差分测试须先固定断言被丢弃进位的值，再比较输出（W07）。
5. limb 数为编译期常量时用宏生成薄包装（见 `optimizations/skeletons/bigint-add-fixedwidth/skeleton.h`），编译器将循环完全展开成直线代码，形状与手写展开汇编一致，不再维护手工展开版本（W08）。
6. arm64 没有跨 lane 的进位传播；x86 `ADC` 链在 ARM 上没有等价 SIMD 路线，统一折回标量单链。

## 2. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：每个 limb 的写回依赖上一 limb 的进位输出，NEON/SVE 无法做 lane 间进位传播，向量化只会增加跨 lane 搬运。
- 可调度自由度来自重排成对装载/存储与进位链的交错，而不是向量宽度。
- 变长通用循环入 kernel `bigint-add-carry`；固定 limb 数（1024/1536 位双宽缓冲）入 skeleton `bigint-add-fixedwidth`。两者共享原语 `crypto_storage_ops.h` 的 `kp_bigint_add_carry_u64`。

## 3. 边界与校验

- `n=0` 不写内存、原样返回进位入参；`n=1` 覆盖单 limb 溢出（max+max）。
- 全 1 输入（x、y、进位入参均为 UINT64_MAX）覆盖进位贯穿全链的路径；每 limb 两个进位条件互斥，最终进位恒为 0/1，测试可固定断言。
- `z` 与 `x` 或 `y` 完全重叠（原地加）合法：每 limb 先读后写；差分测试必须包含别名场景，并验证交换 x/y 结果不变。
- 固定宽度绑定丢弃顶进位；需要进位值的调用方改用变长 kernel。
- 校验纯 Go 回退（逐 limb 比较-加法对）与汇编在丢弃顶进位语义上位位等价。

## 4. 上游教训（已抽象为通用约束）

- 本簇上游所属密钥协商协议已于 2022 年被密码分析攻破；本资产只保留通用宽加进位链算术，不携带任何协议结构。协议层例外值（可退化为全零中间值）必须在上层用常数时间选择盲化，严禁把例外分支写进算术 kernel。
- 汇编热路径不得引用包级全局变量：上游曾因编译器对全局引用的误优化产生错误代码，参数全部走调用约定。
- 纯 Go 回退必须用生态标准构建标签门控（上游曾用私有标签后迁移到社区标准标签），回退实现与汇编必须逐 limb 等价。
- 热路径去分配化：limb 存储由调用方持有，上游去掉运行期分配后协议级基准收益约 9%～13%。

## 5. 关联资产

- kernel：`optimizations/kernels/bigint-add-carry`（变长通用循环，返回顶进位）。
- skeleton：`optimizations/skeletons/bigint-add-fixedwidth`（固定位宽宏包装，丢弃顶进位）。
- primitives：`crypto_storage_ops.h` 的 `kp_bigint_add_carry_u64`；模加（宽加后条件减模数）与乘加进位链可在同一原语上组合，不重复建链。
