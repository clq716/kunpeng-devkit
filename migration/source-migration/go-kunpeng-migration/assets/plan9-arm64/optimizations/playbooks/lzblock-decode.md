# Playbook: LZ/s2 块格式解码（`lzblock-decode`）

> 适用形态：函数名含 `s2Decode`/`LZDecode`/`decodeBlock`/`decodeLZ`/`decodeOther` 词干，签名为 `func s2Decode(dst, src []byte) int` 或等效 `(dst *uint8, dstLen int, src *uint8, srcLen int) int`。语义：对 src 逐 tag 字节分派，写字面量体并执行回引用拷贝到 dst，返回写入的 dst 字节数，结构损坏返回 -1。常见于内嵌 LZ/s2 块格式解码且以汇编实现热路径的 Go 项目。

## 1. 适用与路由边界

- 只领块格式解码循环：字面量（tag 低 2 位为 00，含 60..63 长度逃逸）与 copy1/copy2/copy4 三档回引用；fse/huffman 等熵表解码、哈希建表、LZ77 匹配查找、块编码器（`emitliteral`/`emitcopy` 系）各有归属算子，`exclude_name_tokens` 已列 `fse`/`huff`/`lz4`/`flate`/`gzip`/`zstd` 防止抢占。
- s2 的 repeat 扩展（copy1 offset==0 复用上一偏移）不在本算子范围：offset==0 按 corrupt 拒绝。需要 repeat 支持时另立算子并单独建差分基线，不得在本内核内静默放宽。
- 回归固定负向样本：`decodeSeq`（fse 序列执行）、`inflateDecode`（位流解码）、`emitCopy`（拷贝 token 发射）路由结果不变。

## 2. x86 到 ARM64 的移植映射

1. tag 读取与分派：amd64 `MOVBLZX (BX), R_LEN` 后 `ANDL $3` 对应 arm64 `MOVBU (R0), R1` 后 `ANDW $3`；装载零扩展语义一致（`atoms/isa-mapping.csv` M15），掩码保持 32 位宽（M17）。分派用 `CMPW`+`BGE` 到 copy 分支，无需 RBIT/CLZ：低 2 位掩码已给出档位，不要照搬位反转模式。
2. 字面量长度逃逸：amd64 `SHRL $2` 后 `CMPL $60` 阈值链，对应 arm64 `LSRW $2` 加 `CMPW $60`/`BLS`；60..63 逃逸的 1..4 字节小端长度字段用 `MOVBU`/`MOVHU` 装载（M16）后按宽度或运算合成（M18），或一次 32 位 `MOVWU` 装载再移位。
3. copy1 打包字段：长度 = 4 + ((tag>>2)&7)，offset = (tag 高 3 位 << 8) | 次字节，共 11 位；amd64 与 arm64 都无单条抽取，移位或运算展开即可。copy2/copy4 长度来自 tag 的 (tag>>2)+1，不是后续字节；copy4 的 32 位小端 offset 用 `MOVWU -4(R_SRC)` 单条装载。
4. 拷贝执行：amd64 `MOVOU` 16 字节快路径会越界写 16 字节再靠后续迭代修复；C 内核按边界检查分块，块循环条件 `i+16 <= n`，尾段逐字节。offset < length 的重叠拷贝必须逐字节前进（见第 5 节 Bad Case）。
5. 循环出口与零值判定：amd64 `CMPQ`+`JEQ` 的指针比较在 arm64 仍走 `CMP`+`BEQ`；与零比较的出口合并为单条 `CBNZ`/`CBZ`（M19），仅限寄存器对零测试，不得替代非常数比较。
6. 跨 CALL 寄存器：长字面量若降级为 memmove 调用，dst 游标与长度不得依赖被调方覆盖的临时寄存器；amd64 版本曾因调用覆盖临时寄存器算错游标，移植后重算。

## 3. 档位设计

- scalar 档（`no_vectorize`）：完整分派加逐字节拷贝，作差分基准；实际码流中短字面量占比高，直线路径即可。
- neon 档（默认）：分派逻辑与 scalar 完全一致，仅字面量体与非重叠回引用拷贝换 16 字节 `vld1q`/`vst1q` 块加逐字节尾段；重叠拷贝保持逐字节。无 sve 档：串行数据依赖的 token 流没有并行形式，补档需 920B ABBA 实测。
- 两档 freestanding C11，仅 `<stdint.h>`（neon 另加 `<arm_neon.h>`），无 libc、无 atoms 依赖。

## 4. 验证步骤

- 往返验证：用块格式编码器（或按格式手工构造 token）编码已知明文后解码，逐字节比对明文与返回值；字面量 60/61/62/63 四档逃逸与 copy1/copy2/copy4 三档各至少一条正例。
- 重叠拷贝正例：offset 取 1..length-1 各一条（offset=1 即 RLE 展开），比对逐字节展开结果；offset>=length 与 offset<length 两臂都要覆盖。
- 畸形输入负例：截断的字面量逃逸、截断的 copy1/copy2/copy4、offset==0、offset>d、length 超 dst 容量、length 超 src 剩余；每例断言返回 -1，且不越界读写（配保护页用例 len 边界落在页尾）。
- 容量边界：dst_len 恰好等于解码总长与差一字节两档；返回值必须等于写入字节数，畸形时调用方丢弃 dst（允许部分写入）。
- 两档差分：scalar 与 neon 对同一批码流输出逐字节一致、返回值一致，含全部负例的 -1 停止点。

## 5. Good Case / Bad Case

Good Case（非重叠快路径与重叠慢路径分离）：

```c
if (offset >= length) {
    /* plain forward copy; NEON: 16B chunks while i+16 <= n, byte tail */
    for (int64_t i = 0; i < length; i++) d[i] = d[i - offset];
} else {
    /* overlapping forward copy: each output byte feeds the next ones */
    for (int64_t i = 0; i < length; i++) d[i] = d[i - offset];
}
```

Bad Case（对重叠拷贝做 16 字节向量化）：

```c
/* offset < length: WRONG. vld1q reads a stale window of the pattern and
   vst1q writes 16 bytes past the growing region, both beyond the bounds
   the caller reserved; the tail of dst then contains replicated garbage */
for (i = 0; i + 16 <= length; i += 16)
    vst1q_u8(d + i, vld1q_u8(d + i - offset));
```

## 6. 关联资产

- kernel：`optimizations/kernels/lzblock-decode`（scalar + neon 两档，入口 `kp_lzblock_decode_block_scalar`/`kp_lzblock_decode_block_neon`）。
- isa-mapping：`atoms/isa-mapping.csv` M15（零扩展字节装载）、M16（半字装载）、M17（2 位 tag 掩码）、M18（小端字段或移位合成）、M19（对零测试分支）。
- 同域近邻：`copy-tag-emit`（发射侧 tag token）、`lz-emit-literal`（发射侧字面量头）、`lz-seq-exec-dual`（fse 序列执行）；词干互不相交，无抢占。
