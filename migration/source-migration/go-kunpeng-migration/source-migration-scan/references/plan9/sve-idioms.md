# SVE VLA 候选模板库（SVE 候选手写范式库）

> 状态说明：本库的**循环范式、指令语义、tradeoff 均有官方依据**（来源见文末，ARM 官方迁移指南 + GCC/LLVM 官方输出实例）。代码示例用 GNU 汇编语法记录**语义**；最终产物的 Plan9 拼写以 P0-1 选定的工具链为准，两套拼写不可混用。AI 从本库选 2~3 个变体生成候选，禁止库外自由创造。

## 通用规则（全部变体共享）

- 循环条件用 whilelt/whilelo 类谓词建立，步进用 incw/incd（按元素位宽选后缀），禁止字面量步长
- 禁止出现任何定宽后缀（`.4s`/`.8d`）或对 VL 的数值假设；每向量元素数一律运行期获取（cntw/cntd/cnth/cntb）
- 谓词寻址 `p/z`（zeroing）用于加载，`p`（merging）用于存储，语义上分别对应 AVX masked load / masked store；混用会引入脏 lane 数据
- 加载连续数据前必须保证元素对齐（见 plan9-operator-workflow.md「SVE/NEON 候选生成约束」硬约束 5 的标量 prologue）
- 所有变体在循环体内禁止 CALL（runtime 抢占不保存 Z 高位与 P 寄存器；P0-2 真机验证该防御性写法下零错误，此为长期硬约束）
- **FMA 结构保真**：融合状态跟随源码、禁止顺手融合（融合单次舍入 vs 分立两次舍入，bitwise 不过）——规则全文见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md)「SVE/NEON 候选生成约束」硬约束 9。

## 等价候选维度总览

同一段 AVX 代码存在多条正交的等价实现轴，AI 生成候选时在各轴上取组合，每轴的候选集如下：

| 维度 | 合法候选 | 依据状态 |
|------|---------|---------|
| 循环结构 | 变体 1（每迭代重建谓词）/ 变体 2（满载主循环+单次谓词尾）/ 变体 3（分块预取） | 官方实例已填 |
| 归约分解 | FADDV 单链 / 多累加链（2~4 路） | 官方实例已填 |
| gather 策略 | 谓词 gather / 该步骤标量化+其余向量化 | 官方语义已填 |
| blend 策略 | 谓词化执行（blend 消失）/ SEL 指令显式选择 | 官方语义已填 |
| 展开因子 | ×1 / ×2 / ×4（VLA 循环内手动展开多组 Z 寄存器） | 语义已知，收益靠目标机择优实测 |
| FMA 融合 | **不是自由维度**：跟随 AVX 源码结构，见通用规则 | 定死 |

约束：每次转换总候选数仍控制在 2~3 个（plan9-operator-workflow.md「SVE/NEON 候选生成约束」；2026-11 起范式库仅供模板作者与评审参考），从上述轴中挑预期收益最大的组合，不是全笛卡尔积。

展开因子说明：LLVM 14 在 Neoverse 上默认对 SVE 循环做展开（官方博客实例可见），说明展开是真实收益来源；但最优因子与微架构端口/寄存器压力强相关，TaiShan 核无公开 SOG，故展开因子候选只给 ×1/×2/×4 三档，由目标机真机数据定夺。

---

## 变体 1：基础 whilelt VLA（一次循环，无单独尾循环）

官方依据：learn.arm.com《From Arm Neon to SVE》核心范式；GCC 11 官方博客给出的规范输出。

结构：每迭代 whilelt 重建谓词 → 谓词加载 → 谓词计算 → 谓词存储 → incw 步进 → whilelt 复评 → b.any 继续。

```asm
// 语义: for i in [0,n): b[i] += a[i]   (float32)
// 入参: x0=a, x1=b, w2=n
    mov     w3, wzr                // i = 0
    whilelo p0.s, w3, w2           // 谓词: lane < n
loop:
    ld1w    z0.s, p0/z, [x0, x3, lsl #2]   // 谓词加载 a[i..]
    ld1w    z1.s, p0/z, [x1, x3, lsl #2]   // 谓词加载 b[i..]
    fadd    z0.s, z0.s, z1.s
    st1w    z0.s, p0, [x1, x3, lsl #2]     // 谓词存储（merging）
    incw    x3                      // i += 每向量32位元素数
    whilelo p0.s, w3, w2           // 重建谓词（步进后剩余为0则全false）
    b.any   loop                    // 还有活跃lane才继续
```

要点：
- **不需要任何 tail 处理代码**——谓词天然收尾，这是相对 NEON 的根本简化（官方迁移指南的核心卖点）
- 循环出口条件是 `b.any`（谓词非全零），不是标量比较
- AVX 对照：amd64 版本需要主循环 + 标量 tail 两段；本变体一段解决

适用：最稳、可移植性最好，作为正确性基准变体，**每次候选集必含**。
tradeoff：每迭代 2 次 whilelt 开销（首/尾各一）；n 与 VL 同量级时有效工作量占比低。

## 变体 2：满载主循环 + 单次谓词尾迭代（谓词复用）

官方依据：LLVM 14 官方博客 `-prefer-predicate-over-epilogue` 输出形态；GCC 对长数组的标准展开形状。

结构：udiv 预计算满载迭代边界 → 主循环用 ptrue 满载谓词、步进用 cntw 的标量加法 → 剩余部分用 whilelt 单次谓词迭代收尾。

```asm
// 语义同上
    cntw    x5                      // 每向量元素数（运行期）
    cmp     w2, w5
    b.lt    tail                    // n < 一向量直接走尾
    udiv    x6, x2, x5
    mul     x6, x6, x5              // x6 = 满载前缀长度
    ptrue   p0.s
    mov     x3, xzr
main:
    ld1w    z0.s, p0/z, [x0, x3, lsl #2]
    ld1w    z1.s, p0/z, [x1, x3, lsl #2]
    fadd    z0.s, z0.s, z1.s
    st1w    z0.s, p0, [x1, x3, lsl #2]
    add     x3, x3, x5
    cmp     x3, x6
    b.ne    main
tail:
    whilelo p0.s, w3, w2
    b.none  done
    ld1w    z0.s, p0/z, [x0, x3, lsl #2]
    ld1w    z1.s, p0/z, [x1, x3, lsl #2]
    fadd    z0.s, z0.s, z1.s
    st1w    z0.s, p0, [x1, x3, lsl #2]
done:
```

要点：
- 主循环内**零谓词重建开销**，谓词建立成本摊到整个满载段
- 代价是入口的 udiv（约 20+ 周期，标量除法）；n 很小时 udiv 反而亏
- 尾迭代只有一次谓词化执行，不是变体 1 的"逐步收缩"

适用：剩余长度通常远大于 VL 的长数组。
tradeoff：udiv 入口成本；短数组（n 与 VL 同量级）应选变体 1。

## 变体 3：分块预取（带宽受限算子）

结构：在变体 2 基础上，外层按 K 倍 VL 分块，块内插入预取（PRFH/PRFW 类指令预取下一块），内层满载直行。

要点（部分待验证）：
- 预取指令与距离的经验值在 Neoverse 上有官方优化指南（各核的 Software Optimization Guide），但 **TaiShan 核无对应公开 SOG，预取距离/策略必须靠目标机实测确定** `[待P0-3后实测定参]`
- 寄存器压力：块内需要双缓冲时 Z 寄存器消耗 ×2，需检查不溢出
- 短数组上开销不划算，仅对流式扫描/归约前加载类算子生成此候选

---

## 归约类算子专项

AVX 水平归约（hadd 链 / 提取尾标量）→ SVE 有专用横向指令。**结合顺序与 AVX 必然不同**：

1. **FADDV**（向量内横向求和）：单累加向量模式，最后一条 FADDV 出标量。延迟最低，但循环内依赖链串行。
2. **多累加链**：循环内维护 2~4 个独立累加向量（ILP 打破依赖链），循环尾各自 FADDV 再标量相加。吞吐高，AVX 移植代码几乎总受益于此改写。
3. **条件归约 CLASTB**（官方 GCC 11 实例）：`if (filter[i]) res = x[i]` 类条件选取归约，用 cmpne 建谓词 + clastb 取最后活跃元素，一条指令替代 NEON 不可向量化的整段分支逻辑。

正确性判定：按 plan9-operator-workflow.md「SVE/NEON 候选生成约束」正确性分级用容差（对标 AVX 标量参考值），归约类禁止 bitwise。多累加链的分组求和顺序差异必须在测试用例的 tol 中体现。

## 条件执行 / blend 映射专项

官方依据：HACCmk 向量化案例（Arm 官方博客）——AVX 代码里的 compare+blend 链（`vcmpps` + `vpblendvb`）映射为谓词计算 + 谓词化 select：

- AVX 比较建掩码 + 显式 blend 两步 → SVE 比较直接产出谓词寄存器，计算与存储按谓词执行，**blend 指令本身消失**
- AVX-512 掩码寄存器 k0~k7 与谓词寄存器 P0~P15 是天然对应，但注意：谓词 1 bit/byte，按元素粒度选 whilelt 的后缀（.b/.h/.s/.d）
- 含不可向量化分支（如早退 continue）的循环：谓词化后**两侧都计算、谓词控制谁落盘**，等价于 if-conversion——若 AVX 源码里编译器拒绝 if-conversion 的昂贵分支段落，SVE 谓词化仍可能赢，此时生成该候选值得

## gather/shuffle 替换

- AVX 非连续 gather（`vgatherdps`）→ SVE 谓词 gather（`ld1w { z0.s }, p0/z, [x0, z1.s, sxtw #2]` 类）；gather 多数微架构上是高延迟操作，候选集中**必须同时生成一个"该步骤标量化 + 其余部分向量化"的对照变体**
- AVX 常量下标 permute/shuffle（`vpermps` + 立即数）→ 优先改写为 SVE TABLE/TBX；下标是数据依赖时用谓词 select 链
- AVX 交叉 lane 的 shuffle 在 SVE 无直接等价（SVE 的 EXT/TBL 语义不同），逐案分析，模板库不预定义

## AVX → SVE 映射速查（有官方依据部分）

本表覆盖 SSE2 及以上所有代际（SSE 与 AVX 的逐元素算术/访存指令是同一语义族，仅向量宽度与编码不同，映射到 SVE 的目标指令相同）。

| amd64 (SSE/AVX) | SVE | 备注 |
|-----|-----|------|
| `movups/movaps` 非对齐/对齐整向量加载 | `ld1w/ld1d` 谓词加载 | SSE 代码用 `movaps`（16B 对齐保证）的部分对 SVE 对齐要求是现成满足；`movups` 部分仍需标量 prologue |
| SSE 2 操作数破坏性算术（`mulps X0,X1`） | SVE 3 操作数 | **SSE 特有收益**：SSE 代码为保护操作数插入的 `movaps` 拷贝在 SVE 侧直接消失，转换时删除冗余 MOV |
| `vaddps/vmulps/vfma*`（含 SSE 分立 mul+add） | `fadd/fmul/fmad` (z, 后缀按位宽) | FMA 融合状态跟随源码，见通用规则 |
| `vcmpps` + `vpblendvb`（SSE: `cmpps`+`pblendvb`） | 比较产出谓词 + 谓词化执行 | blend 消失 |
| AVX-512 掩码 k 寄存器 | 谓词 P 寄存器 | 1 bit/byte，注意粒度后缀；SSE/AVX 无掩码，谓词由 whilelt 全量驱动 |
| `vgatherdps` | 谓词 gather | 高延迟，配标量化对照候选 |
| `haddps`/`vhaddps` 水平归约 | `FADDV` / 多累加链 | 结合顺序变，容差判定 |
| 尾部标量循环 | 谓词自动收尾（变体1）/单次尾迭代（变体2） | tail 代码消失 |

SSE 适用性结论：SSE2~SSE4.2 输入与 AVX 输入走完全相同的流程——映射表复用、真值基准同为 amd64 原始输出、候选轴不变；差异只在源码侧特征（破坏性指令带来的冗余 MOV 清理、对齐习惯更友好）。MMX 及更早/x87 时代代码、AMX tile 指令在候选生成约束硬约束 8 中排除。

## 实测补充：短匹配的标量快路径（LZ77 类算子）

官方模板默认"整段进向量循环"。实测发现：**多数匹配长度 < 一个 8 字节字**，
每次进 SVE 循环都要付 `whilelt` + `cntp` 的建立成本，反而比标量慢。

推荐结构（混合，仍属 VLA 范畴）：

```asm
// 语义: 返回 a[prev:] 与 a[curr:] 的公共前缀长度，上限 maxLen
    ld  x9, [x0, xprev]        // 标量 8 字节
    ld  x10,[x0, xcurr]
    eor x9, x9, x10
    cbnz x9, short             // 有差异 -> 直接算尾零字节
    cmp maxLen, #8
    b.le done8                 // 短输入到此为止
    // 长尾才进 SVE 循环（offset = 8）
```

要点：
- 快路径命中率通常 >70%，是端到端收益的主要来源；
- 未命中才进 SVE，长匹配仍拿到向量吞吐；
- 该结构实测把 matchLen 从 8936 MB/s 提到 21648 MB/s（+142%）。

**适用边界（实测反例校准）**：上述结论的前提是
**匹配长度分布以长匹配为主**。目标输入分布相反（高熵短匹配主导）时实测：

| 结构 | Avg16（短匹配） | Avg64 | Avg256（长匹配） |
|---|---|---|---|
| 标量 16B 循环 + RBIT/CLZ（NEON 基线） | 3588 MB/s | 8398 MB/s | 12407 MB/s |
| 标量 8B 快路径 + SVE VLA | -16% | +24% | +54% |
| 纯 SVE whilelt VLA | -14% | +36% | **+91%** |
| 标量 16B 快路径 + SVE VLA | -3% | +18% | +50% |

- 短匹配（~16B）下**任何混合结构都输标量基线**：每迭代 whilelt+cntp 建立成本吃掉 16B
  量级的有效工作，快路径只是把损失从 -16% 收窄到 -3%，无法转正；
- 长匹配（≥64B）下**纯 VLA 反超混合结构**（+91% vs +54%）：快路径在该分布下是纯开销；
- **择优基准必须覆盖 avg-match-len 三档（如 16/64/256B；见 [plan9-operator-workflow.md](../../../references/plan9-operator-workflow.md) 端到端裁决纪律）**，只测长匹配核级吞吐
  会片面高估收益、只测短匹配会得到全面否决——端到端落地决策按目标项目实测匹配
  长度分布加权；高熵短匹配主导的项目判定为不值得替换（加权后收益无保证）。

## 实测补充：重叠回引拷贝的 `min(块, dist)` 约束

LZ77 回引 `dst[i+dist] = dst[i]` 允许重叠。向量化时必须每次只展开 `min(块大小, dist)` 字节，
否则一次加载会读到尚未写入的区域：

```asm
    cmp  x5, x4          // x5=剩余长度, x4=cntb
    csel x6, x5, x4, lt  // min(剩余, VL)
    cmp  x6, x1          // x1=dist
    csel x6, x6, x1, lt  // min(上者, dist)  ← 关键
    whilelt p0.b, xzr, x6
    add  x7, x0, x3      // 目的 = dst + i
    sub  x8, x7, x1      // 源   = dst + i - dist
    ld1b z0.b, p0/z, [x8]
    st1b z0.b, p0, [x7]
```

漏掉第二个 `csel` 是正确性 bug（不是性能问题），表现为随机字节错乱。

## 搜索类算子专项：首个/最后匹配位置提取（实测定式）

> 来源：真机逐条实测定位。

amd64 侧 `pcmpeqb`+`pmovmskb`+`bsf/bsr` 的"比较→位掩码→找首/末置位"链，在 SVE 侧对应"比较→谓词→break 指令+cntp"。**brka/brkb 的语义边界是本类算子最大的坑**：

1. **brka（break-after）产出含首个真 lane**：cntp = 首个真 lane 的位置 + 1，`index = 窗口基址 + cntp - 1`。**brkb（break-before）不含首真 lane**（cntp = 位置本身），两者相差 1，选错直接全组用例 off-by-one。
2. **哨兵判空不可省**：窗口内无任何匹配时，brka 的输出是"全窗口 true"（没有真 lane 可以打断它），cntp = 窗口宽，会被误判为"命中在窗口末尾"。必须先 `cntp x10, p0, p1.b`（匹配谓词本身的计数）判空，为零才继续步进：
```asm
    orr     p1.b, p0/z, p1.b, p3.b     // 两个 needle 的命中合并
    cntp    x10, p0, p1.b               // 窗口内有无匹配（哨兵）
    cbz     x10, next_window
    brka    p2.b, p0/z, p1.b           // break-after：含首真 lane
    cntp    x5, p0, p2.b               // = 首匹配位置 + 1
    sub     x5, x5, #1                 // ← 首匹配位置
```
3. **反向（last occurrence）用 `rev` + brka，cntp 的 governing 谓词必须是 `ptrue` 而非窗口谓词**：`rev` 反转的是整个 VL 内的 lane 顺序，窗口谓词 p0 只覆盖 [x7, x6) 时，反转后窗口落在 VL 高位；若 cntp 用 p0 做 governing，窗口外 lane 不会被计入，计数错乱（实测 n=1 时返回 31）。正确写法：`brka p4.b, p6/z, p2.b`（p6=ptrue）+ `cntp x8, p6, p4.b`，位置公式 `index = 窗口末地址 - cntp`；判空哨兵同样要用 p0 govern（`cntp x10, p0, p1.b`）。
4. **满载主循环（变体 2）中哨兵成本**：主循环内先 cntp 判空再 brka 是两条 cntp/迭代；满载段没有谓词收缩问题（ptrue 窗口=VL），brka 在满载段可直接用 ptrue govern。

判定：整数索引类（返回位置）是 bitwise 判定，无容差。

## 模板补充流程

新模板入库必须：真值对齐通过 + 目标机实测数据 + tradeoff 注释齐全。禁止仅凭静态推理入库。

## 本库官方依据

- learn.arm.com — From Arm Neon to SVE（whilelt 循环核心范式）
- GCC 11 官方博客 Getting ready for SVE with GCC 11（whilelo 循环 + CLASTB 条件归约实例）
- LLVM 14 官方博客 what's new and improved for Arm（满载主循环+谓词尾折叠形态）
- Arm 官方博客 A case study in vectorizing HACCmk using SVE（谓词化 if-conversion）
- ARM DDI0589 ACLE / SVE and SVE2 Programmer's Guide（指令语义权威参考）
