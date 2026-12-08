# Playbook: 查表打包与有序位流编码（`bitstream-token-encode`）

> 适用形态：动态码表批量查表、字面量/距离附加位拼装、以及 LSB-first/MSB-first 有序位缓冲提交的编码内核。

## 1. 架构拆分：并行查表段 + 标量有序写出段

此类内核分为两段，切忌把串行写出强行塞进向量循环：
1. 批量查表与字段解包段（可向量化）：
   - 将一批（4/8/VL 个）输入字节或 32-bit token 拆解为码表索引与附加位；
   - 查码表获取 `(code, bitLen)` 并拼接附加位（`bounded-code-concat`）。
   - 该段优先按算子先验直出 `neon`/`scalar` 等单档位并经 `c2plan9.py` 编译；仅当阶段 5 ABBA 实测发现退化时，再补编 `sve`（含 SVE gather `svld1_gather_u32index_u32`）同场对比。
2. 有序位流提交段（标量最优）：
   - 将批次内的 `(code, bitLen)` 按输入严格顺序追加到 64-bit 位缓冲（`atoms/primitives/bitbuf_ops.h` 的 `kp_bitbuf_append_lsb64`），满 64 位即执行小端 8 字节写出；
   - 相邻两项总长 ≤ 56 bit 时可先两两预合并再进位缓冲，减少一半移位与分支。

## 2. 边界保护与回退要求

1. 不可观察尾部写保护：
   - 8 字节宽写要求输出缓冲剩余容量 ≥ `batchReserve`（至少保留 8B～48B 安全余量），否则在当前完整批次前提前退出，不消费未提交批次，返回 `(consumed, written, residualBits, residualBitLen)` 由 Go 侧精确收尾。
2. 超长码字回退：
   - 若单符号或合并后码长超出快速路径假设（如 > 32 bit 或 > 56 bit），整批交回标量/Go 路径处理，严禁静默截断高位。
3. VL 处理：
   - SVE 候选应编写 VLA 逻辑（`svwhilelt` / `svcntw`），编译阶段必须由 `c2plan9.py -march armv8-a+sve` 配合 SVE VLA 指令生成，避免在代码中硬编码向量长度假设；局部暂存缓冲过深时通过 Go 侧传入私有 scratch slice。

## 3. 差分验证要求

* 必须逐项比对：`(consumed, written, residualBits, residualBitLen, output[:written])` + 未写入区哨兵字节（验证绝无越界脏写）。
* 重点边界：容量恰好够 / 差 1 字节、位缓冲恰好满 64 位、跨 64 位溢出、以及触发超长码回退的极端码表。
