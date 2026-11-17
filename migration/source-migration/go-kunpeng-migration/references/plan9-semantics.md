# 普通 Plan 9 基本块事实与语义检索

阶段 4 完成 DevKit 扫描后，按迁移范围分析普通 Plan 9 函数。阶段 2 的 CFG 提供源码控制流。本节补充数据依赖、可观察行为和模板核对依据，先形成记录，再生成候选。

## 从 TEXT 入口确定静态可达范围

```bash
python3 -B "$SKILL_DIR/scripts/plan9_blocks.py" scope \
  --cfg "$WORK_DIR/asm_graph/cfg.json" --function "$CFG_FUNCTION_ID"
```

先核对 `reachable_blocks` 和 `loop_hints`。沿局部标签覆盖入口跳转后的主循环、尾部及各出口，优先选取可独立验证的完整操作。循环提示只基于已解析的局部边；还要核对其他进入路径、共享尾块和未解析边。由同一 TEXT 内已有证据的区域开始匹配。范围内存在跨 TEXT 的直接调用或跳转时，再加 `--follow-direct` 寻找目标，逐个分析目标 TEXT。符号按当前 CFG 选入的文件、架构和可确认的作用域及 ABI 解析。调用保留继续执行的边，跳转保留原种类；间接、外部或不唯一的目标留在缺口记录中。

## 发现可单独改写的区域

从每个纳入范围的 TEXT 入口扫描可达循环，保存发现结果，按需加 `--follow-direct`：

```bash
python3 -B "$SKILL_DIR/scripts/plan9_blocks.py" discover \
  --cfg "$WORK_DIR/asm_graph/cfg.json" --function "$CFG_FUNCTION_ID" > "$REGION_PROPOSALS"
```

目前从 amd64 汇编识别有界首差扫描，以及索引查表、预处理和写出。输出提供候选块、源码行、指令证据和待核对条件。按路径检查查表结果是否能独立算出，区分准备代码与必须按顺序更新的输出状态。首差扫描要验证读范围、精确失配位置、全等返回值与尾部。为每个线索记录确认的区域或具体的待核实与排除原因。扫描结果只供复核。没有线索时继续用完整函数、调用方和热点证据划分区域。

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

未知形式、未解析转移及可能受影响的依赖由模型对照完整函数核对，保留未解项。CFG 缺失、摘要不符或提取器不可用时，可按当前源码完成语义和资源核对，登记缺口并用实际文件与行号定位。

## 保存函数与区域契约

在同一目录写入 `<function_key>.json`，重复提取事实时保留模型核对记录。缺少可用 CFG 时按实际源文件、架构和符号为记录命名，`facts` 记为 `null`，并说明原因。每份记录至少包含：

| 字段 | 内容 |
| --- | --- |
| `schema_version`、`function_id`、`source` | 版本 `1`，函数身份和源码相对路径 `source.file`、`source.sha256`、`source.goarch`、有效构建配置或未知项。结构化匹配按 CFG 核对这三项源码身份 |
| `facts` | 本轮事实文件路径，或 `null` 并在 `unresolved` 解释缺口 |
| `contract` | 语义检索词，Go 签名，参数和结果，边界、别名和可观察副作用，支撑结论的块号与行号 |
| `regions` | 区域 ID、入口和各出口、源码行及组成块、语义检索词、输入输出和活跃值（含 flags）、跨迭代依赖、访存范围和别名、尾部与可观察状态，附源码或调用点依据。 |
| `regions[].blocks` | 本区域对应的 CFG 块 ID 数组。块内切分同时记录行范围 |
| `regions[].reuse` | `eligible` 表示静态核对确认有可独立替换的契约，与现有库是否命中无关；`ineligible` 表示有具体排除依据；`pending` 表示区域边界或契约尚待核实 |
| `regions[].semantic_facts` | 已核对的结构化事实。键与[现有块索引](../assets/plan9-arm64/blocks/index.json)的 `region_match.required` 一致，每项为 `{"value": 值, "evidence": "源码行、CFG 块或调用点依据"}`。例如 `operation` 为 `xor`，`alias` 为 `exact-or-disjoint`。未证明的值省略并在 `unresolved` 记录 |
| `unresolved` | 未知项、涉及的块或行、对候选的影响 |

区域可在基本块内部按指令划分。按数据依赖和副作用确定边界，明确所有进入和离开路径及边界处需要保留的状态。合流点、循环和隐式状态以完整函数为上下文核对。

判断可批处理范围时，记录元素宽度和可独立处理的工作量，说明依赖是可结合归约、必须保持顺序的递推，还是可以分离的状态更新。检查改写是否改变错误、提前退出、已消费数量、舍入及后续可见的写入。若整段有串行依赖，仍可对独立的读取、比较或预处理区域单独分析。需要运行时检查时，在前提中写清守卫和对应回退。

## 检索与生成前交接

1. **整函数模板**。用 `contract` 的语义检索词调用 `plan9_templates.py search`，核对签名、结果、状态、副作用与边界。实际 Go 版本、ABI、ISA 和 VL 有证据时作为筛选条件。结构示例或签名相似的条目仅供参考。
2. **区域候选和指令映射**。对未被整函数覆盖或可独立优化的区域，从 `regions` 取语义和契约，按[候选判定表](kunpeng-920b-performance.md#阶段-4逐函数建立候选)核对各条路线。用 `plan9_blocks.py match` 同时检索同一契约的标量、NEON 和 SVE 实现，继续核对各实现的输入输出、活跃寄存器、flags、读写上界和所有出口。暂缺 CFG 或新契约时可沿用 `search --kind block` 召回并人工核对。按实际源指令形式、操作数宽度和 `corpus_ids` 核对条件化映射。整函数或区域已覆盖的形式可登记覆盖来源与核对依据，其余形式逐项查询。
3. **先落盘，再补写**。把上述实际检索结果、未命中或不适用原因及语义文件路径写入 `reports/source_changes.txt`，关联 `candidate_id`、`revision` 及区域 ID 或源行。模型只在已记录的缺口上补写，说明补写逻辑、适用条件和验证用例。生成后对照生成清单及实际源码追加使用的模板、片段、映射和补写位置，附仅参考、失配或未采用的原因。阶段 6 按函数汇总，候选归档及阶段 5 验证沿用现有流程。

检索工具的输出是候选。近似命中和条件待核对按其实际状态登记。查询参数取自当前函数及区域的语义记录，以及实际指令形式。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_templates.py" search "$FUNCTION_QUERY" --phase 4 --route plan9
python3 -B "$SKILL_DIR/scripts/plan9_blocks.py" match \
  --cfg "$WORK_DIR/asm_graph/cfg.json" --function "$CFG_FUNCTION_ID" \
  --regions "$REGION_RECORD" --go-version "$PROJECT_GO_VERSION"
python3 -B "$SKILL_DIR/source-migration-scan/scripts/query_plan9_mapping.py" --query "$SOURCE_INSTRUCTION"
```

匹配跨 TEXT 范围时加 `--follow-direct`，对已核对的函数重复提供 `--regions`。目标机特性已确认时传入完整 `--features` 集合；省略时保留待验证的相关实现。语义已匹配且目标能力待核实时仍保留候选供后续探测。记录 `matched_regions/reusable_regions` 及待核实、范围外、尚无区域记录的函数。分母只计已确认可独立替换的可达区域，分子每区域有任一语义契约匹配计一次。合并多个入口的统计时按函数和区域 ID 去重，重叠方案沿用同一区域下的不同候选。

对已匹配的有界 byte 首差扫描或 uint32 索引查表，用 `candidate` 生成独立的 Linux/arm64 辅助函数。传入已确认的目标特性、锁定的 Go、已核对的区域和实际项目汇编参数。需要 WORD 时沿用阶段 3 的授权和编码器：

```bash
python3 -B "$SKILL_DIR/scripts/plan9_blocks.py" candidate \
  --phase 4 --cfg "$WORK_DIR/asm_graph/cfg.json" --source-function "$CFG_FUNCTION_ID" \
  --regions "$REGION_RECORD" --region "$REGION_ID" --feature sve \
  --package "$PACKAGE" --function "$HELPER" --go "$PROJECT_GO" --go-version "$PROJECT_GO_VERSION" \
  --build-cwd "$PACKAGE_DIR" --scope "$WORD_SCOPE" --decisions "$DECISIONS" \
  --encoder "$ENCODER" --output "$WORK_DIR/build/$CANDIDATE_ID"
```

辅助函数的第一个参数 `enabled` 用来切换对照，启用时还检查 Linux HWCAP。首差函数比较两个切片的公共范围，返回首差位置或公共范围长度。查表函数执行 `dst[i] = table[indices[i]]`，接入时证明索引都有效，scratch 足够且与输入分离，原宿主按顺序消费结果。仅接入适用的 Linux/arm64 构建和实际可证明的范围。其他契约可用 `compose` 自行接入。阶段 5 先确认两条路径均执行并通过同一组差分，再比较含分派及回退成本的实际入口。

`SOURCE_INSTRUCTION` 为一条源 Plan 9 指令或完整助记符。按说明和条件搜线索时，用映射查询器的 `--text`。适配时按[模板库](plan9-template-library.md)、[块库](plan9-block-library.md)和[候选记录与映射](../source-migration-scan/references/plan9-corpus-integration.md)核对项目 Go 版本、目标特性和每条映射适用的源操作数形式。
