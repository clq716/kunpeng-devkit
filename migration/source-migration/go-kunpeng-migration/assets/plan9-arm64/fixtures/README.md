# 识别回归语料（fixtures）

供 `plan9_pipeline.py library-diff` 做双引擎差分的 amd64 Plan 9 汇编样本。
每个目录一个场景：正例在旧识别器与新引擎下保持一致（u64-sum 证明级匹配要求逐字段一致），
负例在两个引擎下都不得成为 `matched` 接管。

出图与差分：

```bash
python3 -B scripts/plan9-cfg/run.py --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root assets/plan9-arm64/fixtures --work-dir "$WORK_DIR" \
  --amd64 sum-u64/sum64_amd64.s --amd64 sum-u64/sum64_lock_amd64.s \
  --amd64 sum-u64/sum64_alias_amd64.s --amd64 count-byte/countbyte_amd64.s \
  --amd64 prefix-diff/prefix_amd64.s
python3 -B scripts/plan9_pipeline.py library-diff --cpg "$WORK_DIR/cpg/cpg.json"
```

**差分解读**：迁移 family 在 library 模式由引擎独占，legacy 模式 anchors 的宽松召回
（如 ADDQ 环携带自消费产生的 chunk/function 级 pending）会从 library 侧消失——
`removed` 中全部为 `status=pending` 的 anchors 条目属预期；回归信号是
`removed`/`changed` 中出现 `status=matched` 的条目、facts 变化，或 u64-sum
证明级匹配不再逐字段一致（用 `--strict` 时请先核对上述预期项）。

| 文件 | family | 期望 |
|---|---|---|
| `sum-u64/sum64_amd64.s` | u64-sum | 证明级命中，双引擎逐字段一致（`changed: 0`） |
| `sum-u64/sum64_lock_amd64.s` | — | 负例：循环体 INCQ 写数据段，违反 read-only，无 `matched` 接管 |
| `sum-u64/sum64_alias_amd64.s` | — | 负例：累加寄存器兼作变址寄存器，两引擎均拒绝，无 `matched` 接管 |
| `count-byte/countbyte_amd64.s` | byte-count-equal | 召回级命中（引擎较 anchors 多接受 ADDB 计数环；路径敏感证明仍归 count_flow 形状） |
| `prefix-diff/prefix_amd64.s` | bounded-first-difference | 召回级命中（函数级 XOR→BSF→SHR 链，与 anchors 同 id 同字段） |
