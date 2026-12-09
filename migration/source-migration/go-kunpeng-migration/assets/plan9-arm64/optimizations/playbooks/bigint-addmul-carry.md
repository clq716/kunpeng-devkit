# Playbook: 大整数乘加进位链标量化（`bigint-addmul-carry`）

> 适用形态：函数名含 `addMulVVW` / `addMulVV`（可带 1024/1536/2048 等位宽后缀），热循环为 64×64→128 位乘加并逐 limb 传播进位，常见于 RSA 素数模乘、Montgomery 约减与任意精度算术的内层。

## 1. x86 到 ARM64 的映射

1. `MULQ r64`（DX:AX 双目的 128 位积）拆为 `MUL`（低半）+ `UMULH`（高半）；高半必须在低半覆盖旧 AX 之前取出（见 `atoms/isa-mapping.csv` S62、S70）。
2. 进位链逐 limb 串行：源实现每轮做两次进位吸收（低半加 `z[i]` 的进位、再加上一轮进位，各产生一次 `ADCQ $0` 折入高半）。ARM64 对应写法为 `ADDS`/`ADC` 组合或纯 C 的 `t < zi` 比较对，两种写法等价，C 版本由 `kp_bigint_addmul_carry_u64` 给出。
3. x86 ADX 路线（`MULX` + `ADCX`/`ADOX` 双独立进位链）在 ARM64 没有对应指令族；不要试图复刻双链，统一折回单链即可，语义完全一致，仅损失少量调度自由度。
4. 编译期常量 limb 数（1024/1536/2048 位等固定模长）用宏生成薄包装（见 `optimizations/skeletons/bigint-addmul-vvw/skeleton.h`），编译器会把循环展开成直线代码，单链形状与手写汇编一致。

## 2. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：每个 limb 的写回依赖上一 limb 的进位输出，NEON/SVE 没有 64 位 lane 的 UMULH，向量化只会增加跨 lane 搬运。
- 上游演进中该族长期维持标量实现，920B 验收时做 scalar 差分与保护页校验即可，不需要额外硬件特性档位。

## 3. 边界与校验

- `n=0` 返回 0 且不写内存；`y=0` 整链无进位。
- 全 1 输入（z、x、y 均为 UINT64_MAX）覆盖两次进位同时折入高半的路径。
- `z` 与 `x` 完全重叠（原地累加）合法：每个 limb 先读后写；差分测试必须包含该别名场景。
- 高半上界 `hi <= 2^64-2`，两次进位最多再加 2，单变量 carry 不会溢出；测试可固定断言最终 carry。

## 4. 关联资产

- kernel：`optimizations/kernels/bigint-addmul-carry`（变长通用循环）。
- skeleton：`optimizations/skeletons/bigint-addmul-vvw`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_u64_mul_wide` 与 `kp_bigint_addmul_carry_u64`。
