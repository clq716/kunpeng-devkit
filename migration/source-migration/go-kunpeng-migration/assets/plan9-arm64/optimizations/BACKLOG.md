# 算子沉淀待办台账

本台账记录已收录语义契约但尚未沉淀完整 kernel 的算子，供后续迁移或批量沉淀 Skill 认领回填。

## 四分桶失败归类

| 桶别 | 含义 | 沉淀目标 |
| --- | --- | --- |
| missing-atom | 缺少 ARM64 原子指令映射或内联原语 | 补充 `atoms/isa-mapping.csv` 或 `atoms/primitives/` |
| missing-operator | 无对应算子契约，首次出现高频模式 | 新增 `operators/<id>.json` |
| missing-optimization | 已有算子契约但缺少 C kernel 或骨架 | 新增 `optimizations/kernels/<id>/` 并转正状态 |
| misrouted | 命中错误算子或 tier，存在边界性能回退 | 修正 `operators/<id>.json` 的 `match_rules` |

## 待回填纯契约算子

| 算子 ID | 领域 | 语义摘要 | 已有原语参考 |
| --- | --- | --- | --- |
| `bitbuf-refill64` | `compression` | 64-bit bit buffer refill from the input stream | atoms/primitives/bitbuf_ops.h |
| `bitfield-extract-consume` | `compression` | extract an n-bit field from the bit buffer and consume it | atoms/primitives/bitbuf_ops.h |
| `bounded-code-concat` | `codec-parse` | Concatenate an ordered pair of right-aligned codes per lane | atoms/primitives/bitbuf_ops.h |
| `bytes-and` | `codec-parse` | Byte-wise bitwise AND | atoms/primitives/numeric_ops.h |
| `bytes-compare` | `codec-parse` | bytes-compare | atoms/primitives/mem_ops.h |
| `bytes-equal` | `codec-parse` | Byte-wise equality comparison | atoms/primitives/mem_ops.h |
| `bytes-index-byte` | `codec-parse` | bytes-index-byte | atoms/primitives/simd_scan_ops.h |
| `bytes-or` | `codec-parse` | Byte-wise bitwise OR | atoms/primitives/numeric_ops.h |
| `dist-addr-decode` | `compression` | decode a distance symbol and synthesize the back-reference source pointer | — |
| `exact-tail-copy` | `compression` | exact-tail forward copy (fixed-step floor loop closed by one overlapping final step) | atoms/primitives/match_ops.h |
| `hash-index-update` | `compression` | rolling hash table index update loop | — |
| `huffman-entry-decode` | `compression` | short-table Huffman entry decode (peek, lookup, split) | — |
| `lz77-input-position` | `compression` | LZ77 hash-chain input position tracking (table update + position store) | — |
| `match-copy-broadcast` | `compression` | distance==1 RLE match copy (single-byte broadcast fill) | — |
| `match-copy-chunk16` | `compression` | copy a match chunk with 16-byte vector moves across the distance | atoms/primitives/match_ops.h |
| `match-copy-expand-small-offset` | `compression` | expand a 2..15 byte match distance in place until the period is >= 8 bytes, then copy with 8-byte moves | atoms/primitives/match_ops.h |
| `packed-fields-extract` | `codec-parse` | Split each unsigned 32-bit word at a bit boundary into two zero-extended fields | atoms/primitives/codec_ops.h |
| `token-cursors` | `compression` | Token stream cursor tracking (litLen/dist/extra field extraction) | — |
| `u32-indexed-lookup` | `codec-parse` | vector-indexed lookup of unsigned 32-bit table entries (gather) | atoms/primitives/bitbuf_ops.h |
| `u32-indexed-lookup-reg` | `codec-parse` | register-resident indexed lookup (byte-zero-extended index vector + gather) | — |
| `u64-add-lane` | `numeric-vector` | register-resident lane-wise 64-bit accumulation (element-wise add, not horizontal reduction) | — |
| `u64-highest-set-index` | `numeric-vector` | Index of highest set bit (leading zeros complement) | — |
| `u64-indexed-scatter` | `codec-parse` | vector-indexed scatter of unsigned 64-bit values through 64-bit indices | atoms/primitives/bitbuf_ops.h |
| `u64-indexed-scatter-reg` | `codec-parse` | register-resident scatter into a private output window | — |
| `u64-lowest-set-index` | `numeric-vector` | Index of lowest set bit (trailing zeros count) | — |
| `u64-shift-left-zero` | `numeric-vector` | Shift unsigned 64-bit values left with zero fill | — |
| `vector-add-f32` | `numeric-vector` | vector-add-f32 | atoms/primitives/numeric_ops.h |
| `vector-dot-f64` | `numeric-vector` | vector-dot-f64 | atoms/primitives/numeric_ops.h |
| `vector-dot-i8` | `numeric-vector` | vector-dot-i8 | atoms/primitives/numeric_ops.h |
| `words-reverse64` | `codec-parse` | words-reverse64 | atoms/primitives/codec_ops.h |

## 后续第二步待补齐历史通用算子（来自前期版本盘点）

| 算子 ID | 预期路径 | 说明 |
| --- | --- | --- |
| `bytes-equal`, `bytes-compare`, `bytes-index-byte` | `optimizations/kernels/` | 基础字节比较与检索独立 kernel |
| `bytes-and`, `bytes-or`, `vector-add-f32`, `vector-dot-f64`, `vector-dot-i8`, `words-reverse64` | `optimizations/kernels/` | 原语已就绪，待补齐独立 kernel C 文件 |
| `lz77-matchlen-scan`, `crc32-ieee`, `base64-encode-block`, `base64-decode-block`, `hex-encode`, `utf8-validate` | `optimizations/kernels/` | 第二步统一盘点补齐 |
