# 普通 Plan 9 模板检索、实例化与验证

阶段 2 可只读检索索引；阶段 4 完成扫描与阶段 3 确认后才探测/生成；阶段 5 验证并根据性能返回阶段 4。模板库仅处理普通 Plan 9，Native（包括 `asm2arm_tool` 生成的 `.s`）不得进入此工具。复杂函数和未命中功能仍由模型分析迁移，下面工具的机械处理边界不限制整个 Skill 的迁移范围。

## 资源与检索

- [语义索引](../assets/plan9-arm64/index.json)：签名、语义、关键词、Go 范围/发行方、ABI、ISA、VL、前置条件、寄存器及验证摘要。
- 内置索引的 `files` 指向 `.s.tmpl` 和 `.go.tmpl`，用于生成汇编和 Go 接口。`{{PACKAGE}}` 和 `{{FUNCTION}}` 用于命名。实例化后按目标项目签名和调用契约接入。
- [检索/生成工具](../scripts/plan9_templates.py)：Python 3 标准库实现；`search` 不生成文件，`validate` 只检查库结构，`probe` 核实实际工具链，`instantiate` 生成候选包及来源清单。
- 初始功能覆盖字节相等/比较/查找/计数、AND/OR/XOR、位计数、32/64 位字节序、整数归约、浮点点积；结构示例覆盖 ABI0、非叶 Go 调用、符号/重定位、常量与尾部。每个功能仅提供实际有价值的变体，未提供的变体由模型补充。

### 补充的整函数语义

| 搜索关键词 | 精确匹配时核对 |
| --- | --- |
| `bytes-ascii-lower`、`bytes-index-any2`、`bytes-common-prefix` | 仅转换 ASCII A–Z，核对原地写入和重叠约定。双目标搜索返回首个匹配，未命中返回 -1。公共前缀以较短输入为边界。 |
| `bytes-internet-sum`、`bytes-hamming` | 网络序反码和返回取反前的值，奇数长度尾字节位于高半。Hamming 统计不同的位数，以较短输入为边界。 |
| `bits-trailing-zero64`、`bits-highest-set-index64` | 尾零个数与最高置位索引是不同输出。两个模板均约定输入为零时返回 64。 |
| `vector-dot-u8`、`vector-dot-f64`、`vector-distance-squared-f64` | 无符号点积以模 2^64 累加，不能替换饱和或混合符号累加。float64 模板按下标顺序计算，保留每步舍入和 NaN 分类。平方距离只包含平方和。 |

有 `corpus_ids` 的条目会把关联规则带入生成清单。阶段 4 核对源形式和前提后，按命中与实际应用情况写入迁移报告。阶段 5 重新验证当前项目的接口、边界和性能。

检索按语义、输入输出契约及实际工具链/ISA/ABI 条件筛选。查询结果是候选；签名过滤允许传入项目声明或去掉函数名的签名片段，完整声明的函数名由工具归一化。采用前按[函数契约核对](plan9-semantics.md#保存函数与区域契约)确认 nil、重叠、边界、数值及调用约定。精确命中后只读取相关模板与知识卡；近似命中可参考，未命中继续模型分析，不转为纯 Go 默认路线。命中实现进入候选集合，命中标量模板不结束函数级算法与向量化评估；按 [候选覆盖与选型](kunpeng-920b-performance.md#普通-plan-9-的候选覆盖与选型) 继续生成和测量可行路线。

示例中的 `SKILL_DIR` 是本主 Skill 根目录，`PROJECT_GO_VERSION` 来自原项目工具链。只读搜索可用于阶段 2；可用特性重复传 `--feature`，不要把目标名称当成实际检测结果：

```bash
python3 "$SKILL_DIR/scripts/plan9_templates.py" search bytes-equal \
  --phase 2 --route plan9 --go-version "$PROJECT_GO_VERSION" \
  --abi ABI0 --feature asimd --feature sve
python3 "$SKILL_DIR/scripts/plan9_templates.py" validate
```

模板 `min_go` 表示预期兼容边界，历史证据仅覆盖所记录环境。未传工具链/特性过滤或没有该环境证据时，不得将返回条目当作已适用。`--toolchain-flavor` 可筛选发行方；上游模板不等于已在厂商工具链验证。输入/输出适配仍保留项目原有 amd64 实现和命名。

## 未命中整函数模板

阶段 4 通过 [映射语料接入说明](../source-migration-scan/references/plan9-corpus-integration.md) 检索源操作及其成立条件，再按 [可执行指令规则与代码块模板](plan9-block-library.md) 组合完整候选。块通过 `corpus_ids` 关联原语料，参数绑定、活跃值、flags、内存访问和分支出口由模型按完整函数核对。整函数和组合候选共用编码入口与核验流程，支持普通 `auto` 选码及 4.2.2 专项指定 WORD。未覆盖形式继续由模型实现并验证。

## 阶段 3 授权接口

阶段 2 的静态登记用于说明 WORD 的潜在需求与证据缺口。阶段 3 确认普通 Plan 9 迁移范围和条件授权，包括项目实际汇编器确认缺少所需指令支持时，是否允许在精确作用范围内使用可靠编码器生成 WORD。主编排将真实用户决定写入 `user_decisions.txt`，并按下例以 `reports/plan9_decisions.json` 提供机器可读授权。

```json
{
  "stage": 3,
  "word": {
    "allowed": true,
    "scopes": ["example/module:byte-kernels"]
  }
}
```

只有真实的直接允许或阶段 3 记录的自动选择委托覆盖 WORD 时，才能写 `allowed: true`。`scopes` 使用精确的模块/函数组，明确拒绝优先。后续发现的新函数组如属于已委托范围，且项目实际汇编器确认缺少所需指令支持，主编排可自动选择 WORD；先在 `user_decisions.txt` 记录问题、选项、选择与理由、`agent_auto`、委托依据与实际发生阶段，再补入精确 scope。`stage: 3` 指授权来源。原记录关联编码器来源/固定版本、触发条件和执行验证结果。证据或授权不足时按 [无人值守规则](../SKILL.md#35-无人值守执行) 处理，保留可行非 WORD 路线或记录缺口。生成器校验文件契约，主编排核对真实授权及约束。

### 专项直接生成 WORD

阶段 3 已委托 4.2.2 的 SVE 专项时，主编排按真实委托把精确函数组写入同一份 `reports/plan9_decisions.json`。续跑旧工作目录时，从已有的 `user_decisions.txt` 核对并补录已委托的范围。只找到普通 WORD 授权时，沿用普通流程。以下记录委托了一个函数组。

```json
{"stage": 3, "simd_sve": {"scopes": ["example/module:byte-kernels"]}}
```

专项明确指定 WORD 时，使用下方实例化示例，把 `--encoding auto` 改为 `--encoding word`，并传入相同的 `--scope`、`--decisions`、`--feature sve`、编码器和项目 Go 构建参数。整函数、代码块和区域候选共用这个选择。无需再次询问或试探原生助记符，即使该 Go 汇编器能汇编这些指令也直接生成 WORD。若现有 `word` 记录明确禁用或限定了可用范围，该限制优先。仅有普通 WORD 条件授权的函数组仍走原生探测流程。

生成器核验实际编码和最终 Go 汇编输出，清单的 `encoding.selection` 记录 `simd-sve-migration`，`word_authorization` 保留委托范围和决定文件摘要。记录及重放使用同一选择。目标硬件能力、运行时分派、差分和真实入口验证按原流程执行。

## 实例化与 SVE 编码

为迁移函数调用 `instantiate` 前，按[生成前检查](plan9-replay-and-delivery.md#阶段-4-的检索与生成检查)封存资源计划，并将源函数、候选代次及三类资源的拟用和核对结果写入 `source_changes.txt`。调用后追加实际应用和结果，生成失败时保存诊断及已有产物。[候选记录要求](../source-migration-scan/references/plan9-corpus-integration.md#阶段-4--5--6-的记录)

非 SVE 示例：

```bash
python3 "$SKILL_DIR/scripts/plan9_templates.py" instantiate words-reverse64-neon \
  --phase 4 --route plan9 --package migrationprobe --function Reverse64 \
  --go "$PROJECT_GO" --go-version "$PROJECT_GO_VERSION" --feature asimd \
  --resource-plan "$RESOURCE_PLAN" --output "$WORK_DIR/build/reverse64-candidate"
```

具体 ID 以索引搜索结果为准。内置模板实例化会输出 `_arm64.go`、`_arm64.s` 和生成清单。目标文件已存在时拒绝覆盖。先在独立目录验证，之后按项目声明与文件组织接入。

SVE 模板通过 `// SVE: <GNU/LLVM 指令>` 保留统一输入。阶段 4/5 默认使用 `--encoding auto`，传入项目锁定的 Go 可执行文件及该包实际的汇编参数。生成器在项目外用同一工具链探测模板所需的 SVE 指令和操作数形式。Go 版本、发行方与项目已用的实验开关决定候选范围，最终以实际探测结果为准。[版本能力](go-version-capabilities.md)

```bash
python3 "$SKILL_DIR/scripts/plan9_templates.py" instantiate bytes-equal-sve \
  --phase 4 --route plan9 --package migrationprobe --function EqualSVE \
  --go "$PROJECT_GO" --go-version "$PROJECT_GO_VERSION" --feature sve --encoding auto \
  --build-cwd "$PACKAGE_DIR" --resource-plan "$RESOURCE_PLAN" \
  --scope 'example/module:byte-kernels' \
  --decisions "$WORK_DIR/reports/plan9_decisions.json" \
  --encoder "$ENCODER" --encoder-kind clang \
  --cache-dir "$WORK_DIR/build/plan9-encoding-cache" \
  --output "$WORK_DIR/build/equal-sve-candidate"
```

从项目的实际 arm64 构建环境运行，保留已有的 `GOEXPERIMENT` 和 `GOARM64`。逐个用 `--asmflag=ARG` 传入目标包实际生效的汇编参数，包括 `GOFLAGS -asmflags` 中命中该包的规则，以及模板会用到的构建系统生成宏和头文件目录。比如 `-I include` 应传 `--asmflag=-I --asmflag=include`。`--build-cwd` 是汇编器的工作目录，通常为包目录，默认是当前目录。依赖 `-toolexec` 改写工具调用的构建需要按项目流程单独核验。单独探测已有的 Plan 9 样例可使用 `probe --go "$PROJECT_GO" --sample "$WORK_DIR/build/sve-capability.s" --phase 4`，并传入同样的目录和汇编参数。

`auto` 尝试已适配的 `go-simd` 和 `go-openeuler` 方言，或通过 `--sve-dialect` 指定项目使用的方言。工具先汇编不带 SVE 指令的对照，再按候选的实际指令与操作数探测。原生输出要求按源行核对全部 SVE 机器码。内置整函数模板的固定形式使用已保存的参考编码。参数化代码块的新寄存器绑定使用可信编码器生成独立参考。生成清单的 `encoding.probe` 保存候选摘要、所需形式、对照结果、每个方言的结论和实际 Go 汇编上下文。 [代码块生成](plan9-block-library.md#复用-auto-和项目工具链)

| 探测结果 | `auto` 行为 |
|---|---|
| 原生候选通过汇编与编码核验 | 输出 Plan 9 助记符 |
| 每个适用方言均实际拒绝至少一个已核对的必需 SVE 形式 | 核对直接或委托派生的阶段 3 授权及精确 scope，覆盖时生成 WORD，否则返回 `word_not_authorized` |
| 方言或指令映射不完整，配置错误或工具故障 | 返回诊断，先解决该问题 |

首次 `auto` 返回 `word_not_authorized` 时，保留返回的 `probe` 及实际参数。探测确认缺少支持且阶段 3 的已有委托覆盖该函数组时，登记 `agent_auto`、委托依据和精确 scope，再使用同一工具链及参数继续，无需回到阶段 3。

缺少某个形式的方言映射时，探针仍可试编该方言中已核对的必需形式。只有诊断明确指向被拒绝的已核对形式，才能证明该方言无法汇编完整候选。已核对部分通过但仍缺映射时，记录 `incomplete` 并补齐映射。

`--encoding native` 只生成通过探测的原生助记符。普通流程首次选型使用 `auto`。没有匹配的 4.2.2 专项委托时，显式 `--encoding word` 同样运行候选探针，确认同一工具链缺少所需指令支持并核对精确 scope 后才编码。若原生核验通过则返回 `word_unnecessary`。生成器写出 SVE 候选之前，用同一上下文汇编最终内容。非 SVE 模板无需进行 SVE 探测。

`ENCODER` 为阶段 3 直接选定或后续依据统一委托自动选定、记录并准备好的固定工具路径。若使用 LLVM MC，将 `--encoder-kind` 改为 `llvm-mc`。清单记录编码方式、输入输出摘要及实际执行过的探测。WORD 编码器生成真实 ELF 指令，工具检查重定位与指令长度后写入带原指令注释的 WORD。

自动编码只接受能够核验的 SVE 数据/谓词指令。栈修改、调用、控制流、外部符号和不认识的形式交模型用适当的 Plan 9 结构或其他经核验方式处理；不能借 WORD 隐藏这些信息，也不能因此拒绝迁移整个复杂函数。不能把 Clang 编译的整个 C 函数直接当成 Go ABI 函数。

## 复杂函数与接入

结构示例是可运行示范，实际参数区、帧、符号和 GC 信息必须按目标函数重新核对。Go 函数调用遵循工具链 ABI0 适配；外部 C/其他 ABI 不能因为符号可链接就当作 Go 函数调用，保留并验证其项目原有调用桥接和 runtime 约束。普通函数的复杂度不限，模型负责拆解、组合及完整语义验证。

SVE 入口必须由项目实际 CPU/OS 特性分派保护，基础实现保持可用。使用 SVE VLA 步长和尾部谓词时也验证各边界，不能越界读取无效页。严格浮点模板不允许自动替换为重新排序/FMA 版本。

## 验证、缓存与沉淀

- `validate` 校验索引和资产。使用项目原有 Go 工具链编译和执行 `go vet -asmdecl`。用目标项目的已有测试或按接口契约补充的差分与边界测试核对行为，复杂结构补充调用/runtime 用例，最后在目标机运行和测量。[功能验证契约](kunpeng-920b-performance.md#普通-plan-9-验证契约)、[候选覆盖与选型](kunpeng-920b-performance.md#普通-plan-9-的候选覆盖与选型) 和 [完成条件](kunpeng-920b-performance.md#普通-plan-9-的完成条件) 共同决定验收，生成或编译成功不代替候选比较。
- 普通 Plan 9 可用支持 SVE 的 LLVM/GNU 反汇编器核对最终二进制；旧版 Go 反汇编器不认识 SVE 不等于编码错误。该检查不适用于 Native 生成物。
- 缓存基于输入和工具身份，缓存命中不省略当前项目接口核对、受影响的功能验证和目标机性能测量。
- 模板记录以 `validation.source_sha256` 绑定已验证源码，`validation_history` 保留旧来源证据；修改实现后不能沿用旧源码的通过状态。`performance_review.evidence_id` 关联项目外的历史报告。实验参数、样本和性能结论归档到报告，模板索引保留用途、证据标识和绑定的源码版本。模板记录明确区分候选、已完成的功能验证和目标性能证据；模拟器/上游工具链结果不宣称厂商工具链或 920B 性能通过。
- 本次迁移生成的包始终从候选状态开始；历史模板证据仅供筛选。新增或修改模板要保存来源/许可证、输入约束、源码摘要及验证条件，禁止仅凭搜索命中提升状态。
- 迁移耗时、缓存与模板命中结果写入现有 `fix_history.txt` / `source_changes.txt`，阶段 6 一并汇总。

依据：[LLVM MC](https://llvm.org/docs/CommandGuide/llvm-mc.html)、[Go 汇编说明](https://go.dev/doc/asm)。
