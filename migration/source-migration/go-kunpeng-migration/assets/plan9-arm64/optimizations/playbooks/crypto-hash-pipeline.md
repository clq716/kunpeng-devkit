# Playbook: 密码、纠删码与网络校验多路流水（`crypto-hash-pipeline`）

> 适用形态：CRC32C/IEEE 校验、AES-GCM（GHASH）、GF(2^8) 纠删码、4 路 ARX 块加密（ChaCha20）及 RFC 1071 校验和。

## 1. 宿主解耦与常量时间约定

1. 特性分派隔离：`HWCAP` 按 `HasCRC32`、`HasPMULL`、`HasAES`、`HasSHA2` 独立探测，不得挂在通用 SIMD 标志下，Go 侧保留纯 Go 回退。
2. 常量时间执行：加密与纠删编码严禁按秘密输入值（密钥、明文、Nonce）分支查表或早退。

## 2. 鲲鹏 / ARM64 优化要点（`hash_ops.h` 与 `crypto_storage_ops.h`）

1. 3 路 CRC32C 与 4 块 PMULL 折叠：`kp_crc32c_3way_hw` 打破串行延迟；GHASH 使用 `vrbitq_u8` 对齐 NIST SP 800-38D 位序并每 4 块做 1 次 2×`vmull_p64` 归约。
2. GF(2^8) 拆分双 `TBL`：NEON `4x16B` 用 `vqtbl1q_u8`；SVE 必须用 `svwhilelt_b8(0, 16)` 加载 16B 查找表，严禁无谓词 `svld1_u8` 越界触发保护页崩溃。
3. 4 路垂直 ARX：ChaCha20 将 4 个连续块对应字并排放入 `uint32x4_t`，旋转 16 用 `vrev32q_u16`，末尾 `vtrn` 4×4 转置写回。
4. RFC 1071 校验和：使用 `kp_internet_sum_neon`（4 路 `vpadalq_u16` 每 16KB 折入 `u64`）与精确奇数字节低位补加。

## 3. 差分验证与正反例

- 独立 Oracle：须与 Go `crypto/cipher`/`hash/crc32` 或纯 Go 实现逐位一致，并通过 `-tags noasm` 与 `PROT_NONE` 保护页测试。
- 正例（Good）：特征独立探测，SVE 16B 查表带 `svwhilelt_b8(0, 16)` 谓词，GHASH 对齐 NIST 位序后每 4 块归约一次。
- 反例（Bad）：SVE 无谓词加载 16B 小表、忘记 `vrbitq_u8` 导致 GHASH 错位，或仅用单路 `__crc32cd` 处理大块校验。
