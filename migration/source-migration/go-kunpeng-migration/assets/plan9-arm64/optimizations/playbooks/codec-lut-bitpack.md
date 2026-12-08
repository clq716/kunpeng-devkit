# Playbook: 大表编解码、位解包与端序 SIMD 重构（`codec-lut-bitpack`）

> 适用形态：`brief.py` 检出 `byte_shuffle_lut`（`PSHUFB`）、`bit_compress_pext`（`PEXT/PDEP`）或 `endian_bswap`，且内核属于编解码或流式解包（Base64、Hex、Varint、Delta）。

## 1. x86 → ARM64 非对称 SIMD 重构模式

1. `PSHUFB` → `vqtbl2q/vqtbl4q` 32B/64B 大表映射：
   - ARM64 单条 `vqtbl4q_u8` 直接索引 64 字节表，避免 x86 `PSHUFB` 多次高半字节移位拼接；
   - 错误范围检验不要在热循环内做分支（会阻塞向量发射），改为 `vorrq_u8` 累计越界标记位并在循环退出路径一次性回查（参考 `optimizations/skeletons/simd-lut-codec/skeleton.h`）。
2. `PMOVMSKB` → nibble 掩码 / SVE 谓词：
   - NEON 无逐比特位掩码指令，使用 `simd_scan_ops.h` 的 `kp_movemask_neon`（`vshrn_n_u16(..., 4)` 每字节占 4 bit，下标用 `__builtin_ctzll(m) >> 2`）；
   - SVE 直接用 `svbrkb_b_z` + `svcntp_b8` 定位或累加，零跨域搬运。
3. `PEXT` / 流压缩 → 查表置换与 SVE1 `svcompact_u32`：
   - NEON 使用 4-bit nibble 置换表 + `vtbl1_u8`（参考 `kp_compress_filter_eq_neon`）；
   - SVE1 缺失 8 位 `svcompact_u8`，必须先 `svld1ub_u32` 拓宽再调 `svcompact_u32` 与 `svst1b_u32` 收窄写回。
4. 分阶段批处理解耦（Varint / Delta）：
   - 把紧密耦合循环拆为 Stage 1（栈上 16/64 项固定缓冲批量解包）+ Stage 2（`codec_ops.h` 的 `kp_prefix_sum_u32_neon` / `kp_bswap32_neon`）。
   - Kogge-Stone 前缀和必须通过 `vdupq_laneq_u32` 把进位留在 NEON 寄存器，禁止在热循环用 `UMOV` 取回 GPR。

## 2. 向量化检查与档位选择

- 使用 `-march armv8-a+simd` 或 `armv8-a+sve`（VLA 逻辑，无需传 `--vl`）编译后，检查生成的汇编与 `c2plan9.py` 诊断信息无非预期标量退化。
- 阶段 4 优先按算子先验或 NEON 默认档位直出；SVE 档未必优于 NEON，若阶段 5 ABBA 实测未占优，再在目标鲲鹏服务器上补充对比 `scalar / neon / sve` 实测吞吐。
