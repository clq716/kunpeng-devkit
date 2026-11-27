# Playbook: LZ77 哈希链匹配与块编码（`lz77-hash-matcher`）

> 适用形态：LZ77 / DEFLATE / Snappy / S2 / LZ4 等基于滚动哈希表查找候选匹配、向后/向前扩展最长公共前缀（`matchLen`）、并输出字面量/匹配 token 或压缩块的热路径内核。

## 1. 宿主解耦契约（消除 struct 偏移漂移）

1. **优先扁平参数 / 私有控制块**：Go 侧完成边界 slop 检查与池化表分配，向汇编只传扁平指针、长度和纯值参数；所有 Go 指针字段（slice header、`*state` 内指针）更新全部留在 Go 侧（满足 GC 安全）。
2. **如需访问宿主结构体**：禁止抄写硬编码偏移——先用 `scripts/go_layout_probe.py inspect --format header` 从目标项目实时生成偏移头文件。
3. **尾部与溢出回退给 Go**：入口将有效上界截断至 `len(src) - endMargin`（具体 `endMargin` 严格对齐目标项目纯 Go 实现，禁止擅自放宽）；输出缓冲余量不足时在完整 token 边界干净退出，严禁在匹配中途撕裂状态。

## 2. 鲲鹏 / ARM64 核心优化策略

1. **哈希计算（主收益源）**：
   - 若项目契约要求与纯 Go **逐字节输出一致**（如 S2/Snappy 固定哈希表）：保持目标项目原乘法哈希（`building-blocks/hash_ops.h` 的 `kp_hash4_mul` / `kp_hash6_mul`）。
   - 若契约允许哈希仅作候选筛选（命中后仍全值比对，且 `amd64` 侧已用 `CRC32L`）：启用 `FEAT_CRC32`（单独检测 `ARM64HasCRC32`，不可挂在通用 SIMD 标志下），用 `kp_hash4_crc32c`（`CRC32CW`）替代双乘法哈希。
2. **入口哈希表清零（高发性能陷阱）**：
   - 若宿主复用 `sync.Pool` 脏哈希表、依赖每次调用入口清零保证表项合法性，务必在内核入口用 **NEON 16B/32B 向量存储清零**，且严格按输入块大小选最小表档位（实测教训：4KB 块误落 256KB 表清零会导致 2.4× 吞吐暴跌）。
3. **最长公共前缀扩展（`matchLen`）**：
   - 短匹配为主（多数匹配 < 16B）：用 `building-blocks/match_ops.h` 的 `kp_match_len_scalar`（64-bit `EOR` + `RBIT` + `CLZ`）或 `kp_match_len_neon`。
   - 长匹配占比较高且宿主机支持 SVE：单独生成 `kp_match_len_sve`（VLA 谓词扫描，零越界读），**必须按短/中/长匹配三档分布加权实测**后再决定是否采用 SVE。
4. **代码生成路径**：优先用 freestanding C + `#include "hash_ops.h"` + `#include "match_ops.h"` 经 `scripts/c2plan9.py` 编译生成 `scalar` / `neon` / `sve` 候选。

## 3. 差分验证与基准验收纪律

* **独立 Oracle**：
  - 哈希算法不变时：直接与项目纯 Go 实现逐字节/逐 token 差分；
  - 哈希切换为 CRC32C 时：验证解压 round-trip 逐字节等价 + 压缩率不劣化 + 端到端吞吐正向。
* **必测退化场景**：
  - 脏表回归（调用前向哈希表填满 `0xFFFF` 垃圾值，结果必须与清零表逐字节一致）；
  - 不可压缩随机数据（稀疏匹配）、全相同字节（`dist==1` 极长 RLE 匹配）、紧贴 `endMargin` 边界长度及保护页尾对齐。
