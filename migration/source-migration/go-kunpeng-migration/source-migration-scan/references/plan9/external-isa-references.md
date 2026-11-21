# 外部 ISA 权威资源与表外指令查证 SOP（预研机使用）

> 用途：在有网环境（预研机）构建与校对 Plan 9 迁移参考库（SVE 范式/映射语料）时使用。
> **目标鲲鹏服务器通常为离线/受限网络环境**：本文件所列网站禁止在迁移执行中依赖；指令编码的现场权威永远是**路线 C' 的 gcc + objdump 管线**（binutils 即权威），网页只用于预研期的语义查证与模板构建。

## 1. SVE 侧（语义与范式权威）

| 资源 | 用途 | 何时查 |
|---|---|---|
| Arm A-profile Architecture Reference Manual（Arm ARM，developer.arm.com → A-Profile Architecture） | 指令行为最终裁定（谓词语义、NaN 传播、内存序） | 模板/映射表新增条目前；bitwise 对拍失败时 |
| DDI0589 ACLE + SVE/SVE2 Programmer's Guide | SVE 编程范式官方指南 | 已为本库主要依据 |
| Arm Intrinsics Search Engine（developer.arm.com/architectures/instruction-sets/intrinsics/） | 按 intrinsic/指令名反查语义、数据类型、所属指令组 | **表外指令查证第一步** |
| learn.arm.com A-Profile 教程系列：From Neon to SVE、SVE and SVE2 programming examples、SVE and Neon Programming Compared、SVE 优化指南 | VLA 范式、谓词驱动循环、Neon→SVE 差异 | 构建/修订 sve-idioms 变体模板时 |
| GCC/LLVM 官方 SVE 博客（Getting ready for SVE with GCC 11、LLVM 14 Arm improvements） | 编译器实际生成的 SVE 形态（最可信的"标准写法"） | 新增算子变体、对拍疑难时 |

## 2. x86 侧（读懂源指令——迁移第一步的输入侧）

| 资源 | 用途 |
|---|---|
| Intel 64 and IA-32 SDM Vol.2（指令集章节，intel.com → Intel SDM） | 源指令行为最终裁定（尤其 flags 副作用、NaN/饱和语义） |
| Felix Cloutier x86/x64 指令参考（felixcloutier.com/x86/） | 每条指令伪代码 + 变体表，日常查证首选 |
| Intel Intrinsics Guide（intel.com → Intrinsics Guide） | `_mm_*` intrinsic → 指令反查，用于从 Go amd64 汇编注释反推语义 |
| uops.info / Agner Fog 指令表 | 源指令微架构代价（判断该内核在 x86 上是否本来就非瓶颈） |

## 3. Go/Plan9 侧

| 资源 | 用途 |
|---|---|
| go.dev/asm（A Quick Guide to Go's Assembler） | Plan9 语法基础 |
| Go 源码 `cmd/internal/obj/arm64/`（含 asm7.go 指令表） | Go 汇编器支持哪些 arm64 助记符的最终事实源 |
| Go 标准库 arm64 汇编（`hash/crc32/crc32_arm64.s` 等） | Plan9 arm64 语法权威样例（CRC32CW 直接书写先例） |
| Go issues #44734 / #71701 / #65310 | 汇编器缺指令时官方建议（WORD 注入）——已验证结论 |

## 4. 表外指令查证 SOP（写死，遇映射表/模板库未覆盖的指令时执行）

1. **查语义**：Arm Intrinsics Search 定目标 SVE 指令是否存在于该指令组（SVE vs SVE2，920 仅 SVE1）；
2. **试生成**：把候选 GAS 片段喂给路线 C' 管线（`gcc -march=armv8-a+sve` → objdump），编码通过即证明可写；
3. **裁决分级**（按 plan9-operator-workflow.md「内核类型 → 候选分派矩阵」类型判断）：
   - 位流/定宽逻辑 → 改走 NEON 助记符（免 WORD 维护）；
   - 硬件原语（CRC/哈希/原子） → 查逐指令等价映射（plan9 参考 §2.4），先例如 CRC32L→CRC32CW；
   - 确无等价且语义强串行（如 SSE4.2 PCMPESTRI 类） → 判"保持 Go/标量"，记录到映射表"无等价"栏并注明依据，**禁止硬凑 SVE 惯用语**；
   - AMX/tile 类 → 直接拒绝（候选生成约束硬约束 8）；
4. **回写**：新查明的映射回写 sve-idioms 映射表（注明官方依据链接与查证日期），编码进 go116-word-encoding 速查表——使"表外"持续收敛为"表内"。

## 5. 明确禁止

- 迁移执行中（目标机离线）现场抓取本文件所列网页；
- 以博客/论坛答案作为语义裁定依据（只允许 Arm ARM/ACLE/SDM 级别的规范，博客仅提供范式参考）；
- 用"看起来像"的 SVE 指令硬凑无等价语义（宁可标量，禁止语义漂移，见候选生成约束正确性分级）。
