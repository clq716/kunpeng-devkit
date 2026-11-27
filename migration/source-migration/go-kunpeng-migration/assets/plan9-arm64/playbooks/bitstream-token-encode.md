# Playbook: 查表打包与有序位流编码（`bitstream-token-encode`）

> 适用形态：DEFLATE / Huff0 动态码表批量查表、字面量/距离附加位拼装、以及 LSB-first/MSB-first 有序位缓冲提交的编码内核。

## 1. 架构拆分：并行查表段 + 标量有序写出段

此类内核天然由两段构成，切忌把串行写出强行塞进向量循环：
1. **批量查表与字段解包段（可向量化）**：
   - 将一批（4/8/VL 个）输入字节或 32-bit token 拆解为码表索引与附加位；
   - 查码表获取 `(code, bitLen)` 并拼接附加位（`bounded-code-concat`）。
   - 该段可生成 `scalar`、`neon`、`sve`（含 SVE gather `svld1_gather_u32index_u32`）三档候选，经 `c2plan9.py` 编译对比。
2. **有序位流提交段（标量最优）**：
   - 将批次内的 `(code, bitLen)` 按输入严格顺序追加到 64-bit 位缓冲（`building-blocks/bitbuf_ops.h` 的 `kp_bitbuf_append_lsb64`），满 64 位即执行小端 8 字节写出；
   - 相邻两项总长 ≤ 56 bit 时可先两两预合并再进位缓冲，减少一半移位与分支。

## 2. 安全守卫与精确回退契约

1. **不可观察尾部写保护**：
   - 8 字节宽写要求输出缓冲剩余容量 ≥ `batchReserve`（至少保留 8B～48B 安全余量），否则在当前完整批次前提前退出，**不消费未提交批次**，返回 `(consumed, written, residualBits, residualBitLen)` 由 Go 侧精确收尾。
2. **超长码字回退**：
   - 若单符号或合并后码长超出快速路径假设（如 > 32 bit 或 > 56 bit），整批交回标量/Go 路径处理，严禁静默截断高位。
3. **VL 无关性**：
   - SVE 候选必须使用 VLA（`svwhilelt` / `svcntw`），**禁止假设 `VL == 32`（256-bit）**；如需局部暂存栈缓冲，须确认栈需求 ≤ 512B（满足 Go `NOSPLIT` 约束）或由 Go 侧传入私有 scratch slice。

## 3. 差分验证纪律

* 必须逐项比对：`(consumed, written, residualBits, residualBitLen, output[:written])` + 未写入区哨兵字节（验证绝无越界脏写）。
* 重点边界：容量恰好够 / 差 1 字节、位缓冲恰好满 64 位、跨 64 位溢出、以及触发超长码回退的极端码表。
