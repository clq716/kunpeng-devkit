# 阶段 4 Plan 9 AMD64 静态分析工具第一性原理评审

> 已归档，仅供追查历史。状态和替代文档见[归档索引](../README.md)。

复核基线为 `go-mig-v7` 提交 `49597b5`，语料对照取自同日 183 项目实测报告（`governance-piy8yFUb`：开发集 111 项目 / 1,485 去重代表函数 / 403,706 可达操作；验证集 72 项目 / 342 函数 / 22,841 可达操作）。本目录为只读评审记录，将问题诊断与修改建议分目录存放，供 Codex 逐项核对与反思，不改动源码与资产。

## 评判标准

阶段 4 的原始工程目标是在不让模型直接阅读数千至两万行原始 amd64 汇编的前提下，生成功能等价、GC 安全、性能达标的 `*_arm64.s`（经 `c2plan9.py` 从 freestanding C 编译），并由 `go_verify_gate.py` 与 `go_dual_build_diff.py` 做测试与差分验收。工具评审依据 5 条标准：

1. 目标对齐度：主要工程复杂度是否直接服务于下游写出正确高效的 ARM64 C 代码。
2. 语义压缩比与可消费性：对无法整核替换的 95% 以上代码，产物是压缩了阅读规模，还是膨胀为更大的指令明细。
3. 单一事实源：指令语义、数据流与模式识别、资产绑定是否各只维护一套权威实现。
4. 验证成本收益比：严格静态证明是否聚焦在动态测试难以兜住的硬边界（ABI0、GC 写栅、不兼容证伪），避免与下游编译和差分重复投入。
5. 跨项目泛化能力：验证集上的 L1–L4 覆盖率、未知缺口放大倍数及新增算法维护成本是否可控。

## 当前设计中应保留的核心能力

1. Go 前端与宿主上下文抽取（[main.go](../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/main.go)、[hosts.go](../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9-cfg/hosts.go)）：按构建约束筛选生效 `.s`，提取 Go 签名、ABI0 槽位、调用方守卫、续写路径、分发变量与纯 Go 对照实现。这是任何通用反编译器都无法替代的 Go 领域契约。
2. 召回、识别与适用性分离（[asset_registry.py](../../../../../migration/source-migration/go-kunpeng-migration/scripts/asset_registry.py#L974-L1127)）：严格区分 `hint` 与 `matched`，阻止名称或指令线索直接放行不兼容内核与骨架（例如已准确拦截 32 位表误套 64 位码表骨架）。
3. GC 指针写、可观察写入分类与出口返回完整性检查（[plan9_gc_safety.py](../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_gc_safety.py)、[plan9_regions.py](../../../../../migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_regions.py)）：保护动态单测容易漏检的运行时安全边界。
4. 确定性与有界执行：函数级工作预算、无环类型化查询编译、并发逐字节一致性与摘要失效检查。

## 目录索引

| 分类 | 文档 | 核心内容 |
| :--- | :--- | :--- |
| 问题诊断 | [problems/01-目标错位与语义压缩缺失.md](problems/01-目标错位与语义压缩缺失.md) | P1：91.4% 单指令窥孔绑定、0 整核 / 0 骨架、697 碎块与 15 MB 原始明细；反方论点 A/D |
| 问题诊断 | [problems/02-双引擎分裂与L1长尾雪崩.md](problems/02-双引擎分裂与L1长尾雪崩.md) | P2：双分析引擎与四套 L1 表并行；P3：手工 ISA 表长尾与 16.7 倍污点放大 |
| 问题诊断 | [problems/03-查询表达力天花板与工作流脱节.md](problems/03-查询表达力天花板与工作流脱节.md) | P4：无规范化非递归 CQ 的天花板；P5：97% 候选噪声、局部误杀与下游脱节；反方论点 B/C |
| 修改建议 | [proposals/01-第一性原理重构方案与演进顺序.md](proposals/01-第一性原理重构方案与演进顺序.md) | 推倒重来的 4 层架构、静态证明与差分验证分工表、P0–P2 演进顺序与非目标 |
| 修改建议 | [proposals/02-P0止血-L1结构表解耦与去噪解绑.md](proposals/02-P0止血-L1结构表解耦与去噪解绑.md) | S1–S3：机读结构 L1 表、消除全寄存器污点与候选噪声、解绑单指令标量原语 |
| 修改建议 | [proposals/03-P1核心补齐-宏展开保留与保真SSA压缩.md](proposals/03-P1核心补齐-宏展开保留与保真SSA压缩.md) | S4–S5：前端保留宏展开与同构折叠、保真 SSA 规范化与紧凑伪 SSA 行为摘要 |
| 修改建议 | [proposals/04-P2收敛-双引擎统一与产物消费对齐.md](proposals/04-P2收敛-双引擎统一与产物消费对齐.md) | S6–S7：退化拆分 `plan9_regions.py` 合并引擎、收紧产物契约与元治理节奏 |

## 给 Codex 反思的 5 个关键问题

1. 面对一个无纯 Go 对照实现的 5,000 至 20,000 行 amd64 汇编函数（例如当前开发集 0 缺口、0 绑定的 21,888 指令密码函数），按现有工作流“禁止模型读原始汇编”，模型实际应该读哪份输出才能写出正确 C 代码？
2. 阶段 4 的编译目标是 Clang freestanding C，把 `ROLQ`/`RORQ`/`BSWAPL`/`MULQ` 做成 L4 强制绑定、切碎 `residuals.json` 并在 `plan9_plan.py` 触发 `override` 审批，带来的净收益是正还是负？
3. 验证集仅 1.5% 的未建模指令就通过 `cpg.py:154-157` 毒化了 25.3% 的可达操作，继续手工补 `instructions/amd64.json` 和 `avx_effects.py` 能否收敛，还是必须把“结构读写”与“代数语义”解耦？
4. 在下游已有 `c2plan9.py` + `go_verify_gate.py` + `go_dual_build_diff.py` 差分验收的前提下，静态分析应把严格证明留在负向证伪（拦截不兼容）与硬边界（ABI/GC），还是继续追求正向整函数等价证明（当前 183 项目 0 命中）？
5. 在 `plan9_regions.py`（1,576 行过程式识别）与 `plan9_patterns.py`（声明式关系查询）长期并存的情况下，是继续通过 `anchor` 与 `site_parameters` 打补丁，还是尽早统一到单一规范化 IR 上？
