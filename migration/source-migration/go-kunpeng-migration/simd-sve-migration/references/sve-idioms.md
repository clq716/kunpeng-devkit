# SVE VLA 候选模板库（Skill 1 使用）

> 本库提供循环结构候选，代码以 GNU 语法说明，不是已通过项目验证的 Go 模板。先读[语料接入说明](../../source-migration-scan/references/plan9-corpus-integration.md)并按 V/KR 条件核查算子；本库速查不能覆盖 canonical 语义、FP/掩码/访存合同或工具链命名缺口。最终命名或 WORD 路线由 P0-1 确定，候选按阶段 5 验证后才启用。

## 通用规则（全部变体共享）

- 通用 SVE 循环按当前 VL 建立谓词，步进用 inc* 或 cnt* 得到的动态数量；允许满载循环 + 谓词尾迭代，不把历史 VL 写死为通用步长。
- 源128位分组与物理 VL 分开维护；NEON 辅助可使用其定宽形式，不能因 VLA 把源块重排或归约合并。固定 VL 特化需入口防护和回退。
- 谓词加载 /Z 清零目标非活跃 lane；源 merge-load 需保留旧目标再合并，不能直接等同 /Z。谓词存储只写活跃地址，不是寄存器 merging；掩码、高位与故障抑制按 V35/V75/V116、KR15/KR48 分别核对。
- 按具体指令、内存属性和源合同核查对齐与故障范围，需要时才加 prologue；源仅允许访问的字节数不可扩大。
- 本路线使用无 CALL 的短叶子内核；Z/P 活跃区间、runtime 安全点和栈增长仍需静态核查。谓词复用和多累加链不在历史逐轮重建的 P0-2 结论内，需独立验证。
- **浮点合同与融合结构**：保留源融合/分立结构、源次序与舍入次数；这只是等价的必要条件，还需语料 V38/V105/V106 等的值域、NaN/±0、DAZ/FTZ 和异常状态合同。`fadd/fmla` 是 ISA/GAS 名称，不能推断 openEuler 有对应 Go 命名形式；没有形式时选受限展开或独立验证的 WORD 路线。

## 等价候选维度总览

以下是待筛选的候选轴，只有源合同、工具链和状态条件成立时才可组合，不能先认定全部等价：

| 维度 | 合法候选 | 依据状态 |
|------|---------|---------|
| 循环结构 | 变体 1（每迭代重建谓词）/ 变体 2（满载主循环+单次谓词尾）/ 变体 3（分块预取） | 官方实例已填 |
| 归约分解 | 保留源加法树；允许重排时再考虑 FADDV / 多累加链 | 需源数值合同明确允许；见下文 |
| gather 策略 | 条件化标量辅助；所需形式可表达时另试硬件 gather | 按 KR14 的地址/mask/故障合同和 P0 核查 |
| blend 策略 | 显式选择或经证明的谓词化执行 | 不能增加未选分支的访存、异常或其他副作用 |
| 展开因子 | ×1 / ×2 / ×4（VLA 循环内手动展开多组 Z 寄存器） | 语义已知，收益靠 Skill 3 实测 |
| FMA 融合 | **不是自由维度**：跟随 AVX 源码结构，见通用规则 | 定死 |

通常选 2~3 个有代表性的合法候选，不凑数或做全笛卡尔积。未覆盖算子先按语料/官方证据设计隔离候选；入库与启用分别受验证要求约束。

展开因子说明：LLVM 14 在 Neoverse 上默认对 SVE 循环做展开（官方博客实例可见），说明展开是真实收益来源；但最优因子与微架构端口/寄存器压力强相关，TaiShan 核无公开 SOG，故展开因子候选只给 ×1/×2/×4 三档，由实际交付目标机数据定夺，历史 920B 结果只作参考。

---

## 变体 1：基础 whilelt VLA（一次循环，无单独尾循环）

官方依据：learn.arm.com《From Arm Neon to SVE》核心范式；GCC 11 官方博客给出的规范输出。

结构：入口处理空输入并建立谓词 → 谓词加载/计算/存储 → incw 步进 → whilelo 重建谓词 → b.any 继续。

两个基础示例均以非负 uint32 长度为限；入口显式清除 x2 高32位，索引用64位防止最后一次步进回绕。要求 a/b 不存在改变逐元素依赖的部分重叠，FP 合同及可用目标形式已独立确认；仅展示循环，不包含完整 ABI/能力分发。

```asm
// 语义: for i in [0,n): b[i] += a[i]   (float32)
// 入参: x0=a, x1=b, w2=n (uint32)
    uxtw    x2, w2                  // 清除 x2 未定义高位
    mov     x3, xzr                 // i = 0
    cbz     x2, done                // 空输入不访存/运算
    whilelo p0.s, x3, x2
loop:
    ld1w    z0.s, p0/z, [x0, x3, lsl #2]
    ld1w    z1.s, p0/z, [x1, x3, lsl #2]
    fadd    z1.s, p0/m, z1.s, z0.s // 仅活跃元素运算
    st1w    z1.s, p0, [x1, x3, lsl #2]
    incw    x3
    whilelo p0.s, x3, x2
    b.any   loop
done:
```

要点：
- **不需要任何 tail 处理代码**——谓词天然收尾，这是相对 NEON 的根本简化（官方迁移指南的核心卖点）
- 循环出口条件是 `b.any`（谓词非全零），不是标量比较
- AVX 对照：amd64 版本需要主循环 + 标量 tail 两段；本变体一段解决

适用：合同允许逐元素 VLA 时可作基准候选，不能强行用于固定128位重排或保序横向操作。
tradeoff：入口建立一次谓词，每轮末尾重建一次；短输入的入口成本需实测。

## 变体 2：满载主循环 + 单次谓词尾迭代（谓词复用）

官方依据：LLVM 14 官方博客 `-prefer-predicate-over-epilogue` 输出形态；GCC 对长数组的标准展开形状。

结构：udiv 预计算满载迭代边界 → 主循环用 ptrue 满载谓词、步进用 cntw 的标量加法 → 剩余部分用 whilelt 单次谓词迭代收尾。

```asm
// 语义与入口合同同上；谓词跨满载循环复用需独立通过 P0-2
    uxtw    x2, w2
    mov     x3, xzr                 // 必须在短输入跳转前初始化
    cntw    x5
    cmp     x2, x5
    b.lo    tail                    // 无符号 n < 一向量
    udiv    x6, x2, x5
    mul     x6, x6, x5              // 满载前缀长度
    ptrue   p0.s
main:
    ld1w    z0.s, p0/z, [x0, x3, lsl #2]
    ld1w    z1.s, p0/z, [x1, x3, lsl #2]
    fadd    z1.s, p0/m, z1.s, z0.s
    st1w    z1.s, p0, [x1, x3, lsl #2]
    add     x3, x3, x5
    cmp     x3, x6
    b.ne    main
tail:
    whilelo p0.s, x3, x2
    b.none  done                    // 含 n=0 和整向量结尾
    ld1w    z0.s, p0/z, [x0, x3, lsl #2]
    ld1w    z1.s, p0/z, [x1, x3, lsl #2]
    fadd    z1.s, p0/m, z1.s, z0.s
    st1w    z1.s, p0, [x1, x3, lsl #2]
done:
```

要点：
- 主循环内**零谓词重建开销**，谓词建立成本摊到整个满载段
- 代价是入口除法/边界计算；延迟与收益按实际目标测量，短输入已绕过该除法。
- 尾迭代只有一次谓词化执行，不是变体 1 的"逐步收缩"

适用：剩余长度通常远大于 VL 的长数组。
tradeoff：udiv 入口成本；短数组（n 与 VL 同量级）应选变体 1。

## 变体 3：分块预取（带宽受限算子）

结构：在变体 2 基础上，外层按 K 倍 VL 分块，块内插入预取（PRFH/PRFW 类指令预取下一块），内层满载直行。

要点（部分待验证）：
- 预取指令与距离的经验值在 Neoverse 上有官方优化指南（各核的 Software Optimization Guide），但 **TaiShan 核无对应公开 SOG，预取距离/策略必须靠实际交付目标机测量** `[待P0-3后实测定参]`
- 寄存器压力：块内需要双缓冲时 Z 寄存器消耗 ×2，需检查不溢出
- 短数组上开销不划算，仅对流式扫描/归约前加载类算子生成此候选

---

## 归约类算子专项

HADD/HSUB 是源128位块内的配对结果，不等于全向量求和；V114 明确保持每对的一次运算，V115 点积保持原乘法与加法树。先按 V67/V68 及适用子规则处理，不把它们直接改为 FADDV。

只有用户或项目数值合同明确允许改变结合顺序时，才比较 FADDV、多累加链等归约候选，并定义容差、NaN/±0、异常状态和有效输入范围。保序候选仍按原合同验证；不能为让候选通过而临时扩大 tol。FADDV/CLASTB 等 ISA 名称还需核对实际 Go 命名或 WORD 路线。

条件选取归约需保留原迭代次序、初始结果和无活跃元素时的行为；多累加链及跨迭代 Z/P 状态同时纳入 P0-2。

## 条件执行 / blend 映射专项

- 按 V25/V72、KR09 核对实际元素/字节掩码与源选择方向；浮点比较还受 V39 子规则约束。只有证明数值、flags 和全部副作用等价后才能消除 blend。
- K 寄存器按 KR10 保留 GPR/软件槽权威表示，再按元素粒度临时展开为 P；不能直接寄存器改名，K0 特殊含义、整型 K 运算、merge/zero 与高位清零分别处理。
- 不允许先执行两侧访存或有可观察 FP 异常的运算再仅屏蔽写回。谓词化执行需证明未选分支不会增加故障、异常、调用及其他副作用；提前退出/continue 的顺序合同也要保留。

## gather/shuffle 替换

- gather 先按 V34/V76、KR14 核对索引符号扩展/scale、实际访问宽度、活跃 mask 更新与故障合同；固定 openEuler 快照缺 vector-index 命名形式，使用语料的标量辅助，或另行验证 WORD 硬件候选。不能以一次硬件 gather 直接代替 x86 的部分完成/重启语义。
- shuffle/permute 按具体 V/KR 条目处理源128位组与跨组索引。PSHUFB 可查 V21/V96；该 openEuler 快照没有 ZTBL，不能由 ISA TBL/TBX 自动生成 Go 名称。VPERMPS 的索引形式也不能误写成通用立即数 shuffle。
- 硬件与标量辅助候选在同一完整源合同下比较，并计入状态搬运；只有可表达且条件成立的方案才进入候选集。

## AVX → SVE 映射速查（有官方依据部分）

本表仅作到 canonical 规则的路由；SSE、VEX、EVEX 的宽度、破坏性写回、高位和掩码行为不能合并为同一模板。

| amd64 (SSE/AVX) | SVE | 备注 |
|-----|-----|------|
| 整向量搬运/加载 | V01–V06、KR01 | 精确源宽度、对齐故障与高位写回；predicate 不自动保留所有源状态 |
| SSE 破坏性双操作数 | 实际 V 条目及别名合同 | 保存旧目的；只有活跃性证明后才删除冗余拷贝 |
| FP 加乘/FMA | V38、V105/V106、KR17/对应子路线 | 值域/环境条件、源序和融合次数；检查命名缺口 |
| compare + blend | V25/V39/V72、KR09 | mask 粒度、选择方向、FP 状态与副作用 |
| AVX-512 K | V77/V78、KR10 | 软件 K 与 P 转换；K0、merge/zero 不可省略 |
| gather | V34/V76、KR14 | 地址、mask 更新、故障与工具链形式 |
| HADD/HSUB、点积 | V67/V68、V114/V115 | 保留128位分组与原运算树，不能直接全VL归约 |
| 尾部循环 | 变体1/2，仅在依赖与访存合同成立时 | predicate 控制精确有效范围；处理空输入 |

SSE/AVX 共用核查流程，但必须按实际编码和具体形式匹配规则。MMX/x87、AMX tile 不由这些循环模板处理。

## 实测补充：短匹配的标量快路径（LZ77 类算子）

官方模板默认"整段进向量循环"。实测（920 V200，fastgo）发现：**多数匹配长度 < 一个 8 字节字**，
每次进 SVE 循环都要付 `whilelt` + `cntp` 的建立成本，反而比标量慢。

推荐结构（混合，仍属 VLA 范畴）：

```asm
// 示意: x0/x1 为两个已定位输入地址，x2=maxLen；两端均至少有 maxLen 字节
    cmp x2, #8
    b.lo short_buffer         // 先处理0..7字节，不能先读8字节
    ldr x9, [x0]
    ldr x10, [x1]
    eor x9, x9, x10
    cbnz x9, short_difference // 在已验证字节序下计算首差异位置
    mov x3, #8
    cmp x2, #8
    b.eq done8
    b long_tail              // 从offset=8进入受谓词保护的长尾
// short_buffer/short_difference/done8/long_tail 需按完整函数补齐，不是独立可执行模板
```

要点：
- 快路径命中率通常 >70%，是端到端收益的主要来源；
- 未命中才进 SVE，长匹配仍拿到向量吞吐；
- 该结构在 fastgo 上把 matchLen 从 8936 MB/s 提到 21648 MB/s（+142%）。

**适用边界（920B，klauspost/compress s2 反例校准，2026-11-16）**：上述结论的前提是
**匹配长度分布以长匹配为主**。s2 的输入分布相反（高熵短匹配主导）时实测：

| 结构 | Avg16（短匹配） | Avg64 | Avg256（长匹配） |
|---|---|---|---|
| 标量 16B 循环 + RBIT/CLZ（NEON 基线） | 3588 MB/s | 8398 MB/s | 12407 MB/s |
| 标量 8B 快路径 + SVE VLA | -16% | +24% | +54% |
| 纯 SVE whilelt VLA | -14% | +36% | **+91%** |
| 标量 16B 快路径 + SVE VLA | -3% | +18% | +50% |

- 短匹配（~16B）下**任何混合结构都输标量基线**：每迭代 whilelt+cntp 建立成本吃掉 16B
  量级的有效工作，快路径只是把损失从 -16% 收窄到 -3%，无法转正；
- 长匹配（≥64B）下**纯 VLA 反超混合结构**（+91% vs +54%）：快路径在该分布下是纯开销；
- **Skill 3 择优基准必须覆盖 avg-match-len 三档（如 16/64/256B）**，只测长匹配核级吞吐
  会得到 fastgo 式结论、只测短匹配会得到全面否决——端到端落地决策按目标项目实测匹配
  长度分布加权，s2 判定为不值得替换（短匹配主导、加权后收益无保证）。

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

## 搜索类算子专项：首个/最后匹配位置提取（fzf indexByteTwo 实测定式）

> 来源：2026-11-16 第一档冒烟验证（junegunn/fzf indexbyte2），语义在 920B 真机 C harness 逐条实测定位。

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

新模板入库必须有明确源合同、实际工具链/能力、真值与边界验证、实际目标机数据及取舍说明。未取得目标环境时可以保存项目隔离候选和待验证项，但不宣称已验证模板；不要求所有项目都使用历史 920B。更新共享库需处于明确的 Skill 维护任务中。

## 本库官方依据

- learn.arm.com — From Arm Neon to SVE（whilelt 循环核心范式）
- GCC 11 官方博客 Getting ready for SVE with GCC 11（whilelo 循环 + CLASTB 条件归约实例）
- LLVM 14 官方博客 what's new and improved for Arm（满载主循环+谓词尾折叠形态）
- Arm 官方博客 A case study in vectorizing HACCmk using SVE（谓词化 if-conversion）
- ARM DDI0589 ACLE / SVE and SVE2 Programmer's Guide（指令语义权威参考）
