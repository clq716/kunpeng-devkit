# SVE 内核编写与优化要点（VLA + `c2plan9.py`）

> 适用范围：通过 freestanding C（`<arm_sve.h>` ACLE）+ `scripts/c2plan9.py --march armv8-a+sve` 编写或调优 SVE 候选时按需读取。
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

## 4. 参考资料

- Arm DDI0589 ACLE / SVE Programmer's Guide（指令与 intrinsic 语义规范）
- Arm Developer：From Arm Neon to SVE、SVE and SVE2 programming examples
- GCC / LLVM 官方 SVE 向量化示例（`whilelo` 谓词循环、满载主循环与 `clastb` 归约）
