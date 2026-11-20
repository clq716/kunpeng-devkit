# 普通 Plan 9 基本块事实与语义检索

阶段 4 完成 DevKit 扫描后，按迁移范围分析普通 Plan 9 函数。阶段 2 的 CFG 提供源码控制流。本节补充数据依赖、可观察行为和模板核对依据，先形成记录，再生成候选。阶段 4 使用 [`inspect`](plan9-replay-and-delivery.md#阶段-4-的检索与生成检查)统一提取可达范围、区域线索和基本块事实，并检索三类资源。以下独立工具用于排查个别函数及辅助范围。

## 从 TEXT 入口确定静态可达范围

```bash
python3 -B "$SKILL_DIR/scripts/plan9_blocks.py" scope \
  --cfg "$WORK_DIR/asm_graph/cfg.json" --function "$CFG_FUNCTION_ID"
```

先核对 `reachable_blocks`、`loop_hints` 和 `cycle_components`，沿局部标签检查主循环、尾部和各出口。自然循环从内到外归纳。对多入口或残余回环逐条核对入口和出口，并保留可能影响它的未解析边。由已确认能独立替换的操作划定区域。范围内存在跨 TEXT 的直接调用或跳转时，再加 `--follow-direct` 寻找目标，逐个分析目标 TEXT。符号按当前 CFG 选入的文件、架构和可确认的作用域及 ABI 解析。调用保留继续执行的边，跳转保留原种类；间接、外部或不唯一的目标留在缺口记录中。

## 发现可单独改写的区域

从每个纳入范围的 TEXT 入口扫描可达循环，保存发现结果，按需加 `--follow-direct`：

```bash
python3 -B "$SKILL_DIR/scripts/plan9_blocks.py" discover \
  --cfg "$WORK_DIR/asm_graph/cfg.json" --function "$CFG_FUNCTION_ID" > "$REGION_PROPOSALS"
```

目前从 amd64 汇编识别有界首差扫描、索引查表与顺序写出线索、反向双字节查找、有符号 int32 最大值和可打印 ASCII 校验。输出提供候选块、源码行、指令证据和待核对条件。按路径检查查表结果是否能独立算出，区分准备代码与必须按顺序更新的输出状态。首差扫描要验证读范围、精确失配位置、全等返回值与尾部。为每个线索记录确认的区域或具体的待核实与排除原因。发现结果用于复核。没有线索时继续用完整函数、调用方和热点证据划分区域。

`inspect` 的 `automatic_regions` 将 CFG 证据和代码块目录对照。独立执行可省略 `--function` 扫描全部 TEXT 入口：

```bash
python3 -B "$SKILL_DIR/scripts/plan9_blocks.py" analyze \
  --cfg "$WORK_DIR/asm_graph/cfg.json" --project-root "$PROJECT_ROOT" \
  --go-version "$PROJECT_GO_VERSION" --features asimd sve
```

此入口核对当前源文件的摘要，再从实际分支边、操作数和指令依赖推导证据。首差结果的证明可覆盖固定宽度的连续字节块，调用者仍须保证对应区间可读。查表证据指出读取宽度、索引来源和掩码用法，并列出表边界、暂存区、旧写出器等仍需核对的条件。分别按唯一函数 ID 统计发现、局部内核精确命中和具备 SVE 生成入口。接入与差分测试按实际产物统计。

### 从本轮 CFG 批量交接 SVE 候选

在确认目标 Go 和 ISA 后，对本轮 CFG 执行一次 analyze，保留完整结果。已有结果可用 plan9_migration_handoff.py --analysis <分析 JSON> --brief 汇总，也可按精确 CFG 函数 ID 筛选。从 `functions[].sve_execution` 读取每个必须生成的源区域，按 `summary.required_sve_paths` 对账。多个落点可复用同一内核，仍在各落点核对宿主、实际分派及差分。旧分析缺少这个字段时，用本轮工具从原 CFG 重新生成交接。任务仍由确认的源 `TEXT` 清单确定。未发现自动区域时照常从整函数开始检索，并核对其控制流和状态。自动结果表明局部内核的证明范围和剩余宿主条件。按 `host_blockers` 核对调用方守卫、尾部及状态，记录仍需人工确认的区域。同一个局部实现可共享，每个源函数入口保留独立的接入和验收证据。整函数、局部助手及模型编写的交付候选统一使用正式资源计划。正式资源检查复用已有结果时，当前源码、CFG、Go 工具链、目标特性和资源版本均一致即可复用自动区域分析；查询和人工语义契约按本轮输入检查。

## 批量复跑本地语料

用批量入口扫描同一目录下的项目并评估模板库更新。每个项目取 Git 提交的源码，缓存复核文件与工具摘要。报告按文件记录分类及未展开的 Git 子模块，按函数保存实际 Go 声明、形状及契约命中、可执行规则和未核对项。Linux/amd64 默认按 GOAMD64=v1、无自定义标签清点。Go 版本或 CGO 依赖未知的汇编构建条件保留为待核对。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_corpus.py" \
  --repos-root "$REPOS_ROOT" --cache-dir "$WORK_DIR/snapshots" --output "$WORK_DIR/baseline" \
  --extractor "$CFG_EXTRACTOR" --go "$COMPARISON_GO" \
  --feature asimd --feature crc32 --feature sve
```

更新规则或模板库后，用相同参数和新 `--output`，加 `--compare "$WORK_DIR/baseline/summary.json"`。复跑使用基线的源码提交并检查比较条件。汇总分别计数签名线索、精确局部契约和指令规则。指令规则保留展开后的基本块、块内位置和物理行，同一宏行的多条指令各自按操作数核对。源码字节重复和多个 ISA 变体用不同统计口径。新增模板保留源码和许可出处，先在独立包走生成、ARM64 编译和语义差分，再按真实验证更新索引。报告里的可生成项以同一 Go 版本和目标特性筛选生成入口。是否可用原生编码须以候选探测为准。接入宿主仍需核对调用与退出。

## 提取基本块事实

从本轮 `$WORK_DIR/asm_graph/cfg.json` 选择函数的完整 `id`，用当前工作副本验证源文件摘要。源文件内容一致时可复用从原项目提取的 CFG。另行核对本轮架构、有效构建约束及相关 Go 声明。函数内容或有效预处理条件变化时，以当前源码复核，过期块号不作为证据。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_block_facts.py" \
  --cfg "$WORK_DIR/asm_graph/cfg.json" --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" --function "$CFG_FUNCTION_ID"
```

成功时返回 `function_key` 和 `facts` 产物路径。机器事实保存到 `$WORK_DIR/asm_graph/semantics/<function_key>.facts.json`。脚本只读源码与 CFG，使用 Python 标准库。当前规则覆盖选定的 amd64 源指令形式，状态为 `partial` 时按块查看缺口。汇编器插入的栈和 ABI 操作仍按项目工具链核对。

| 脚本提取的事实 | 模型要核对的判断 |
| --- | --- |
| 基本块、指令位置、分支目标和边类型 | 哪些块共同实现一个算法步骤，区域切入和退出位置 |
| 已支持形式的寄存器读写、宽度、flags 与访存表达式 | 地址对应的参数和字段，可读写范围、别名、调用与 ABI 约束 |
| 块内先读后定义的寄存器，flags 的跨块可能来源，以及未知指令形式 | 区域输入输出、边界和副作用，跨块寄存器活跃值和替换前提 |

先用指令的寄存器、flags、访存和分支事实归纳基本块，再按路径把块归纳为语义区域。沿回边检查状态传播至相关事实稳定，沿用工具已有的 flags 工作队列。以 Go 声明、调用点和完整退出条件复核整函数契约，并将调用方的前置条件带回区域核对。未知形式、未解析转移及可能受影响的依赖对照完整函数复核，保留未解项。CFG 缺失、摘要不符或提取器不可用时，可按当前源码完成语义和资源核对，登记缺口并用实际文件与行号定位。

## 核对 Go 入口与融合范围

从扫描后任务中的源 `TEXT`、本轮 CFG 和阶段 2 交接里的 Go 调用线索出发，按当前源码、架构和有效构建条件核对声明、分派与调用点。定位实际业务入口后，沿能从源码确认的调用读取参与同一热循环、共享状态或交接的 Go 助手和汇编符号。调用追踪限定在本轮入口及相关文件。函数值、接口方法或其他间接分派中尚未确认的目标，记录位置和影响，保留为待核对。没有可用 CFG 时以实际文件、符号和行号定位。

把 CFG 块、指令和直接边保留在工具事实中。Go 声明、调用点、分派条件和具体读写顺序可用当前源码位置核对，写入现有 `contract` 和对应区域的依据。对拟融合区域另行说明输入、活跃值、别名及共享状态、可合并的工作、原有执行顺序、异常出口和 Go 继续位置。等价性、可达分派和性能收益依据各自证据判断。尚缺的依据记入 `unresolved`，涉及区域时沿用 `regions[].reuse` 登记结论。原 `TEXT` 的源行与 Go 宿主的源码位置分别引用，关联同一实际入口。

## 保存函数与区域契约

在同一目录写入 `<function_key>.json`，重复提取事实时保留模型核对记录。缺少可用 CFG 时按实际源文件、架构和符号为记录命名，`facts` 记为 `null`，并说明原因。每份记录至少包含：

| 字段 | 内容 |
| --- | --- |
| `schema_version`、`function_id`、`source` | 版本 `1`，函数身份和源码相对路径 `source.file`、`source.sha256`、`source.goarch`、有效构建配置或未知项。结构化匹配按 CFG 核对这三项源码身份 |
| `facts` | 本轮事实文件路径，或 `null` 并在 `unresolved` 解释缺口 |
| `contract` | 语义检索词，Go 签名，参数和结果，边界、别名和可观察副作用，支撑结论的块号与行号 |
| `regions` | 区域 ID、入口和各出口、源码行及组成块、语义检索词、输入输出和活跃值（含 flags）、跨迭代依赖、访存范围和别名、尾部与可观察状态，附源码或调用点依据。 |
| `regions[].blocks` | 本区域对应的 CFG 块 ID 数组。块内切分同时记录行范围 |
| `regions[].sve` | 人工从本区域发现 SVE 方向时，填写非空字符串说明数据流与可尝试的范围，沿用阶段 2 的区域 ID，标明 `source_lines` 或可达 CFG 块。无模板、需模型补写或仍在核对宿主合同时也登记。正式 `inspect` 合并任务交接、各次语义登记及区域检索的 SVE 命中，以供生成和测试。 |
| `regions[].reuse` | `eligible` 表示静态核对确认有可独立替换的契约，与现有库是否命中无关；`ineligible` 表示有具体排除依据；`pending` 表示区域边界或契约尚待核实 |
| `regions[].semantic_facts` | 已核对的结构化事实。键与[现有块索引](../assets/plan9-arm64/blocks/index.json)的 `region_match.required` 一致，每项为 `{"value": 值, "evidence": "源码行、CFG 块或调用点依据"}`。例如 `operation` 为 `xor`，`alias` 为 `exact-or-disjoint`。未证明的值省略并在 `unresolved` 记录 |
| `unresolved` | 未知项、涉及的块或行、对候选的影响 |

区域可在基本块内部按指令划分。按数据依赖和副作用确定边界，明确所有进入和离开路径及边界处需要保留的状态。合流点、循环和隐式状态以完整函数为上下文核对。分步记录正常迭代、零次迭代、提前退出及尾部如何返回，同步核对跨迭代值、访存边界和可观察写入。

### 生成前核对契约

- 整函数模板须在 `contract.templates[模板 ID]` 记录 `status: "matched"`。用 `signature`、`boundary`、`effects` 三个说明分别关联 ABI、参数及返回值，边界及别名，和副作用及退出条件的源码或调用点证据。若另做独立的优化候选，在该候选将已确认模板登记为 `reference` 并说明选用另一方案的原因。
- 代码块用 `region_id` 引用同一语义文件中 `reuse: "eligible"` 的区域。区域内默认核对所列 CFG 块的全部指令，切在块内时用 `source_lines` 表明精确源行。计划中的行须和核对范围一致。一行包含多条指令时，行级复用需覆盖该行的完整指令范围。具有 `region_match` 的资产使用结构化匹配结果。其他块用真实检索命中及 `regions[].templates[模板 ID]` 中的 `status: "matched"` 和 `evidence` 确认适用。
- 有回环、块内切分、调用或相关 CFG 缺口的区域，从 `inspect` 返回的 `match.regions[].control_flow` 核对 `entries`、`exits`、`back_edges`、`calls`，将边的完整对象写入语义区域的 `control_flow`。端点为 `块 ID:源码行:块内指令序号`，序号从 0 开始。追加 `loop_carried` 和 `evidence` 说明状态如何带到回边或交回宿主，以及依据。对 `gaps` 中确有证据的条目，写 `resolved_gaps: [{"gap": 原条目, "evidence": 说明}]`。仍有疑问时记 `reuse: "pending"` 和区域的 `unresolved`，继续处理其他区域。
- CFG 缺失或部分源行未入图时，可在 `regions` 记实际的 `source_lines` 及模板契约，省略 `blocks`。边界的 `entries`、`exits` 和 `back_edges` 用含源位置的说明数组登记，仍提供 `loop_carried` 和 `evidence`。与已知 CFG 部分重叠时，另从 `match.source_based_flow[region_id]` 核对可见边和相关缺口，放入 `control_flow.cfg_edges`。缺口影响范围内的替换保留待核对。

判断可批处理范围时，记录元素宽度和可独立处理的工作量，说明依赖是可结合归约、必须保持顺序的递推，还是可以分离的状态更新。检查改写是否改变错误、提前退出、已消费数量、舍入及后续可见的写入。若整段有串行依赖，仍可对独立的读取、比较或预处理区域单独分析。需要运行时检查时，在前提中写清守卫和对应回退。

## 检索与生成前交接

阶段 4 用 `inspect` 读取整函数语义查询、已核对区域契约和实际指令形式。可用 CFG 时，首次检查自动检索可证明的区域。按需补充 Go 声明与源代码区域检索词。整函数检索按参数和返回类型归一常见签名形式，整函数适用性仍依据语义契约。补齐契约后用 `reuse` 引用前份 `inspect` 摘要。源码、CFG、构建上下文和事实分析实现一致时复用基本块事实，更新受查询词、目标 ISA 或语义记录变化影响的匹配。结构化结果的 `control_flow_review` 提示边界证据是否齐备。

按[资源术语](../source-migration-scan/references/plan9-corpus-integration.md#资源术语)和[候选判定表](kunpeng-920b-performance.md#阶段-4逐函数建立候选)逐层核对。整函数模板比较参数、结果、状态、副作用和边界。代码块模板比较输入输出、活跃值、flags、访存上界和所有出口。amd64 指令映射核对源操作数、父规则和前置条件。已有 arm64 函数直接检查区域语义与 ISA。检索命中、契约成立和实际应用分别登记。每个候选由已采用的较高层资源拥有对应源行，较低层的重叠查找结果关联拥有者并记作已覆盖。近似命中和待核对前提保留在检查结果及候选计划。

正式 `inspect` 的可执行指令映射按物理源行登记。同一行的分号分隔指令或宏展开包含多条指令时，该行的指令检索仅作参考，改用完整区域契约或模型补写。`increment-u32` 还须依据与源码摘要一致的完整函数 CFG 核对指令顺序。遇到前缀如 `LOCK`，或 CFG 缺失及存在缺口时，只保留本规则的语料参考。批量语料扫描仍按扩展后的指令分别统计。

用 `plan9_replay.py --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" regions --inspection "$INSPECTION"` 查看本轮生成队列。接续旧迁移时，把依赖报告或历史审阅中仅写在文字里的 SVE 方向补入对应的 `regions[].sve`，重新 `inspect`，用输出的区域 ID 核对原报告中的每个方向。将 `automatic_regions.stage4_handoff` 和人工核对的区域一起纳入[向量候选对账](plan9-replay-and-delivery.md#向量候选对账)。针对整函数回退后仍可独立替换的区域，保留原 `function_id`、`region_id`、源行或 CFG 块及目标 ISA。分别标明已证明的局部语义和待核对的宿主边界。

把 `inspect` 结果及语义文件摘要交给 `plan`。定位检索资源尚未覆盖的源码范围，在 `model_gaps` 记录。按候选分工将这些语义落实到 Go 或 arm64 汇编，保留所有可达路径、状态更新和退出语义。协同方案明确状态的所有者、汇编安全退出点、提交的输入和输出进度、Go 续跑入口及内部 ABI。证据用同代 `resource_use` 对应到实际 Go 或汇编位置。跨 TEXT 的独立诊断可以用 `plan9_blocks.py match --follow-direct`，对已核对的函数重复传入 `--regions`。按函数与区域 ID 汇总区域匹配数及可复用区域数，重叠的优化方案仍沿用同一区域 ID。

对已匹配的首差扫描、索引查表、反向双字节查找、有符号 int32 最大值或可打印 ASCII 校验，用 `candidate` 生成独立的 Linux/arm64 辅助函数。传入已确认的目标特性、锁定的 Go、已核对的区域和实际项目汇编参数。以下示例使用普通 `auto`；4.2.2 专项已明确指定 WORD 时，将选项改为 `--encoding word` 并传入[对应委托](plan9-template-library.md#专项直接生成-word)。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_blocks.py" candidate \
  --phase 4 --cfg "$WORK_DIR/asm_graph/cfg.json" --source-function "$CFG_FUNCTION_ID" \
  --regions "$REGION_RECORD" --region "$REGION_ID" --template-id "$TEMPLATE_ID" \
  --feature sve --encoding auto \
  --package "$PACKAGE" --function "$HELPER" --go "$PROJECT_GO" --go-version "$PROJECT_GO_VERSION" \
  --build-cwd "$PACKAGE_DIR" --scope "$WORD_SCOPE" --decisions "$DECISIONS" \
  --encoder "$ENCODER" --resource-plan "$RESOURCE_PLAN" --output "$WORK_DIR/build/$CANDIDATE_ID"
```

独立验证自动局部命中时，将上面的 `--regions` 和 `--resource-plan` 换成 `--auto-region --project-root "$PROJECT_ROOT"`，并使用 `analyze` 报告中的区域 ID。该入口每次从当前 CFG 重算证明，产物放在工作目录的独立验证包。正式候选仍使用已核对的宿主区域与资源计划。

辅助函数的第一个参数 `enabled` 用来切换对照，启用时还检查 Linux HWCAP。首差函数比较两个切片的公共范围，返回首差位置或公共范围长度。查表函数执行 `dst[i] = table[indices[i]]`，接入时证明索引都有效，scratch 足够且与输入分离，原宿主按顺序消费结果。仅接入适用的 Linux/arm64 构建和实际可证明的范围。其他契约可用 `compose` 自行接入。阶段 5 先确认两条路径均执行并通过同一组差分，再比较含分派及回退成本的实际入口。
