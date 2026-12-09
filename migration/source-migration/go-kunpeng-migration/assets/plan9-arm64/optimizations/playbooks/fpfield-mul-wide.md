# Playbook: 素数域 n-limb 乘法宽积的标量化与 Karatsuba 改写（`fpfield-mul-wide`）

> 适用形态：函数名含 `mulP<位宽>`（如 mulp503、mulp751），签名为双倍宽缓冲 `z *FpX2` 加两个定宽输入 `x, y *Fp`，语义是纯乘法宽积 `z = x*y`（不做模约减，约减是下游兄弟算子）。amd64 入口按特性分派 ADX/MULX 或通用 Karatsuba comba；arm64 用 Karatsuba 宏展开 MUL/UMULH。常见于蒙哥马利形式素数域（503/751 位等固定宽度）的乘法层。

## 1. x86 到 ARM64 的映射

1. `MULQ r64`（隐式 DX:AX 双目的）拆为 `MUL`（低半）+ `UMULH`（高半），两条必须用同一对源寄存器并在任一半覆盖源之前完成（单指令行见 `atoms/isa-mapping.csv` S62、S70）。UMULH 高半加 `ADCS` 折入累加列是 ARM64 乘法的关键习语，宽积热循环主要就是这条链。
2. comba 列结构：每列维护 col0/col1/col2 三级累加器，列内乘积依次 `ADDS/ADCS` 折入，col2 吸收列内溢出并在列间传递（P01）。通用 C kernel 用按行 schoolbook（`kp_fp_mul_wide_u64`），每行一个进位变量，语义等价，编译器展开为 MUL/UMULH/ADCS 直线链。
3. ADX 路线（`MULX` + `ADCX`/`ADOX` 双独立进位链）在 ARM64 无对应机制，统一折回单条 `ADDS/ADCS` 链或重排为按行 schoolbook（P03，单指令语义见 S68/S69/S70）；两条链的吸收次序不能互换后混用。
4. Karatsuba 半和 `xH+xL` 的进位必须全字捕获：amd64 `SBBQ $0`、arm64 `ADC ZR` 到独立寄存器，再 `SUB` 从 ZR 取反成 AND 掩码条件化后续加法（P02）；三个乘积重组的宽加减全程走带进位/借位链，链尾符号借位 `SBC` 捕获后按需 `NEG`（P04）。
5. ARM64 乘法延迟 3～5 周期，相邻 limb 对合并 `LDP/STP` 并与 `MUL/UMULH` 交错排布以隐藏延迟（P05）；装载对不写标志可自由穿插，但写 DX/AX 或写标志的指令不得插进活跃进位链。
6. amd64 入口按全局特性符号（BMI2/ADX 探测）分派；ARM64 保持单一路径，特性差异交给构建期或调用方（P06）。

## 2. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：NEON/SVE 没有 64 位 lane 的 UMULH，乘积高半与进位无法沿 lane 传播，向量化只增加跨 lane 搬运。未来若验证出基于 PMULL 组合的特性档位，必须在 `armv8-a` 与完整 920B 两个编译档位下都 0 报错编译后才可入档。
- 编译期常量 limb 数（8 limb、12 limb 等固定模长）用宏生成薄包装（见 `optimizations/skeletons/fpfield-mul-wide-fixed/skeleton.h`），编译器把清零与逐行累加完全展开成直线 MUL/UMULH/ADCS 链，形状与手写展开汇编一致。
- 上游演进沉淀：热路径去堆分配、调用方拥有双倍宽缓冲并原地写 `z`（上游协议级基准曾降约 9% 耗时）；920B 验收做 scalar 差分与保护页校验即可。

## 3. 边界与校验

- 输出契约：`z` 为 `2n` 个 limb 的调用方自有缓冲，kernel 入口先整体清零再累加；裸原语 `kp_fp_mul_wide_u64` 为保持无状态要求调用方预清零，两条路径的分工在差分测试里都要覆盖。
- `n = min(xlen, ylen, zlen/2)`；`n=0` 不写任何内存；`n=1` 是单 limb 乘法的直通路径。
- 全 1 输入 `x = y = 2^(64n)-1` 覆盖列内进位饱和路径；行内进位满足 `hi + c1 + c2 <= 2^64-1`（因 `z[i+j] + x[i]y[j] + carry_in <= 2^128-1`），测试可固定断言每个行尾进位。
- `z` 与 `x`/`y` 必须不重叠：输出 2n limb 对输入 n limb 不可能完全重叠，部分重叠属违约输入，行为不定义；差分 oracle 用纯 Go schoolbook 逐列累加作参考。
- 乘法本体无数据相关分支，天然常量时间；输入含秘密时不得在调用方按 limb 值分支。

## 4. 复用边界与背景教训

- 源家族服务的是一条基于超奇异同源的密钥封装协议，该协议已于 2022 年被公开密码分析攻破并从标准进程下线。本资产只沉淀 n-limb 乘法宽积这一层通用域算术，供任何蒙哥马利形式素数域或一般大数乘法复用；不得用于重建原协议构造。
- 两条迁移教训通用化：其一是叶乘法例程曾因引用全局符号触发上游编译器误编译，规则是叶例程只读参数与栈槽；其二是对同一汇编路径曾出现 `noasm`/`purego` 两个构建标签并存导致回退漂移，规则是全程只用一个规范构建标签控制纯 Go 回退。
- 异常全零输入需常量时间 cmov 屏蔽的教训属于选择点，已由兄弟算子 `fpfield-modadd-2p` 的 `kp_fp_cmov_u64` 沉淀；本簇乘法无选择点，保持无分支即可。

## 5. 关联资产

- kernel：`optimizations/kernels/fpfield-mul-wide`（变长通用循环）。
- skeleton：`optimizations/skeletons/fpfield-mul-wide-fixed`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_u64_mul_wide`（复用）与 `kp_fp_mul_wide_u64`（本簇新增）。
- 兄弟算子：`bigint-addmul-carry`（乘累加进位链，本簇是其纯乘法宽积对偶，match_rules 双向排除 addmul/addcarry 词干）、`fpfield-modadd-2p`（半约简模加，排除 mulp 词干）；模约减兄弟（modp/rdc 族）见 `manifest.json` 的 merge_hints。
