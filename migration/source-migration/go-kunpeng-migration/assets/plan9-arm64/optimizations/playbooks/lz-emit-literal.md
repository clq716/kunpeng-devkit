# Playbook: LZ 行格式字面量块发射（`lz-emit-literal`）

> 适用形态：函数名含 `emitLiteral`/`emitLit`/`literalTag`/`litTag` 词干，签名为 `func emitLiteral(dst, lit []byte) int` 或等效的 `(dst *uint8, lit *uint8, litLen int) int`。语义：先写字面量头，再原样拷贝字面量体，返回写入总字节数。常见于 LZ77 行格式块编码器（2 位块标签 + 6 位长度字段的字节流）。

## 1. x86 到 ARM64 的映射

1. 长度阈值链：amd64 `LEAL -1(DX), SI` 后接 `CMPL $60/$256/$65536/$0x1000000` 对应 arm64 `SUB $1` 后接 `CMPW $60/$256/$65536/$0x1000000` 加 `BLO` 分支；比较用 32 位宽度，字段值 n = len-1。
2. 头字节写法：1 字节头为 `n << 2`（`SHLB $2` 对应 `LSLW $2`，见 `atoms/isa-mapping.csv` S42/S47 族）；逃逸头 0xF0/0xF4/0xF8/0xFC 后跟 1/2/3/4 字节小端 n，连续字节存储在 arm64 上可合并为宽存储，头部小端字段统一走 `atoms/primitives/codec_ops.h` 的 `kp_put_le16/24/32_scalar`。
3. 字面量体拷贝：amd64 短拷贝按 1/3/4/8/16/32/64 字节分档、长拷贝用首尾各 32 字节非对齐 `MOVOU` 覆盖；arm64 对应用 `MOVD`/`FMOVQ` 16 字节头尾重叠块加 16 字节步进中段循环，读写均不越过 [0, n)。
4. 两变量地址：amd64 `disp(base)(index*1)` 在 arm64 上无缩放寄存器格式，`*1` 后缀直接汇编报错；零位移写成 `(Rb)(Ri)`，非零位移先 `ADD` 合成临时地址再带位移访存（`atoms/isa-mapping.csv` D01）。
5. 跨 CALL 寄存器：体拷贝若走函数调用，lit 长度与 dst 游标不得依赖调用方临时寄存器；源家族曾有 arm64 移植因 memmove 调用覆盖临时寄存器而算错游标，改为重算后修复。

## 2. 档位设计

- scalar 档：阈值链 + 逐字节拷贝循环，标记 `no_vectorize`，作为差分基准与短字面量（小于 16 字节，实际码流中占比高）的常用档。
- neon 档（默认）：头部计算与 scalar 档一致，体拷贝用 16 字节头尾重叠块加步进中段循环；字面量体本质上是一次 memmove，不设 sve 档，预测化形式对直线拷贝无实测收益，补档需 920B ABBA 裁决。
- 两档 freestanding C99，仅依赖 `<stdint.h>`（neon 另加 `<arm_neon.h>`）与 `atoms/primitives/codec_ops.h`，无 libc 依赖。
- 不引入整块汇编自动降级版本：源家族的工具链自动降级 arm64 整块汇编编码器曾标记为不可发布并撤回，C 内核是当前可验证的落地形态。

## 3. 边界与校验

- 空字面量：`lit_len <= 0` 返回 0 且不写任何字节。Go 参考实现的 `uint(len-1)` 在 len 为 0 时下溢出 5 字节头，这是调用方约定不传空字面量的实现细节，内核按 0 收敛并在差分里固定。
- 阈值边界：len=60（1 字节头上限）、61（0xF0 头）、256、257（0xF4 头）、65536、65537（0xF8 头）、16777216、16777217（0xFC 头）逐一覆盖；返回值恒等于头长加 lit_len。
- dst 余量：调用方必须预留 header + lit_len 字节；上游曾因外层转换器漏算 1 至 5 字节头导致越界写穿透 `cap(dst)`，绑定检查必须把头长计入。
- 保护页敏感：lit 末字节或 dst 末字节落在页尾时，头尾重叠块不得越过长度边界读写；头长由长度阈值链静态确定，不产生额外读。
- 差分 oracle：纯 Go 参考实现按同样阈值链写头再 `copy`，逐字节比对输出缓冲与返回值。

## 4. 复用边界与路由互斥

- 本算子只收敛 2 位标签 + 6 位长度字段的行格式字面量块；拷贝块发射（`emitCopy`/`copyTag` 系列）是语义不同的兄弟算子，双方路由表已互配排除词，后续变体（如重复偏移特例）须沿用同一组排除词。
- 与既有 compression 域算子（块编码 `encodeblock`、哈希建表 `zerotable`/`inithash`、匹配拷贝 `matchcopy` 系）词干不相交，路由回归需固定 `encodeBlockAsm`、`matchCopyChunk16`、`clearHashTable` 结果不变。
- 无魔数常量可用（60/256/65536 是通用阈值），路由完全依赖词干精确度（priority 110），负向样本须含 `Literature`、`OrderItems` 零误报。
- 小端字节流存储原语 `kp_put_le16/24/32_scalar` 属 codec_ops 共享件，拷贝块、序列头等其他长度/偏移编码器可直接复用，不得在各自内核内重写。

## 5. 关联资产

- kernel：`optimizations/kernels/lz-emit-literal`（scalar + neon 两档，切片按 `(ptr, len)` 双槽展开，返回写入字节数）。
- primitives：`atoms/primitives/codec_ops.h` 的 `kp_put_le16_scalar`、`kp_put_le24_scalar`、`kp_put_le32_scalar`（本簇新增）。
- 指令映射：`atoms/isa-mapping.csv` D01（amd64 两变量有效地址 `disp(base)(index*1)` 到 arm64 的去缩放或 ADD 合成展开）。
- 同域近邻：`lz-hash-block-encode`（块编码主循环）、`match-copy-chunk16`（匹配拷贝）、`exact-tail-copy`（精确尾拷贝）；词干互不相交，无抢占。
