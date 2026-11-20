# 外部 ISA 资源与语料未覆盖形式的查证

执行前先读[语料接入说明](../../source-migration-scan/references/plan9-corpus-integration.md)，按源形式检索 canonical Markdown/CSV 的 S/V/C/M 条目、父子条件和 KR 路线。本文件只补充证据查找方法，不覆盖语料分类或项目已选工具链。

记录本次查证的资料版本及源码位置。离线时使用本地已有的固定版本资料，并注明缺少的证据。

## 权威入口

| 层次 | 来源及用途 |
|---|---|
| x86 源语义 | [Intel SDM](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)，核对源操作数、flags、浮点环境、掩码与故障合同。 |
| Arm 目标语义 | 语料中固定的 Arm A64 ISA/Operation 证据，以及 [Arm ACLE](https://arm-software.github.io/acle/main/acle.html)；按具体形式区分 SVE/SVE2/可选子扩展。 |
| Go 命名与 ABI | [Go 汇编指南](https://go.dev/doc/asm)、项目实际分支的 `cmd/internal/obj/arm64/` 编码器、测试和 runtime；语料固定 openEuler 快照须与实际版本分开。 |
| 系统接口 | [Linux hwcaps](https://docs.kernel.org/arch/arm64/elf_hwcaps.html) 与 [SVE 接口](https://docs.kernel.org/arch/arm64/sve.html)，用于能力、线程 VL 与系统调用状态合同。 |
| WORD 编码 | 项目选定的 GAS/LLVM 汇编器与独立反汇编，见 [WORD 参考](go116-word-encoding.md)；选择匹配具体扩展的目标参数。 |

Arm/GCC/LLVM 的教程与性能案例可提供候选结构，但不能替代具体 ISA 语义、项目工具链或目标机验证。第三方速查只能帮助定位，最终证据回到官方规范/源码。

## 未覆盖形式的处理

<!-- stage41-method -->
以源指令的实际操作数和控制字查询语料父项、子项及对应 ISA 路线，对照源和目标规范核查 flags、掩码、分组、访存与浮点副作用。语料未覆盖的部分由模型依据当前源契约构造可验证实现；已发现的可行 SVE 方向继续生成、接入并实测，记录所依据的形式和能力证据。
<!-- /stage41-method -->

1. 先检查语料源形式、子规则和选定路线，未命中不等于硬件不支持；U 不等于不可实现。例如 PCMPESTRI/PCMPISTRI 的 V62/V63 保持 U，但 V101/V102 给出仅适用于所列控制字的受限 E，不可一概判“无等价”。
2. 核对源与目标的完整语义合同，包括宽度、别名、flags、128 位分组、mask/high bits、访存与 FP 状态。实际能力检查分别覆盖 SVE、SVE2 和所需子扩展，不从“920”推断。
3. 按 [P0-1 复跑方法](p0-experiments.md)确定的命名或 WORD 路线核对表达能力。汇编成功只证明该工具接受形式；反汇编只核对生成编码，随后仍需差分、回退及目标运行验证。
4. 缺少完整规则时，把已知源语义、未覆盖的形式和限制交给本轮模型。对已发现、目标支持且范围内的可行 SVE 路径，生成候选并接入实际入口。记录差分、有效向量数据和同入口性能；仍无法构造时留下实际尝试及诊断，保留待办。
5. 只有在明确维护 Skill 时才更新 canonical Markdown/CSV，并同步 ID、父子关系、分类和证据；普通项目迁移结果记入项目 `fix_history.txt`，不自动把新推导写进共享语料或历史实测表。候选的生成、接入及签收见[阶段 4.1](../SKILL.md)。
