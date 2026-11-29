# Playbook: 串行位流 Huffman / Inflate 解码（`huffman-bitstream-decode`）

> 适用形态：Huff0 1X/4X、DEFLATE inflate、单级/两级查表解码等具有强逐符号位流数据依赖的解码主循环。

## 1. ISA 路线硬原则（避坑）

* **禁止盲目 SVE 向量化**：位流消耗长度取决于上一个符号的查表结果，存在强循环携带依赖。实测表明强行 SVE 化收益为负且增加维护成本。
* **正确发力点**：**标量寄存器驻留 + 必要处 NEON 定宽加速**（用于 16B match copy 或多字节合并写回），通过降低内存访问与分支错预测获得显著加速（通常较纯 Go 提升 1.5×～2.5×）。

## 2. 宿主解耦与状态契约

1. **asm 做稳态，Go 做边界（errno 整数协议）**：
   - Go 侧预检输入/输出缓冲余量（`inSlop`/`outSlop`）及阈值（如小输出回退纯 Go）；
   - 汇编只在安全稳态内循环，遇到块尾符号、输入将尽、输出将满或非法码字时，写回位缓冲/游标并返回整数 `errno`，由 Go 侧映射为 `error` 或接管收尾。
2. **多流寄存器驻留（4X 场景）与紧凑体积**：
   - 将 4 条流的位缓冲与游标尽量驻留于 ARM64 通用寄存器（`R0..R26`，避开 `R18/R27/R28`），优先使用 `bitbuf_ops.h` 的 **`kp_bitbuf_refill_tail64`** 降低续装分支，控制热循环栈帧 `<= 128B`（`c2plan9 --opt-level auto`）；
   - 若解码表存在 `tableLog <= 8` 窄表档位（单次查表无二次跳转），可在每流每轮连续 peek 4 字节后合并为一个 32-bit 存储，并在 Go 侧按 `tableLog` 阈值静态/直接分派，避免重复编译相同 `.s` 入口。
3. **重叠 Match Copy（DEFLATE 等含回引拷贝的解码器）**：
   - 复用 `building-blocks/match_ops.h` 的 `kp_match_copy_exact` 思路：显式分流 `dist == 1`（NEON `VDUP` 广播）、`dist >= 16`（NEON 16B 块拷贝）、`2 <= dist < 16`（安全重叠拷贝），严禁对小距离直接用 16B `VLD1/VST1` 导致读脏。
4. **宿主结构体布局**：涉及 `bitReader` / `inflate` 等宿主结构体时，先运行 `scripts/go_layout_probe.py inspect` 获取当前版本真实字段偏移，绝不硬编码。

## 3. 差分验证与基准验收纪律

* **独立 Oracle**：直接以目标项目纯 Go 解码器（或 `-tags noasmtest`）作为真值，覆盖所有 `tableLog`（如 5/8/9/11）、全部退出码路径（正常完成 / 输入尽 / 输出满 / 非法码 / 非法回引距离）与最小合法流长度边界。
* **性能验收**：禁止热路径函数变量钩子（用编译期 build tags + 直接调用）；必须实测端到端解压 `benchstat`（覆盖文本、二进制、高压缩、低压缩混合语料）。
