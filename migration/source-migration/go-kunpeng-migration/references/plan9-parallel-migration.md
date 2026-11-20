# 普通 Plan 9 批量并行转换

函数较多或预计转换耗时较长时，先评估任务划分。独立任务可并行分析和转换，主编排负责公共改动、集成及前台串行验证。少量函数、强耦合或拆分成本高时保持串行，不设固定函数数或并行度。仅用于普通 Plan 9；Native 按项目构建规则走专用生成流程。

## 规划与依赖

阶段 2 根据实测目标和源 CFG 分别登记可达函数、完整循环、循环内的向量机会及其包含关系，用可见调用、状态依赖和共享资源划分任务。阶段 4 完成 DevKit 扫描后，按同一登记表细化依赖并执行各层候选。

分组同时核对调用关系和改动影响：Go 声明与 ABI、结构字段布局、共享状态及不变量、宏与常量表、全局符号、分派入口、构建约束和生成配置。不同函数名或不同文件不等于独立。

- 无依赖且写入范围分离的任务放入同一批次。只读共享且合同不变的表或辅助函数本身不阻止并行。
- 递归组先共同核对组内 ABI、共享状态和写入范围，再分别分析与匹配资源。只有已固定合同、可独立生成且写入范围分离的任务可安排在同一批次。涉及共同改写的函数合组，真正的前置任务按先后排程。集成后验证跨函数调用及状态交接。
- 同一汇编文件中的独立函数可分别生成函数级差异，由主编排合并；不可让多个任务同时写同一候选文件。公共 Go 声明、分派、常量表与构建文件由一个明确负责人处理，其他任务只提交所需改动。
- 在既有 `source_changes.txt` 登记批次、`task_id`、函数范围、依赖及其合同、可写文件/符号、公共改动负责人、集成基点与预计工作量。估计用于排程，不承诺固定加速倍数。并行度受宿主可用 agent、资源限制和独立任务数约束；没有子 agent 时按同一计划串行完成。

### 阶段 2 的任务交接

主项目存在普通 Plan 9 迁移或优化候选时，在 `$WORK_DIR/asm_graph/` 写 `task-hints.json`，再执行静态交接。用有效构建条件下的 Go 声明、分派和调用者核对 CFG 的直接转移，识别共享读写状态、字段布局与接口。函数身份采用 CFG 中的完整 `id`；未出图的函数以源码位置确定独立 ID。

| `task-hints.json` 字段 | 内容 |
| --- | --- |
| `build_context` | `{goos, goarches, tags, evidence}`。`goarches`、`tags` 为数组，`evidence` 记录选入依据、预处理条件和未知项 |
| `source_routes` | [逐文件来源清单](migration-workspace.md#按来源准备-devkit-扫描)的路径和摘要 |
| `groups` | 可选数组，每项为 `{id, functions, reason}`，其中 `functions` 为函数 ID 数组 |
| `dependencies` | 可选数组，每项为 `{id, from, to, kind, evidence}`。`from` 是使用方，`to` 是提供方。`kind` 为 `stable`（固定合同或只读资源）、`requires`（先完成提供方）、`together`（同一组改写）或 `unknown`。未知或固定的外部提供方可填 `null`。已核对的调用可填 `edge_kind: call`，已确认的尾调用填 `edge_kind: tail_call`，`evidence` 指向调用者和目标依据 |
| `manual_functions` | CFG 缺失或只解析部分函数时，补入 `{id, file, symbol, goarch, evidence}`。文件为原项目相对路径，`evidence` 包含声明或 `TEXT` 位置 |
| `unreachable_texts` | 可选。只有依据当前配置证明某个 `TEXT` 不可达时才填 `{function, kind, reason, sources: [{file, line}]}`。`kind` 取 `build_constraint`（构建配置排除）或 `closed_dispatch`（当前支持独立汇编文件中没有调用或取址引用的文件私有 `name<>(SB)`）。`sources` 锚定原项目内相关构建条件、入口、分派表等源码，至少引用目标文件的有效约束行、文件名排除时的首行或私有声明行。工具核对源 `GOARCH`、`GOOS`、有效标签与源码摘要。通用符号、含宏的文件和无法判定的标签组合继续排程。 |
| `sve_regions` | 每条已发现的 SVE 方向登记为 `{function_id, region_id, source_lines, evidence}`。`source_lines` 填同一源函数内的指令行号数组，`evidence` 说明这些指令的数据流如何支持本次试验。跨阶段沿用同一 ID。工具从可达 CFG 指令自动补入向量索引读取，覆盖未配对写出的准备批次和尾部；已有登记按源行去重。带掩码的向量索引写入可作为外层循环的可见副作用，索引范围、掩码和写入顺序仍需根据实际入口核对。 |
| `cfg_gap` | 缺少 CFG 时记录原因 |

```bash
python3 -B "$SKILL_DIR/scripts/plan9_tasks.py" --work-dir "$WORK_DIR" handoff \
  --project-root "$ORIGINAL_PROJECT_ROOT" --cfg asm_graph/cfg.json \
  --hints asm_graph/task-hints.json --output asm_graph/task-handoff.json
```

没有本轮可用 CFG 时可暂存手工函数及来源。激活和签收前须为每个可达普通 Plan 9 TEXT 恢复带有真实入口、基本块和指令的原图。工具从锁定源码逐个核对 TEXT，并核对正式提取器产出的图。范围排除须有可验证依据。交接文件绑定 CFG 和源文件摘要，包含可达块／指令数量及待核对的直接转移和解析诊断。有函数内回环的条目附 `loop_hints` 和 `cycle_components`。以命令返回的路径和摘要交给阶段 4。阶段 2 无需调用构建系统或探测。

交接的 `recursion_groups` 按已知同架构调用计算强连通分量，包含自递归。每组保存 `functions` 和组内 `dependencies` ID。明确核对过的尾调用同样参与分组。未解析调用以依赖 ID 列入 `unresolved_calls`，回查目标和原因。跨 `TEXT` 的普通跳转按原边登记，是否属于尾调用由后续证据确认。函数内回边和区域按[语义分析](plan9-semantics.md)处理。

### 阶段 4 的任务计划

在 DevKit 扫描成功后写 `$WORK_DIR/asm_graph/task-plan-input.json`。引用使用工作目录相对 `path` 和内容 `sha256`。阶段 3 直接登记所有可达 `TEXT`。从有效构建配置中的 Go 入口、公开接口及所有可行 ISA 分派出发，沿直接调用、跨函数跳转、函数表与回调追到辅助函数。链接或单次测试未出现某符号不足以排除其他合法入口。间接目标或证明不全的函数继续排程并记待查。函数内基本块可达性只用于分析该函数的实现。即使串行转换也保留计划。

| 计划输入字段 | 内容 |
| --- | --- |
| `schema_version`、`base_commit` | 版本 `2` 及工作副本的完整 `MIGRATION_BASE_REV` |
| `full_assembly` | 新任务默认 `false`，为全部可达源 `TEXT` 排任务，可在同一候选配合调整 Go 源码。用户明确要求源语义完整落实到 ARM64 汇编时显式设为 `true`。修订沿用现有计划的设定和适用范围。 |
| `handoff` | 本轮 `task-handoff.json` 的路径和摘要 |
| `scan` | 阶段 4 扫描命令返回的 `scan` 引用。记录实际扫描输入树、逐文件来源、参数、工具身份和成功日志及报告 |
| `performance_scope` | 新任务计划填阶段 3 冻结的[负载和验收条件](plan9-replay-and-delivery.md#性能选型策略与默认入口)引用，供基线和候选比较复用。历史归档沿用原字段。 |
| `baseline` | 有 `performance_scope` 时必填。[阶段 4 基线归档](../source-migration-scan/SKILL.md#405-基线采样与归档)返回的引用，关联同一迁移基线和扫描回执。原版不可实测时使用含具体原因的回执。 |
| `build_context` | `{go, goos, goarches, tags, evidence}`。`go` 沿用阶段 1 已锁定并在阶段 3 复核的绝对路径；本机缺少可用 Go 时使用阶段 3 经确认准备并锁定的路径，`evidence` 关联实际 Go/汇编参数。目标 ISA 清单 `features` 使用硬件能力名（如 `asimd`、`sve`）。某项尚未查明时可列入 `unknown_features`，例如已确认 ASIMD 且未查明 SVE 时分别填 `["asimd"]` 和 `["sve"]`。可选的 `env` 固定影响 ARM64 文件选取的 `CGO_ENABLED`、`GOARM64`、`GOEXPERIMENT`、`GOFLAGS`，以便在准备和复核交付树时还原构建条件 |
| `tasks` | 每项含 `id`、`functions`、`write_paths`，可填 `depends_on`（前置任务 ID 数组）和 `serial_reason`。公共修改可分配给只含路径的独立任务。路径为项目相对文件，每个文件只有一个编辑者。Go 包装、私有 ABI 声明、分派和状态改动需要一起验证时由同一任务负责。即使同文件独立函数分别设计，写入和合成由同一任务负责 |
| `tasks[].business_entries` | 按业务调用的 Go 入口组织任务。`entry` 保留对外入口名，`functions` 列出它可调用的源函数。公开类型为别名或通过嵌入提供方法时，`source_file` 指向公开 API，`file/symbol` 和 `first_entry` 指向目标架构实际编译的方法声明，可以跨包。工具用项目 Go 定位接收者、文件和行号，供调用栈核对。共享内核可服务多个入口，纯公共文件编辑任务可省略此项。 |
| `tasks[].function_semantics` | 可按源函数 ID 引用已有语义记录的工作目录路径和 SHA-256。首次自动检索即可核对整函数签名、边界和副作用，并使用已复核的区域匹配。 |
| `excluded` | 新计划自动使用 `text_scope_policy: "all_reachable"`，排程工具根据交接中的不可达证明产生 `excluded`，输入可省略此字段。完整实现模式沿用同一分母。交接登记了 SVE 的函数和从范围内可调用到的函数都须保留。配置或调用关系变化时重新核对证明并修订计划；旧计划中只有偏好或 `decision_id` 的排除项需重新排程。 |
| `dependency_reviews` | 按交接依赖 `id` 更新 `kind`、证据或缺失的目标，也可用新 ID 补充依赖。明确确认跨 `TEXT` 的跳转为尾调用时更新 `edge_kind: tail_call`。已知端点继续沿用。无从确定的跨组依赖须安排涉及任务各自串行，仍记未解 |
| `scope_review` | CFG 缺失、不完整或选入配置变化时，记录按当前源码和有效构建条件核对的范围及留下的缺口 |
| `parent_plan` | 首版填 `null` 或省略。修订时引用 `check` 返回的当前版本及摘要，以免覆盖其他修订 |

阶段 2 从源 Go 工具链选入的包及汇编文件识别直接初始化赋值，将调用、缓存名称、文件、行号和源码摘要写入交接。阶段 3 从冻结提交复算；若公开函数只读取该缓存，计划列出 `plan_initialization_and_public_cache_consumption` 及读写两处位置。此时其他任务可继续，整阶段保持待办。对于单个无参整数或布尔返回值的非向量 ABI0 叶函数，首例可指定 `first_entry.kind=initialization_cache`。先用 `plan9_public_dispatch.py` 在正常构建中执行普通客户端，分别观察候选汇编真实返回、包初始化写入、同一存储单元的读取，以及公开入口实际使用该值。只修改候选的返回值并重复干净对照，客户端输出必须随之改变。随后运行首例差分，在 `PLAN9_FIRST_ENTRY` 报告实际的 `public_reads` 和 `checked_cases`，复用同计划、树、入口的生产凭证。缺少生产者、结果已常量折叠、单元不可定位或公开结果未受影响时保留待办。向量候选仍须证明业务数据经过向量处理并通过同入口 A/B。回调注册、懒加载和更复杂的状态传播仍须独立分析。

流式入口的输入还包括此前提交的数据和对象状态。阶段 4 封存比较驱动前，先在可运行的原版上用同一客户端、输入、分块和生命周期找出真正触发目标区间的公开调用，并保留调用栈或等效执行记录。一次驱动先后调用多个公开方法时分别记账。若只在结束或刷新时触发，就登记该入口，或先取得能在原提名入口触发的输入，再冻结三路共享条件。

阶段 2 默认保留所有缺少可达性反证的 TEXT。阶段 4 如需判断未导出汇编是否无人使用，可独立运行 `plan9_private_text.py prove --work-dir WORK --project-root CLEAN_SOURCE --handoff HANDOFF --output reports/plan9-private-text/TRIAL`。此命令才会在隔离副本中检查 Go AST、汇编引用、构建标签，改名仅有的 Go 声明与 TEXT 定义，重新编译整个模块、测试及其依赖，并归档两次完整的工具符号输出。以后在相同源树的新阶段 2 中，将该回执引用以 `package_private_proof` 放入 hints；此时只读核验源树、Go、构建设置及原始符号表。阶段 3 对冻结基线再次作静态核对。未提供、条件变化、遇到间接引用或不透明构建时保留该 TEXT。早先已提名的 SVE 区域与整循环继续按原计划验证。


例如，若 `pkg.Add` 在 `add.go` 判断长度和 ISA 后调用两个内核，就在该入口的 `functions` 列出两个源 ID。若另一个业务入口也调用其中一个内核，单列该入口并复用内核的生成回执。核对入口时使用阶段 3 的实际负载名称和源码调用关系；生产文件可指向候选将新增的 ARM64 包装。旧格式输入只有一项明确入口和一个待绑定任务时可继续检索，`check` 会提示补全文件和符号。

整函数的语义审阅可在 `contract.templates[模板 ID]` 的 `matched` 记录中填 `covered_regions`，列出同一算法和边界已覆盖的局部线索 ID。工具核对源行，将覆盖的局部线索登记在整函数任务的 `satisfied_regions`。有独立代码块模板、完整循环或其已排程子块仍单独生成。已复核且有辅助函数生成支持的区域走 `candidate`。其余缺口由主控按区域专项委托；模型接收的[适用写法与边界](plan9-sve-idioms.md)及请求摘要随回执保存。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_tasks.py" --work-dir "$WORK_DIR" plan \
  --repo "$PROJECT_ROOT" --spec asm_graph/task-plan-input.json
```

`plan` 创建活动计划，按业务入口领取区域。先准备独立可写状态、差分驱动和输入，再封存实现方案。整函数和块的准确命中可直接生成；局部已命中，外层仍须独立尝试。用 `plan9_replay.py execute` 生成并归档；活动计划的 `check` 给出待接入或待测区域，`check --plan` 只读校验历史计划。

模型和生成器作业等待到进程实际退出，或由用户明确取消。执行器的 `PROGRESS_INTERVAL_SECONDS` 默认是 300 秒，每到一个间隔仍在运行时，通过父进程 stderr 刷新步骤名、累计耗时、同一进程的 PID 及 stdout/stderr 日志位置，然后继续等待。子进程的输出持续写入各自日志，命令回执在实际退出后记录结果。主控使用可持续轮询的执行会话承接 `execute` 和恢复已排定工作的 `check`，将每次进度提示转告用户，继续跟踪同一会话至完成。外层调用的等待窗口也应允许续等，300 秒仅用于进度通知。生成失败按实际启动错误、非零退出或产物核验结果处理，再按日志修复和重试。

旧工作目录若保留了用户明确限定的 WORD 白名单，从阶段 3 的已确认记录把完全相同的范围名填入 `tasks[].word_scope`；同组函数范围不同时填 `tasks[].word_scopes[function_id]`。这样即使源码符号与当时的业务单元名称不同，也能复用原决定。常规自动 WORD 无需填写范围。

计划更新以后，新的检索、封存和生成使用当前版。以前生成的候选保留原计划，任务归属、函数范围、前置依赖、可写路径及实际构建条件一致时可以交付。

工具复核基线源码、扫描证据、函数分配和写入冲突，按 `dependency_reviews` 更新递归组及未知调用，并计算 `batches`。同批任务可并行转换，各组结束后按 `prerequisites` 检查依赖。`stable` 调用边保留在递归组中，排程所需的顺序来自 `requires` 及显式前置任务。跨任务的 `together` 与成环的前置依赖按完整分量报告，主编排把每个分量合为一项任务，协调其写入范围和对外依赖后重规划。静态估算用于派发，实际并行按任务起止记录。

## 运行上下文和阶段签收

在目标机的主 OpenCode 会话中执行，`PLAN9_PARENT_SESSION_ID` 指启动器为这次迁移选择的真实会话。使用 `opencode run --session <id> --model <provider/model#variant>` 的启动器可以直接传入同一 ID。子任务继承工作目录和上下文引用。凭据由现有模型服务管理。

新建计划或显式修订计划时，工具从 [4.1 SVE 子 Skill](../simd-sve-migration/SKILL.md) 封存生成指令及其中链接的 ISA 查证、WORD 排错、NEON 差分与 P0 复跑方法摘要，在 `sve_specialist` 中登记快照。模板和模型作业都按此引用归档。模型请求的 `sve_specialist.instructions` 包含实际下发的方法正文。同一计划中断恢复时沿用原来冻结的版本。历史计划要采用 4.1，使用当前活动计划作为 `parent_plan` 创建修订。

每一次交给模型的局部或整循环请求都会携带实测架构、内核能力字、支持及未知或不支持的指令集、进程 SVE 向量字节数、原始证据摘要和主会话选定的模型。签收时复核实际交给源码生成模型的请求。早期仅在作业元数据中绑定目标机的模型回执可以查阅，当前流程需要重新生成。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_runtime.py" capture --work-dir "$WORK_DIR" --parent-session "$PLAN9_PARENT_SESSION_ID"
```

主会话和目标机分开时，在目标机运行 `plan9_runtime.py target --output target-probe.json`，将原文件带回主会话，执行上面的 `capture` 时追加 `--target-receipt /path/to/target-probe.json`。在目标机执行首次入口差分及同入口 A/B，工具会重新核对当前系统、启动身份、指令集和进程 SVE 向量长度。

阶段 2 的 `plan9_tasks.py handoff` 从本轮上下文读取目标机逐项能力。以源 CFG 保存内层和整循环的独立区域、对外输出、状态更新顺序、安全退出和续跑位置。阶段 4 保留同一运行记录及全部可达入口。在每个任务的 `entry_trials` 登记 `function_id`、`entry`、Go 包名 `package`、首例 `first_entry` 以及已锁定文件引用 `inputs`。真实入口应在处理该批数据时调用实现；创建处理对象后才在另一个方法消费数据时，登记后一个方法。首例的 `file/symbol` 对应生产 Go 入口，`implementation.file/symbol` 给出任务拥有的汇编目标与命名前缀，`test/overlays` 对应差分驱动，可写状态附独立 `writable_fixture`。在同一试验的 `comparison` 填入已冻结的 `input`、相对测试包路径 `package`、公开入口 `benchmark` 和分派开关 `switch_env`。若只能观察无谓词的 SVE 数据指令，另给已冻结、实际数据不同的 `activity_input`。同一入口的不同区域可以分别冻结负载。先运行原始程序，核实这些数据在所登记的公开调用中确实到达该源区域；保留命中次数和循环次数。若通用负载未进入尾部或异常边界，在 `entry_trials[].region_workloads` 用精确 `region_id` 登记 `input`。可独立登记 `activity_input` 以及同一输入对应的 `source_oracle/source_effect_fields`；相应引用预先纳入 `inputs`。若需选用相应的首例测试，`first_entry` 只覆盖 `test/overlays/writable_fixture`。同一区域的原版、局部版、整循环版均使用它冻结的同一负载、公开入口和定时驱动。其他候选可共用默认输入和驱动，工具为每个范围和入口分配独立实现，并从正式归档生成三路比较规格。工具链以项目包的实际汇编器测试助记符，目标支持而项目 Go 缺少该形式时使用验证过的 WORD 编码。模型请求绑定父会话选中的提供方、模型和变体，并核对实际生成消息。模型限额或身份不一致时保存阻塞原因，修复服务后执行 `plan9_runtime.py resume-model --work-dir "$WORK_DIR"`，然后重试活动计划。保留其他已成功作业。

向量取证使用同一 ARM64 测试程序和具名公开入口。工具在独立进程中改变一次实际执行的有效向量结果，要求两次未改动的差分通过且提交数据一致，受扰差分正常报告失败并出现调用者可见的数据变化。保存原始寄存器、有效谓词、指令位置、提交摘要和调试记录。对有符号或无符号整数水平最大值、最小值归约，可只修改活动输入元素，单步执行后恢复输入寄存器。验证时按实际谓词重算标量结果，并与硬件结果及公共输出核对。对于延迟写出的数据，测试可在通过业务断言后对实际输出缓冲区计算 SHA-256。主输入没有激活该区域，或已激活却未能证明影响输出时，允许使用阶段 2 已冻结的 `activity_input` 做独立见证。工具在辅助运行的实际公开调用参数中核对完整字节和输入摘要。主输入的命中情况、差分和计时仍按原数据记录，各区域的 `effects[region].input` 标明真正取得因果证据的输入。

公开接口允许多种合法输出表示、且官方目标机回退算法与源汇编不同的情况下，先冻结独立解释结果的方法、可观察错误和消费量。使用源机器原生执行原始链接函数，在调用前和交回宿主前按相同顺序记录完整状态。官方目标机路径继续参加同入口计时。每一路同时保存实际原始输出、大小和 SHA-256。局部和整循环的每次边界必须与独立源机运行相符。其余任务沿用逐字节差分。

用 `plan9_source_oracle.py --work-dir "$WORK_DIR" --go "$GO" --spec source-spec.json --output source-run` 运行已冻结的源机 Go 测试二进制。规格登记 `function_id/entry/goarch/source_file/linked_symbol/test` 及原汇编 `source`、二进制 `binary`、数据 `input`、构建来源 `provenance` 和测试数据 `overlays` 的文件引用。源驱动只在完整独立核验后输出一条 `PLAN9_SOURCE_ORACLE`，包含 `input_sha256/logical_sha256/state_sha256/consumed/raw_sha256/raw_size` 和逐调用的 `boundaries`。每个边界包含 `iterations/progress` 和两个按状态字段命名的摘要映射 `before/after`。将回执、它引用的工件和 CFG 副作用到源状态字段的映射随入口冻结到 `inputs`，在 `comparison` 登记 `source_oracle/source_effect_fields`。目标诊断驱动把实际返回的原始字节写入环境变量 `PLAN9_ENTRY_RAW_OUTPUT` 指定的文件，并分别上报逻辑结果及实际处理后的 `source_boundaries`。整循环仍需提交 `checkpoint` 以及相同边界的 `source_fields`。实际签收复核链接符号、源文件、原始日志和每次提交。


默认三路合同逐项比较检查点的实际迭代次数、进度和全部副作用。对于公开输出中可直接定位的连续字节或定宽记录，可以在新的整循环资源试验内预先冻结 `testdata/plan9-loop-boundary.json`，同时把该文件和完整预期输出加入 `inputs`。合同字段为 `schema_version: 1`、`function_id`、`region_id`、`entry`、`input`、`expected_output`、`unit`、`bytes_per_unit` 和 `effect`。`unit` 取 `bytes` 或 `records`，字节宽度为 1。`effect` 指向源循环的一项父层写入。

三个模式分别保存实际公开输出到 `PLAN9_ENTRY_RAW_OUTPUT`，报告 `raw_size`、`raw_sha256` 并在提交当场采集 `checkpoint.commit`。其中 `start/end` 是按约定单位计数的绝对半开区间，`before/after` 为该区间的完整十六进制字节，`unit` 与冻结合同一致。`progress` 为区间长度，`iterations` 仍须记录每种算法的实际循环次数。验收逐字节核对公开结果和已提交内容，复算所选写入的摘要，比较全部源副作用的前后摘要，并独立保存各模式的活动次数。既有按轮规格继续使用原合同。

整循环也可能消费输入并改变续跑状态。为该区域另冻 schema_version 2 的同名合同，保留上述字段，unit 选 input_bytes 或 input_records，effect 指向父层 progress。对应的 checkpoint.commit 包含 unit、start、end 和 data，data 保存现场实际消费的输入字节。三个模式必须消费相同的非空区间，逐字匹配冻结输入，并提交同样的全部源状态变化和完整公开输出。显式提交合同把每种实现的实际操作次数单独归档。原版和局部各至少执行一次操作，整循环至少执行两次迭代。

经原生复核证实观察错误时，使用 plan9_comparison_withdrawal.py 的 --work-dir、--repo、--receipt、--evidence 和 --reason 撤回对应规格。原始收据及逐次计时留在测量目录，普通排程停止采用已撤回的规格。更正驱动后为新的结果树另行准备比较。

将同一候选接进生产分派。首次真实入口差分通过后，检查每条向量方向确实处理了输入数据；整循环在返回前提交调用者可见的效果和续跑状态。用同入口的原版、局部、整循环开关交错测量，诊断退出计时路径。仅局部的方向保留同入口的实现/对照。活动计划检查会报告还缺的具体任务。已有可用的同条件证据在恢复和后续验收中复用。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_tasks.py" --work-dir "$WORK_DIR" check --repo "$PROJECT_ROOT"
python3 -B "$SKILL_DIR/scripts/plan9_stage4.py" close --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT"
```

绑定目标与主模型的 `plan` 和 `check` 会先将本轮全部资源计划封存，再由独立后台进程并行生成最多三个候选。`check` 可随时查看队列的总数、各状态及已生成的归档；父会话优先接入第一对局部与整循环候选，可与其余生成并行。发生中断后再次 `check` 会恢复当前版本、核对已有成功回执；指定 `--retry-failed` 重试失败项，`--foreground-generation` 可同步执行。队列排空之后仍须通过真实入口验收和 `close`。

整循环三路比较从同一活动计划中选一份已接入该入口的内层实现作为局部对照，保留其他子候选的独立验收项。重叠、互斥或不同尾部的子块可以分别试验。已有两份正式 `replay.json` 时，`plan9_comparison_plan.py --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" --outer <整循环归档> --local <局部归档>` 可锁定这对候选，随后由正常入口校验执行。

`close` 重新核对本轮活动计划、阶段 2 的向量机会和真实入口实测证据。仅成功时写阶段 4 完成记录；`status` 复核当前证据和已有记录。计划或实测证据变化时重新签收。请求只运行阶段 1–4 时以此为终点。若主 OpenCode 进程已退出且仍有待办，其外部启动器取得该进程的 JSON 事件日志与退出码后，可调用 `plan9_stage4_resume.py --work-dir "$WORK_DIR" --repo "$PROJECT_ROOT" --session-dir "$ORIGINAL_PROJECT_ROOT" --after-log <日志> --exit-file <退出码文件>`。它核对原会话空闲状态、模型和实际进度，续跑同一主会话；权限选项沿用实际授权。依赖模型或机器的问题可以出阶段性报告，阶段时间线和发布栏均引用同一次签收结果。

恢复时已有待激活的计划和入口驱动，可以向上述续跑命令传入 `--prepared-plan <工作区内的修订规格>`。控制器核对它引用的交接和活动父计划，将文件摘要及位置带回原会话。正式计划工具负责验证并激活修订。

## 生成前记录与派发

在实测支持向量的目标上，调度先执行局部候选和包含它的完整循环。入口优先级取自已冻结的业务基线，依据各入口实测负载的中位耗时排序。这个顺序让首组对照可以先开始，其余机会仍保留在同一队列中。

主编排在首次生成前将正式资源计划、业务入口、候选 ID 与代次关联到 `source_changes.txt`。区域专项委托、工具生成和手工任务均按[逐函数记录要求](../source-migration-scan/references/plan9-corpus-integration.md#阶段-4--5--6-的记录)登记，后派发生成。可以先并行只读分析与资源检索，回传整函数模板、代码块模板、指令映射的拟用项或未命中依据；主编排将每个函数及候选初版写入总 `source_changes.txt` 后，才释放对应生成任务。不能等子任务交付后补填为“事前登记”。

每个任务接收以下输入：

| 输入 | 要求 |
|---|---|
| 范围与版本 | `task_id`、函数/候选 ID 及 `revision`、源与目标符号、共同集成基点、源摘要、可写范围和依赖合同 |
| 工作路径 | 按[工作目录约定](migration-workspace.md)准备的任务独立副本、生成及记录目录；原项目和原版快照只读 |
| 工具与决策 | 项目实际 Go、包级构建/汇编参数、ISA/VL 证据、阶段 3 记录的实际决定和已有 WORD 限制。阶段 4 根据实际助记符探针自动选择编码 |
| 语义与资源 | 参数/返回值、边界与数值合同、三类资源的已登记结果、算法与向量候选计划，以及已固定的最小差分用例和[覆盖计划](plan9-coverage.md#清单与缺失用例) |

任务目录可使用 `$WORK_DIR/tasks/<task_id>/`。各任务从本批次固定的集成快照派生独立文件和 Git 元数据，不能硬链接、注册原仓库 worktree 或写入中央候选副本。共享读入资料可复用，输出、可写缓存、生成清单和局部日志使用独立路径。局部记录仍使用 `reports/source_changes.txt`、`reports/fix_history.txt` 的既有格式，由主编排单独合并总日志，不新增一套记录体系。

候选 ID 加任务标识以保证本轮唯一。子任务新增候选或准备下一代修复时，先回传资源计划和差异，由主编排追加总日志后再生成；等待内部登记时可以继续独立分析，不向用户请求确认。子任务按事件顺序立即记录实际资源用法、产物摘要、失败及撤回原因，返回时保留全部候选证据。

## 并行边界与 auto

可并行的是语义分析、模板/语料检索、算法设计及各自副本中的源码转换。不得以并行任务为由缩减可行 SVE/NEON 候选、跳过首次生成前记录或降低性能要求。

需要调用 `instantiate` / `compose` 的任务回传生成请求和实际参数，由主编排通过活动队列调度现有生成入口，产物直接写入对应任务目录。`auto` 仍使用项目实际汇编器与该包参数；同一生成请求依次完成工具链能力探针、编码和编码核验。独立请求可并行，实际入口的性能比较由主编排在目标机串行执行。仅复用现有生成器在相同输入、工具链及参数下有效的缓存，不能把一个包的支持结论无条件套到另一包。

SVE 编码按[SVE 编码选择](plan9-template-library.md#sve-编码选择)处理。主编排向各任务传递相同的目标证据和已有明确限制，并汇总实际选择。子任务使用只读的共享决策记录。明确拒绝和既有约束继续有效，不新增确认窗口。Native 任务及生成物不进入本并行转换队列。

任务只提交待验证的源码差异、生成记录、静态核查结果与验证计划，可在各自工作目录设计补充用例和覆盖输入，不启动 build/test/benchmark、独立编码核验或后台远程进程。生成器自身的汇编探针随各个已排定的作业执行。主编排在候选接入后运行[阶段 4 首例小测](plan9-optimization-review.md#首版候选的生成与小测)，同一组计时试验串行执行。完整覆盖和最终默认组合由阶段 5 验收。

## 集成与串行验证

1. 收齐本批次任务结果，合并局部事件到原有日志，保留任务 ID、候选 ID、代次及事件时序。失败、未采用和中止任务同样归档，记录时点不能改写成事前记录。
2. 主编排按依赖顺序核对差异的基点、写入范围、符号、ABI、共享声明和构建隔离，为各比较副本串行集成所需的公共改动和前置依赖，同一函数的备选实现各自保留。补丁上下文冲突按受影响范围处理，接口或公共实现改变时重新核查，必要时重新生成并增加代次。
3. 固定候选比较所需的集成依赖和各候选副本后，进入[前台串行比较](plan9-replay-and-delivery.md#候选比较)。主编排逐项构建、差分和测量。验证期间保持被测副本固定，停止测试机上的干扰任务。需要修复时结束当前步骤，返回转换或集成，再验证新版本。
4. 集成选中的候选和公共改动，按[交付验收](plan9-replay-and-delivery.md#交付验收)验证最终跨函数调用、共享资源、双架构兼容以及[覆盖与性能完成条件](kunpeng-920b-performance.md#普通-plan-9-的完成条件)。无原版 arm64 基线时，项目级只测迁移后绝对性能。

主编排持续报告完成/总函数数、正在转换的批次、已集成但待验证数量及限制。任务起止和集成/验证耗时写入既有时间线和修改记录。阶段 6 在迁移过程摘要与逐函数候选历史中汇总实际并行度、递归组的合同及分组依据、串行原因、未解析调用、冲突/返工和墙钟耗时；任务耗时之和不能当作阶段耗时，没有同条件串行对照不声称实测加速倍数。最终仅从核对后的中央候选导出交付 patch，工作副本和任务证据留在工作目录，不写回原项目。
