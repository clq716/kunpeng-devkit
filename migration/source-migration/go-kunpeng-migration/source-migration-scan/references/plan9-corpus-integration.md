# Plan9 映射语料接入与使用

本说明供阶段 4.2.2 处理**手写 Go Plan9 汇编**时读取。阶段 2 仍只做依赖识别；CGO/GAS 和 Sonic Native 生成物继续使用各自流程。语料提供条件化迁移及优化依据，不是自动转换器，也不改变已有用户决策或扫描顺序。

## 资源与读取顺序

| 资源 | 职责与读取时机 |
|---|---|
| [原迁移参考](go-plan9-asm-amd64-to-arm64-reference.md) | 保留整体方法、ABI、syscall、风险核查与验证流程。 |
| [映射语料 Markdown](go-plan9-amd64-arm64-mapping.md) | 先读“如何使用分类”“共同前提与记号”；随后只读命中章节、条目及证据。向量另读共同路线条件和对应 KR 组。 |
| [映射语料 CSV](go-plan9-amd64-arm64-mapping.csv) | 与主表对应的 366 条、25 列结构化数据，供筛选和追踪规则；多行单元格必须用 CSV 解析器读取。 |
| [只读查询脚本](../scripts/query_plan9_mapping.py) | 按 ID、关键词、类别或目标路线缩小范围，保留条件、版本、证据和父子关联。输出不能直接用作代码替换。 |

**唯一维护位置**：两份语料均位于 `$SKILL_DIR/source-migration-scan/references/`，`SKILL_DIR` 是 `go-kunpeng-migration` 目录。迁移、编译排错、NEON/SVE 优化及历史案例统一通过本说明访问它们，不从项目根目录、当前工作目录或另一份复制表读取。查询脚本根据自身位置定位 CSV，不依赖启动目录。

**规则冲突处理**：实际项目对应版本的官方语义、汇编器/ABI 和目标能力证据优先；本语料用于逐形式匹配及条件核查。旧速查表、案例和模板只提供实现思路，不得省略语料条件、覆盖父子边界，或用历史机器结果替代本次验证。Markdown 与 CSV 不一致时先核对证据并同步修正，不能静默任选一份；语料缺失时记录资源问题，不退回无条件指令替换表。

语料快照：标量 S01–S145、向量 V01–V125、控制/原子/系统 C01–C88、函数元数据 M01–M08；D 89、E 200、U 77。125 条 V 记录对应 KR01–KR57；V96–V125 共 30 条受限子规则。统计是文档规则数量，不是已实现、已验证或已优化的指令数量。

```bash
# SKILL_DIR 为 go-kunpeng-migration 的绝对路径，不是待迁移项目目录。
python3 "$SKILL_DIR/source-migration-scan/scripts/query_plan9_mapping.py" --stats
python3 "$SKILL_DIR/source-migration-scan/scripts/query_plan9_mapping.py" --id S34 --id C16
python3 "$SKILL_DIR/source-migration-scan/scripts/query_plan9_mapping.py" --query PSHUFB --limit 5
python3 "$SKILL_DIR/source-migration-scan/scripts/query_plan9_mapping.py" --id V96
python3 "$SKILL_DIR/source-migration-scan/scripts/query_plan9_mapping.py" --route SVE --route-category E --limit 5
```

查询只是文本筛选，不解析全部 Go 汇编别名、宏、宽度或编码。未命中时按语料章节和项目工具链继续核对，记录“未覆盖”；不要判为已支持或跳过源操作。默认只返回有限条目，先查看总数和截断标记，再缩小查询或调整数量。选中子规则时连同父项读取；父项查询列出的子 ID 需按实际源形式继续查询。

## 从规则到函数改造

1. **还原实际语义**：依据 DevKit 定位读取完整函数和 Go 声明，确认操作数方向、位宽、寄存器别名、flags 生产者/消费者、访存范围、调用与 ABI。不能只按助记符匹配。
2. **匹配条目及共同条件**：同时读取 `amd64_plan9`、`category`、`arm64_plan9_or_expansion`、`conditions` 和证据。D 仅指条件成立时的一条 Go 语句，可能由汇编器展开；E 是设计路线，仍需实现；U 是资料没有完整通用规则，不等于硬件或某个工具绝不支持。
3. **处理父子与分路线分类**：`parent_id` 子规则仅覆盖所列形式；不满足时回到父项及所选路线的原分类/条件，不把整个族升级为 E。父项不一定是 U，例如 V96→V21。基线 `category` 和 `sve2_category` / `sve_category` / `neon_category` 分开判断，不用基线 D/E 覆盖某路线的 U。
4. **按函数构造候选**：保留 amd64 能力和现有架构隔离方式，重建 arm64 声明、帧与临时状态。未知语义保留为未解决项或采用已确认的等价回退；不拼接中文单元格生成汇编，不静默删除指令。
5. **交接验证计划**：静态匹配完成后按下文记录证据，阶段 5 执行实际工具链编译、差分和性能验证。没有目标机时保留“待验证”。

标量重点检查 `MOVL` 清高位、8/16 位写入保留高位、移位边界，以及 `CMPQ AX,BX` 与目标 `CMP R1,R0` 的操作数方向。比较/减法后的 ARM C 与 x86 CF 极性不同，不能把该关系推广到 ADD/TEST；应连同后续分支、ADC/SBB 等消费者一起核对。条件跳转见语料控制章节，函数元数据见 M01–M08。

## 向量优化与工具链边界

先遵循用户选择、已有签收 arm64 资产和 [SIMD 子流程](../../simd-sve-migration/SKILL.md) 的内核分类矩阵，再对允许优化的向量内核按 **SVE2 → SVE → NEON** 枚举候选。这个顺序不是性能结论，不强制把位流 NEON、CRC32 等价映射或已选纯 Go 方案改成 SVE，也不自动升级工具链。

- 向量命中行须合并原 `conditions`、`vector_route_conditions`、KR 组及 [向量共同条件](go-plan9-amd64-arm64-mapping.md#kunpeng-vector-routes)。核对完整内核的可用规则集合；混合标量/NEON 辅助路径计入搬运成本，不能称为纯 SVE2 优化。
- 基线语法快照为 **Go 1.26.10 / `4e8c85f5319d999bfd7617fdc191631e5634e3c5`**；向量扩展快照为 **openEuler Go 1.24.6 / `d222f2d94fcc375acd48d9752f1d89d0dc29770a`**。它们是资料来源，不是项目必须安装的版本。相同版本号或 openEuler 操作系统名称不足以证明汇编器具备对应扩展；按实际发行分支/提交核对编码器、测试及 runtime，并执行 P0。
- SVE2、SVE、ASIMD 和所需密码学/其他子扩展分别检查；不能由“鲲鹏 920”或 `HasSVE` 推断 SVE2。线程 VL 按入口实际状态处理，不能把某线程的一次查询永久缓存为 goroutine 属性。来源见 [Linux SVE 接口](https://docs.kernel.org/arch/arm64/sve.html)。
- 语料中的 128/256/512 位源状态分片用于保持语义；SVE 性能路线仍按子 Skill 的 VLA 循环要求实施。变宽前证明依赖、别名、128 位分组、尾部和浮点合同，不把固定宽度例子直接复制成生产循环。
- openEuler 命名指令、上游 Go 命名指令与 WORD/GAS 编码路线分别核查，不能混写。语料特别标出了该快照 `WHILELO` / `ZINDEX` 的源序差异和浮点等命名缺口；不能自行给 Arm 名称加 `Z`。缺少命名形式时选择有证据的展开、经独立编码/反汇编验证的 WORD 路线或已确认回退。
- 原始 SSE/VEX/EVEX 的高位保留/清零、掩码 merge/zero、fault suppression 和浮点舍入/异常合同仍有效。Z/P 活跃状态跨调用、栈增长、系统调用及 V/Z 别名需要单独证明；历史机器上的 P0 通过不能替代当前项目验证。

先用满足原语义的实现建立基准，再比较获准的优化候选。阶段 5 在同一目标环境、相同输入与语义合同下比较正确性、内核基准和端到端 benchstat；性能结论以端到端结果为准。扩展不可用或优化无收益时保留已验证回退，不把路线排序当作收益证明。

## 阶段 4 → 5 → 6 的记录

沿用 `$WORK_DIR/reports/fix_history.txt` / `source_changes.txt`，不新增平行报告体系。每个受影响函数记录以下内容；未涉及字段标为“不适用”，没有证据时标为“待核查”。

| 记录 | 内容 |
|---|---|
| 定位与规则 | 文件/函数、源形式，`corpus_ids`、`parent_ids`、`original_category`；向量另列 `vector_route_id`、`selected_route`、`route_category`。 |
| 条件与证据 | `conditions_checked`：条件成立的代码/资料依据、未满足项、来源缺口；不能只填“已读”。 |
| 环境 | `toolchain`：实际版本/分支/提交及命名或 WORD 路线；`cpu_features`、`vl` 及检测方式。 |
| 改造与回退 | 候选、选定实现及理由、保留的 amd64/NEON/Go 回退与分发条件。 |
| 验证状态 | `verification_status` 分别记录静态核查、汇编/构建、差分/专项、回退、性能：待验证/通过/失败/不适用，并附命令、日志和基准。 |

阶段 5 按实际命中条件生成边界用例：位宽/flags/别名/立即数；向量高位、掩码、128 位分组、尾部、非对齐和受保护页边界；ABI/GC、原子顺序；SVE 各可测试 VL、线程/抢占与各分发回退。仅编译成功不代表语义通过，NEON 测试也不能代替 SVE/SVE2 路径测试。

阶段 6 只汇总本项目实际采用的规则、路线、已执行验证及优化结果。未采用、未满足条件、没有目标机、缺失证据分别说明；不把语料中的历史核查或 D/E/U 统计写成本项目覆盖率。

## 来源、缺失材料与维护

本地副本来自用户提供的 `go-plan9-amd64-arm64-mapping.md` 和 `.csv`（2026-11-13 补充版）。保留全部 366 条、25 列、原 ID/分类/条件/版本与远端证据。整合仅增加来源说明，并将未随附的相对链接改指本节对应缺失项。两份语料统一保存在本 `references/` 目录，仓库根目录不再保留重复文件。Markdown 的“本工程”“本机”“本轮已核对”描述原资料收集环境，不代表本 Skill 仓库或本次执行结果。

<a id="missing-qemu"></a>

### 未随附的 QEMU 参考

原路径 `qemu-x86_64-arm64-mapping.md` 及 `#control` 未随附；QS、GV-Q、QC 引用在此记录来源缺口，本节不是原 QEMU 文档。语料内已有固定 QEMU 提交的直接链接仍保留，可在需要时核对相应源码；没有证据时不得声称读过原参考或完成语义验证。

<a id="missing-project"></a>

### 未随附的原工程资料

原路径 `../README.md`、`validation.md`、`../internal/machine/vector.go`、`../internal/machine/legacy_vector.go`、`../internal/machine/avx512.go` 未随附。它们描述原 `kpmigrate` 工程及局部实现，不能据此声称本 Skill 带有这些转换器或已验证同等覆盖。GV-LOCAL-V/L/512 和同名文件引用仅保留来源线索；需要实现证据时应取得原文件或独立验证当前实现。

<a id="missing-toolchains"></a>

### 未随附的原工具链说明

原路径 `kunpeng-toolchains.md` 未随附。其中局部 WORD 演示没有作为本 Skill 的已验证编码引入；本 Skill 的 WORD 流程仍见 [已有编码参考](../../simd-sve-migration/references/go116-word-encoding.md)，并对当前工具链和目标逐项验证。

### 更新检查

更新 Markdown/CSV 时保持 ID 和父子关系稳定，同时更新条目、KR 分类、条件及证据；CSV 用 UTF-8 BOM 和标准 CSV 转义保留多行单元格。运行查询器 `--stats` 检查分布，并核对两份材料的 ID、分类、父子关联、路线和引用一致。新增执行证据记入对应项目验证记录，不能仅因一段目标代码可汇编就把 U 升为“支持”。本次接入的脚本检查不构成 366 条规则的汇编、语义或鲲鹏性能验证。
