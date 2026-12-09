# Playbook: 线格式 copy-tag 发射（`copy-tag-emit`）

> 适用形态：函数名含 `emitCopy` / `emitCopyTag` / `copyTag` 等词干；签名为 `f(dst []byte, offset, length int) int`，把一个回引用按线格式 token 规则拆成 tag 字节加定宽小端 offset 字段写入 `dst`，返回写入字节数。热路径是短分支加 1~3 字节写，无输入读取。

## 1. 线格式家族与路由互斥

- 同一家族的发射操作共三类：literal-tag（字面量 token）、copy-tag（本算子）、repeat-tag（扩展档的重复压缩，只改编码大小不改解码输出；字节序列与基础档不同，暂无算子）。
- 解码侧 `match-copy` 类算子做内存展开，编码侧 `encodeBlock` 是匹配查找循环（路由到既有 `lz-hash-block-encode`），熵编码走 `bitstream-*` 系；本算子只领 tag 发射函数，严禁抢占上述既有算子路由。
- 与 literal-tag 兄弟算子双向互斥：本算子 `exclude_name_tokens` 已列 `emitliteral`/`literal`，兄弟算子必须反向排除 `emitcopy`/`emitcopytag`/`copytag`。

## 2. x86 到 ARM64 的映射

1. token 三档由 tag 字节低 2 位区分：type1 共 2 字节（限 length 4..11 且 offset<2048）、type2 共 3 字节、type3 共 5 字节（扩展档，offset>=65536）；其余高位是 length 字段。
2. 分档循环两臂照搬：length>=68 发 64 档，65..67 发 60 档；64±4 的非对称阈值保证尾段落进 2 字节档（见 `atoms/isa-mapping.csv` E01、E02）。
3. type1 tag 打包在两架构不同：x86 用 `SHRL $8`/`SHLB $5` 操作字节寄存器，arm64 无字节移位，等价实现是整字 `LSRW $3` 后 `AND $0xe0`，移位方向相反是最常见移植出错点（E03）。
4. 尾段切换条件 `length>=12 || offset>=2048` 必须逐字保留：2 字节档 offset 字段只有 11 位（E04）。
5. arm64 汇编移植三条硬约束：无缩放寄存器操作数格式（`(Rx)(Ry*1)` 汇编失败）、栈帧大小 8 (mod 16) 对齐、NOSPLIT 帧内调用运行时例程后被覆盖寄存器必须重算（E06）。

## 3. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：token 是数据依赖的 1~3 字节写，NEON/SVE 无收益。
- 可调度自由度来自 tag 与 offset 字段的寄存器级联合并，不在向量宽度。
- repeat-tag 优化属于扩展档家族，与本 kernel 的差分基准字节序列不同，不得混入同一差分验证，也不得写进本算子契约。

## 4. 边界与校验

- 前置条件：`4 <= length`，基础档 `1 <= offset <= 65535`，扩展档 `offset <= 0xffffffff`；越界输入返回 0 且不写内存。
- 调用方必须预留容量：每 64 字节 length 最多一个 5 字节 token 加一个尾 token；上游曾因少算字面量头加后续 copy 所需容量两次写出界，回归必须包含容量边界用例。
- 差分基准：基础档以纯 Go 参考实现为准逐 token 位级等价；扩展档以同族无 repeat 版本为准；67/68 分界（3+2 字节优于 3+3 字节）与 11/12、2047/2048 边界用例必须成对出现。

## 5. 上游教训（已抽象为通用约束）

- 对发射器做分支预测重排或查表化均被回退：档位顺序是编码格式的组成部分，重排会破坏差分；tag 算术只有几条移位或运算，查表徒增缓存压力且实测变慢。严禁重走这两条路线。
- amd64 汇编机械降级到 arm64 的自动生成路线实测不敌纯 Go 回退，已整体撤回：发射器是短分支密集代码，必须按 arm64 指令语义手写或保留纯 Go 路径。
- arm64 初版直接照搬 amd64 寄存器分配习惯，先后引入 scaled format 汇编失败与寄存器被运行时调用覆盖两类缺陷；移植后必须整档汇编并跑全量差分。

## 6. 关联资产

- kernel：`optimizations/kernels/copy-tag-emit`（变长入参，返回写入字节数）。
- primitives：`codec_ops.h` 的 `kp_put_le16_scalar` / `kp_put_le32_scalar`；literal-tag 兄弟算子复用同一对小端写字段原语，不重复新增。
- isa-mapping：`E01`–`E06`。
