# 识别回归语料（fixtures）

供 `plan9_pipeline.py library-diff` 做双引擎差分的 amd64 Plan 9 汇编样本。
每个目录一个场景：正例在旧识别器与新引擎下保持一致或按预期升级（u64-sum 证明级匹配
要求逐字段一致），负例在两个引擎下都不得成为 `matched` 接管。

出图与差分：

```bash
python3 -B scripts/plan9-cfg/run.py --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root assets/plan9-arm64/fixtures --work-dir "$WORK_DIR" --amd64-level 3 \
  --amd64 sum-u64/sum64_amd64.s --amd64 sum-u64/sum64_lock_amd64.s \
  --amd64 sum-u64/sum64_alias_amd64.s --amd64 sum-unrolled/sum64_x2_amd64.s \
  --amd64 sum-unrolled/sum64_x4_amd64.s --amd64 sum-unrolled/sum64_bad_step_amd64.s \
  --amd64 count-byte/countbyte_amd64.s --amd64 prefix-diff/prefix_amd64.s \
  --amd64 prefix-diff/prefix_avx2_amd64.s \
  --amd64 hash-index-update/hash_update_x2_amd64.s --amd64 hash-index-update/hash_update_bad_stride_amd64.s \
  --amd64 hash-index-update/hash_crc32_amd64.s --amd64 hash-index-update/hash_mul_amd64.s \
  --amd64 hash-index-update/hash_bad_datawrite_amd64.s \
  --amd64 u32-indexed-lookup/lookup_amd64.s --amd64 u64-indexed-scatter/scatter_amd64.s \
  --amd64 table-code-encode/code_write_amd64.s --amd64 table-code-encode/code_write_layout_gap_amd64.s \
  --amd64 decode-bits/refill64_amd64.s
python3 -B scripts/plan9_pipeline.py library-diff --cpg "$WORK_DIR/cpg/cpg.json"
```

<!-- z5-b2: 出图命令以 fixtures/**/*.s 全集为准（plan9_asset_selftest.py operators
     --work-dir 即按 glob 自动纳入）；上表命令曾滞后于目录改名 hash-update→
     hash-index-update，并漏登 code_write_layout_gap_amd64.s。 -->

**差分解读**：迁移 family 在 library 模式由引擎独占，legacy 模式 anchors 的宽松召回
（如 ADDQ 环携带自消费产生的 chunk/function 级 pending）会从 library 侧消失——
`removed` 中全部为 `status=pending` 的 anchors 条目属预期；`changed` 中
"fact.* 义务 → 语义义务" 的 requirements 变化属于召回级到证明级的预期升级；
回归信号是 `removed`/`changed` 中出现 `status=matched` 的条目、facts 变化，
或 u64-sum 证明级匹配不再逐字段一致。

| 文件 | family | 期望 |
|---|---|---|
| `sum-u64/sum64_amd64.s` | u64-sum | 证明级命中，双引擎逐字段一致（`changed: 0`），bindings/derives 完整（unroll=1） |
| `sum-u64/sum64_lock_amd64.s` | — | 负例：循环体 INCQ 写数据段，违反 read-only，无 `matched` 接管 |
| `sum-u64/sum64_alias_amd64.s` | — | 负例：累加寄存器兼作变址寄存器，两引擎均拒绝，无 `matched` 接管 |
| `sum-unrolled/sum64_x2_amd64.s` | u64-sum | 参数化展开正例：2-wide 原地累加，引擎 proof 级命中（unroll=2），legacy 仅有 anchors 召回 |
| `sum-unrolled/sum64_x4_amd64.s` | u64-sum | 参数化展开正例：4-wide 两地址变体（MOVQ+ADDQ），引擎 proof 级命中（unroll=4），逐重复 reaching-def 边验证 |
| `sum-unrolled/sum64_bad_step_amd64.s` | — | 负例：2-wide 展开体配步长 3，约束 `step_elems == times` 失败，两引擎均拒绝 |
| `count-byte/countbyte_amd64.s` | byte-count-equal | 召回级命中（引擎较 anchors 多接受 ADDB 计数环；路径敏感证明仍归 count_flow 形状） |
| `prefix-diff/prefix_amd64.s` | bounded-first-difference | 召回级命中（函数级 XOR→BSF→SHR 链，与 anchors 同 id 同字段） |
| `prefix-diff/prefix_avx2_amd64.s` | bounded-first-difference | 参数化宽度正例：YMM（256 位）掩码扫描，宽度从访问宽度绑定（W=32），一条 pattern 同时覆盖 SSE2/AVX2 拼写 |
| `hash-update/hash_update_x2_amd64.s` | hash-index-update | 证明级命中（CRC32 哈希表回填 ×2 展开，mask/stride/positions 绑定）；rehash_equivalence 义务随提案输出 |
| `hash-update/hash_update_bad_stride_amd64.s` | — | 负例：2-wide 展开体配步长 4，`stride == times` 约束与延迟偏移校验失败，两引擎均拒绝 |
| `hash-index-update/hash_mul_amd64.s` | hash-index-update | 召回级正例：IMUL+SHR+AND 哈希链（尾部条件回边单块循环） |
| `hash-index-update/hash_crc32_amd64.s` | hash-index-update | 证明级正例：positions=2 分段回填（faithful 真实项目内核布局采样）；legacy anchors 泛化召回 → 引擎证明级命中属预期升级 |
| `hash-index-update/hash_bad_datawrite_amd64.s` | — | 负例：循环体写数据段基址，违反 data 只读契约，两引擎均拒绝 |
| `u32-indexed-lookup/lookup_amd64.s` | u32-indexed-lookup | 双正例：VPGATHERDD 块级召回 + 标量 gather 循环（loop-tail），接 u32-indexed-lookup-scalar/sve 模板 |
| `u64-indexed-scatter/scatter_amd64.s` | u64-indexed-scatter | 双正例：VPSCATTERQQ 块级召回（V118 受限合同）+ 标量 scatter 循环，接 u64-indexed-scatter-sve 模板 |
| `table-code-encode/code_write_amd64.s` | table-code-encode | 召回级正例：查表拆 code/len 合并进 lsb-first 位缓冲（len 提取经 scratch 拷贝保证 code 值 reaching-def 唯一），接 table-code-encode-sve 模板 |

**差分判定细则（2026-11-21 全量回归 17 文件/19 函数实测后固化）**：`changed` 中 facts 从空（anchors 泛化召回）到绑定（引擎证明/召回级命中）且 requirements 呈 `fact.*` → 语义义务，属于召回级到证明级的**预期升级形态**——新增族（无 legacy 专用识别器）的典型表现；真正的回归信号是 removed/changed 中出现 `status=matched`、或**双方均有绑定 facts 且值不同**。上述细则在 u64-sum 上已交叉验证：`sum64_amd64.s` 本尊 `changed: 0` 逐字段一致，`sum64_x2/x4` 与新增族按预期升级形态产出。
| `decode-bits/refill64_amd64.s` | bitbuf-refill64 / bitfield-extract-consume | 召回级命中：BMI2 位流读取链同时命中两个 decode 家族（需要 `--amd64-level 3` 出图） |
