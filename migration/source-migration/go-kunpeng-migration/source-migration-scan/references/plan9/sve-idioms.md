# SVE 内核编写与优化要点（VLA + `c2plan9.py`）

> 适用范围：通过 freestanding C（`<arm_sve.h>` ACLE）编写、排查或调优 SVE 源码时按需读取：`scripts/c2plan9.py --march armv8-a+sve` 的常规候选，以及 Sonic Native 专有链的配套 SVE 源码。
> 阶段 4 按算子先验直出单一档位；本篇的多候选同场对比只在阶段 5 ABBA 出现退化后进行。

## 1. VLA 与向量宽度约束

- 常规 SVE 候选直接编写长度无关的 VLA 逻辑：C 源码使用 `svwhilelt_*` 建立谓词与 `svcntb()`/`svcntw()`/`svcntd()` 推进步长，交由 `c2plan9.py --march armv8-a+sve` 编译，避免在算法内部写死 `16`/`32`/`64` 字节宽度（仅 Sonic Native 专有链另需 `--vl=<bytes>`）。
- 谓词加载使用 `z`（zeroing），谓词存储与标量条件写回保持语义对应，避免未活跃 lane 污染输出。
- 循环体内严禁外部 `CALL`：Go 异步抢占只恢复通用寄存器和 V 寄存器低 128 位，不保存 Z 高位和 P 寄存器。
- FMA 融合结构跟随源实现：若源侧为分立乘法与加法且契约要求逐比特一致，禁止擅自合并为单次舍入的 FMA。

## 2. 常见算法形态与候选组合

| 维度 | 可选写法 | 适用与注意 |
|---|---|---|
| 循环形态 | 单循环每轮 `svwhilelt` / 满载主循环 + 单次尾部谓词 | 短数组适合单循环，长数组适合满载主循环 |
| 横向归约 | `svaddv` 单链 / 2～4 路独立累加向量 / `svclastb` 条件归约 | 浮点归约结合顺序变化，需按容差校验，不能做逐比特对拍 |
| 条件选择 | 比较直接生成 `svbool_t` 谓词并控制读写（替代 blend） | 含早退或分支的循环可评估谓词化 if-conversion |
| Gather 加载 | 谓词 gather（`svld1_gather_*`） | 高延迟指令，必须同场保留标量化对照候选实测对比 |
| 展开因子 | `×1` / `×2` / `×4` | 每次控制生成 2～3 个预期收益最高的组合实测择优 |

## 3. 正确性与性能常见问题

- 短输入建立成本：进入 SVE 循环需要建立谓词并初始化步长，短输入（如 `<= 16B`）下标量或混合写法往往快于纯 SVE。调优须覆盖短/中/长三档（如 16B / 64B / 256B），按负载分布评估，不可只看长输入吞吐。
- 重叠回引拷贝（`dst[i+dist] = dst[i]`）：每次向量展开字节数必须钳位到 `min(remaining, VL, dist)`，否则单次加载会读到尚未写入的目标区域，造成数据错误。
- 搜索类算子（`brka` / `brkb` 与 `cntp`）：
  1. `brka`（break-after）包含首个匹配 lane，位置为 `cntp - 1`；`brkb`（break-before）不含首匹配，位置为 `cntp`，两者相差 1。
  2. 空窗口保护：窗口内无匹配时 `brka` 输出全窗口 `true`，必须先用 `cntp` 对原始匹配谓词判空再求 `brka`。
  3. 反向搜索用 `rev` 反转整个 `VL` 内的元素顺序时，窗口判空仍用原窗口谓词，后续 `brka` 与 `cntp` 必须使用 `ptrue` 作为 governing 谓词，不能直接沿用窗口谓词。
- 谓词转位掩码（`movemask` 类写法的 SVE 等价）：
  1. 权重选择用 `svsel` 取 0/1、`svmul` 乘权重，禁止用按位 AND：`b ∈ {0,1}` 与 `w = 2^k` 相与时只有 `k=0` 的权重能存活（`b` 只有 bit 0；8 字节加权和得 `0x01`，期望 `0x0d`）。谓词寄存器之间的 `svand_b_z` / `svorr_b_z` / `svnot_b_z` 不受此限。
  2. 分组窗口从 0 锚定：`svwhilelt_*_u64(op1, op2)` 激活 lane `[0, op2-op1)`，`op1` 只减少激活数量，不偏移窗口；`svwhilelt_b8(j, j + 8)` 恒为 lane `[0, 8)`，取不到 `[j, j+8)`。
  3. 指针已按 `off` 前进时，用 `svwhilelt_b8(0, step)` 配合结果左移 `off` 位；`svwhilelt_b8(off, off + step)` 语义等价，但容易被误读成窗口 `[off, off+step)`，不要这样写。

  ```c
  svbool_t all = svptrue_b8();
  svuint8_t b = svsel_u8(p, svdup_u8(1), svdup_u8(0));        /* 每个 lane 都有定义 */
  svuint8_t w = svreinterpret_u8_u64(svdup_u64(0x8040201008040201ULL));
  uint64_t m = 0;
  for (uint64_t j = 0; j < 32; j += 8) {
      svbool_t gj = svand_b_z(all, svwhilelt_b8(0, j + 8), svnot_b_z(all, svwhilelt_b8(0, j)));
      m |= (uint64_t)svaddv_u8(gj, svmul_u8_x(all, b, w)) << j;
  }
  ```

- 结果归因：SVE 结果与预期不符时，先写标量参考算出期望值，再怀疑工具链或硬件。例如 `a={1,0,1,1}`、`b[i]=1<<(i%8)` 做按位 AND 的正确结果是 `1 0 0 0 0 0 0 0`（`1 & 4 = 0`），把乘法的结果 `1 0 4 8` 当成 AND 的期望，就会把自己的语义错误诊成编译器误编译或硬件解码问题。
- 误编译判据：语义错误在 `-O0`、`-O1`、`-O2`、`-O3` 四档的输出逐字相同；优化器误编译通常不会四档全同。

## 4. 参考资料

- Arm DDI0589 ACLE / SVE Programmer's Guide（指令与 intrinsic 语义规范）
- Arm Developer：From Arm Neon to SVE、SVE and SVE2 programming examples
- GCC / LLVM 官方 SVE 向量化示例（`whilelo` 谓词循环、满载主循环与 `clastb` 归约）
