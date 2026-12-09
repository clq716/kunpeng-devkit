# Playbook: 素数域条件交换的掩码化改写（`fpfield-cswap`）

> 适用形态：函数名含 `cswap` / `condSwap` / `constantTimeSwap` 等词干，或形如 `cswapP<位宽>` 的固定宽度族；签名为两个域元素指针加一个选择字节 `choice uint8`，语义为 choice 非 0 时交换两数组、为 0 时原样返回。常见于蒙哥马利梯、常时标量乘与密钥协商状态机中防侧信道的交换点。

## 1. x86 到 ARM64 的映射

1. amd64 掩码路线：`MOVBLZX` 零扩展选择字节后 `NEGQ` 生成 0x0/全 1 掩码；arm64 对应 `NEG`（SUB ZR 别名）一步同值生成（见 `atoms/isa-mapping.csv` X01、X06）。
2. 逐 limb 交换核心四条 `XOR/AND/XOR/XOR` 在 arm64 直译为 `EOR/AND/EOR/EOR`，统一用不带 S 后缀的形式（X02）。同一个 `t=(x^y)&mask` 必须同时写回 x 与 y，只写一侧会同时破坏两个数组。
3. arm64 原生替代路线是选择组：`CMP $0, choice` 置 NZCV，EQ 组 `CSEL` 写回 x、NE 组 `CSEL` 写回 y，配 `LDP/STP` 成对读写隐藏存储延迟（X03）。`LDP/STP` 与 `MOV` 均不写 flags，可插在选择组之间。
4. 掩码路线与选择路线不可混用：掩码要求先归一化，选择要求 CMP 与 CSEL 相邻；任何写 flags 的指令插进 CMP 与 CSEL 之间都会让选择静默错位（X03、X05，高危改写点）。
5. 两条架构路线对非 0/1 选择值的行为都是完全交换；语言参照实现若假设 choice 只能取 0/1 会与汇编分叉，必须先归一化（X05）。
6. limb 数为编译期常量时用宏生成薄包装（见 `optimizations/skeletons/fpfield-cswap-fixed/skeleton.h`），编译器展开成直线代码，形状与手写序列一致，不再维护手工展开版本（X04）。

## 2. 档位设计

- 默认仅 scalar 档：交换逐 limb 独立、lane 间无依赖，NEON 理论上可向量化，但典型位宽只有 8 到 12 个 limb，热区极小，标量直线代码已接近最优；如需向量档必须先上 920B 新旧 ABBA 对比裁决，不得默认启用。
- 调度自由度来自 LDP/STP 成对读写与交换链或选择组的交错，而不是向量宽度。
- 变长通用循环入 kernel `fpfield-cswap`；固定位宽（8/12 limb）入 skeleton `fpfield-cswap-fixed`。两者共享原语 `crypto_storage_ops.h` 的 `kp_fp_cswap_mask_u64`，归一化复用 `kp_fp_nonzero_mask_u64`。

## 3. 边界与校验

- `n=0` 不写内存直接返回；`n=1` 覆盖单 limb 交换。
- 选择值差分测试必须覆盖 0、1、2、255：非 0 值全部归一化为交换，禁止实现按 0/1 精确比较。
- x 与 y 按位相等时交换是恒等变换，结果必须逐位不变；连续两次交换必须还原原始值。
- x 与 y 完全重叠（原地自交换）合法且为恒等；部分重叠属违约输入，行为不定义。
- 常时性验证：交换路径不得出现按 choice 分支或按 choice 寻址；掩码或选择必须覆盖全部 limb。
- 校验纯 Go 回退（`mask64 = 0 - uint64(choice)` 加逐 limb 异或）与汇编在全 1 掩码语义上位位等价。

## 4. 复用边界与背景教训

- 源家族服务的是一条基于超奇异同源的密钥协商协议，该协议已于 2022 年被公开密码分析攻破。本资产只沉淀 n-limb 常时条件交换这一层通用域算术，供任何蒙哥马利梯、常时标量乘或一般大数交换复用；不得用于重建原协议构造，交换时机与次数属于调用方策略，严禁绑进算术层。
- 上游修复记录表明：异常输入可能让中间值退化为全零并继续扩散，修复方式是在选择点引入常时条件覆盖；本资产将其通用化为“选择点必须掩码化或选择化”，与 cmov 兄弟原语共享同一归一化契约。
- 上游 arm64 实现注释明确：选择值非 0/1 时行为是“完全交换”。这是两架构共同语义而非缺陷，参照实现必须对齐该语义而不是收紧输入假设。
- 汇编热路径不得引用包级全局变量，参数全部走调用约定；纯 Go 回退用生态标准构建标签门控，回退与汇编必须逐 limb 等价。

## 5. 关联资产

- kernel：`optimizations/kernels/fpfield-cswap`（变长通用循环）。
- skeleton：`optimizations/skeletons/fpfield-cswap-fixed`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_fp_cswap_mask_u64`、`kp_fp_nonzero_mask_u64`；条件覆盖 `kp_fp_cmov_u64` 是同族兄弟原语，二者选择值契约一致。
- 兄弟算子：条件覆盖（cmov）族与模加（modadd）族各自独立建算子，match_rules 双向互斥（本资产排除 cmov/addp/adlp/modadd 词干，反向排除见各自算子）。
