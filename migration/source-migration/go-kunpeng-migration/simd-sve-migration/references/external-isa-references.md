# 外部 ISA 资源与语料未覆盖形式的查证

执行前先读[语料接入说明](../../source-migration-scan/references/plan9-corpus-integration.md)，按源形式检索 canonical Markdown/CSV 的 S/V/C/M 条目、父子条件和 KR 路线。本文件只补充证据查找方法，不覆盖语料分类或项目已选工具链。

历史 920B 是离线环境；当前项目按实际网络条件核查。离线时使用已取得的固定版本资料并记录缺口，不把历史离线限制推广到所有迁移，也不把 gcc 接受某条编码当作语义等价或硬件可用证明。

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

1. 先检查语料源形式、子规则和选定路线，未命中不等于硬件不支持；U 不等于不可实现。例如 PCMPESTRI/PCMPISTRI 的 V62/V63 保持 U，但 V101/V102 给出仅适用于所列控制字的受限 E，不可一概判“无等价”。
2. 核对源与目标的完整语义合同，包括宽度、别名、flags、128 位分组、mask/high bits、访存与 FP 状态。实际能力检查分别覆盖 SVE、SVE2 和所需子扩展，不从“920”推断。
3. 按 P0-1 已确定的命名或 WORD 路线核对表达能力。汇编成功只证明该工具接受形式；反汇编只核对生成编码，随后仍需差分、回退及目标运行验证。
4. 缺少完整规则时保留诊断或已确认回退。新设计在项目工作目录中作为未验证候选，记录规则、证据、条件及验证状态；不能为套用模板放宽原合同。
5. 只有在明确维护 Skill 时才更新 canonical Markdown/CSV，并同步 ID、父子关系、分类和证据；普通项目迁移结果记入项目 `fix_history.txt`，不自动把新推导写进共享语料或历史实测表。循环模板入库另遵循 [sve-idioms.md](sve-idioms.md) 的验证要求。
