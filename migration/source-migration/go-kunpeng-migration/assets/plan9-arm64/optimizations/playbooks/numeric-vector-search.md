# Playbook: 数值计算、向量检索与位图 SIMD 优化（`numeric-vector-search`）

> 适用形态：`brief.py` 检出 `wide_mul_acc`、`fp_vec_arith` 或 `bitwise_vec_logic`，且内核属于浮点点积、L2/Cosine 距离、量化 `u8/i8` 点积或位图集合运算。

## 1. x86 → ARM64 优化要点

1. 4 路 FMA 隐藏浮点乘加延迟：
   - 使用 `numeric_ops.h` 的 `kp_dot_f32_neon` / `kp_dot_f64_neon` / `kp_l2_sq_f32_neon` / `kp_l2_sq_f64_neon` 维持 4 组独立累加器，避免单累加器串行阻塞。
   - 余弦相似度采用 `kp_cosine_parts_f32_neon` / `kp_cosine_parts_f32_sve` 单遍同时归约 `dot`、`|a|^2` 与 `|b|^2`，减少两次内存遍历。
2. 量化 `u8`/`i8` 点积与 `asimddp` 分块防溢出：
   - 独立探测 `HWCAP` `ASIMDDP` 分派 `armv8-a+simd+dotprod`（`vdotq_u32` / `vdotq_s32`），基础 `armv8-a+simd` 使用 `vmull + vpadalq`。
   - 严禁把两轮 `vmull` 乘积累加进 16 位向量；所有 `u8/i8` 点积按 `<= 16384B` 分块折入 64 位标量防 32 位溢出。
3. 位图与汉明距离优化：
   - 集合基数优先采用 `kp_bitset_and_popcount_neon`（单遍 `AND + CNT`），避免先写临时交集再扫描；31 轮分块用 `vaddlvq_u8` 汇总。
4. 浮点 ULP 差分验证：
   - FMA 与多路重结合允许微小舍入差异，使用 `go_verify_gate.py render-float-diff` 生成浮点差分测试并用 `go_verify_gate.py pkg --stage full --diff-mode float-ulp` 校验，设置明确 `ulp_tolerance`，同时保留 `NaN`/`Inf`/`±0.0` 测试用例。

## 2. 负优化反例与验收门禁

- 正例（Good）：4 路独立 FMA、`<= 16KB` 分块防溢出，并实测 `scalar / neon / dotprod / sve` 后选优定档。
- 反例（Bad）：单累加器串行 `vfma`、两轮 `vmull` 暂存 16 位导致溢出，或在未测 `ASIMDDP` 时直接发射 `UDOT/SDOT`。
