# 从当前分析生成入口建议

[提取与匹配](plan9-operator-workflow.md)后核对输出和全包允许的指令集。`--analysis-dir` 传源端目录，自动读取 `matching/<tag>/migration-briefs.json`。下例为基础档，根包用 `.`。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_plan.py" suggest \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --analysis-dir "analysis/$TARGET_SLUG" --package "$PACKAGE" \
  --asm-file "$PACKAGE/unit_arm64.s" --march armv8-a
```

命令只输出 JSON，不改工程或计划。重算候选时核对图、帧、指令、源码及同包生效汇编。缺证、冲突或过期会非零退出，必须查明原因并重新提取、匹配，严禁沿用旧建议。

目标包活动汇编或 Go 宿主存在提取诊断，或诊断无法定位到已记录的其他包时，建议、校验与物化均须停止。先补齐源文件、头文件或声明证据，再重新提取。不得覆盖已选中但不含 TEXT 的输入文件。

正例。构建已排除的汇编带有非活动诊断，可继续核对生效入口。反例。同文件中一个入口匹配整核，另一个依赖未证明的结构偏移，禁止把仅剩的可见入口当成完整计划。

| 输出 | 下一步 |
| --- | --- |
| `suggested` | 逐条核对 `entries` 的来源、目标与档位。核实[直调条件](plan9-direct-entry.md)，以及转发和取址的独立证据。 |
| `partial` | 按 `unresolved[].source` 回查摘要。`go_jump_target` 只定位[同包跳转](plan9-external-jumps.md)。保留已确认条目，不得删除未决来源。 |
| `query_sources` | 同包已证实的单特性私有布尔查询源 ID。validate 与 materialize 会按当前源码独立重算查询证据。 |
| `required_reviews` | 按来源 ID 列出的调用条件。主体、尾跳和取址各自核对，缺证据时不得生成。 |
| `target_review` | 先对照当前 ARM64 包、声明与负向实现。只用于接入前复核，不复制进计划。 |
| `inputs` | 记录本轮摘要、图和资产指纹，证据更新后重算。 |

### 接回原包

`analyze --package-dir` 默认读取同包 ARM64 Go 文件。`symbols` 列出每个建议入口的同名定义、行号、默认和基线选用情况。`unavailable` 表示缺少 Go 定义清单（如旧图或显式 `--layout-dir`），必须补查。

同名函数的 `source_signature` 比较参数和返回类型序列。`go_files` 按文件列出命中的函数和其余非导入顶层声明组数。非零或未知时严禁整文件排除。即使为零也须查导入、初始化和其他构建条件。

查看预检 `arm64_text_candidates`，用 `--package-dir` 复查异名、拆分与重复的同包 TEXT。候选不算覆盖。

核查 `asm_files`。若 `uninspected_asm_files` 非空，显式提取时逐个追加 `--arm64 路径`，重新匹配并生成建议。图外文件仍可能有同名 TEXT。

`text_pairs` 按同包唯一同名的活动 TEXT 给出两端 ID，包含尚未生成建议的函数。`signature` 比较 Go 签名类型序列，`layout` 对照 ABI0 槽类型、偏移和宽度。`different` 要先解释差异，`unknown` 要补证据。两者均为 `same` 时仍须逐项核对实际计算、访存范围和调用条件。空列表不能排除异名实现。

须核对实际写入宽度，不得复用写出返回槽的实现。配对不能抵扣 `unresolved`，也不能替代构建、真机差分或性能验收。

- `existing-declaration` 先核对原签名、ABI 和别名。保留可用声明时不得重复输出。核对 `existing_outputs` 提示的同名路径，不能覆盖无关代码。`name-conflict` 要先查有体 Go 函数或其他包级同名定义。
- `check-baseline`、`no-go-baseline` 或 `baseline-unknown` 要查实际负向入口、标签与调用路径。同名 Go 体也可能转发到汇编。逐个核对所有支持的负向标签，再做真实构建、链接、差分与分尺寸计时。
- 正例。已有主构建声明和互补的 Go 体，复用声明并确认负向不再链接汇编。反例。声明同时在两组生效，替换的汇编却被基线排除，剩下声明没有实现。

### 形成计划

将已确认的 `entries` 写入[计划](plan9-plan-records.md)，保留本轮 `package`、`briefs`、`cpg`，`query_sources` 原样并入计划顶层。生成前必须运行 `materialize`，仍有失败或待补项就停止。建议不计入编译、正确性或性能验收。

混合文件里未被条目认领的剩余源，只有同包已存在已证实的计算条目、且候选的查询证据与同包直接初始化分派全部核实时，才会进入 `query_sources`。核实被拒或证据不足时保留 `unresolved`、原因和 `partial`，不得为查询引入豁免，也不得把查询源写进 `entries` 抵扣覆盖。

内核和骨架都可以在实现元数据中声明调用条件。短条目与展开的区域计划按相同条件核对。命中整函数只能证明源操作符合资产形态，不能单独证明所有调用处的可访问范围。

出现 `required_reviews` 时，在计划顶层 `entry_reviews` 中以每个待核对的来源 ID 为键。每项必须提供 `file`（项目内相对 Go 或汇编路径）、`line`（从 1 起）、`sha256`（文件摘要）与 `reason`（结合引用行说明如何满足全部条件）。换源后重新核对。工具只核验证据位置、摘要和记录完整性。

例如[单字读取](../../../assets/plan9-arm64/optimizations/playbooks/plain-word-read.md)需核实内存类型、对齐和调用方顺序要求。应引用声明契约或实际调用处，严禁用指令形态、入口名或空泛的确认代替依据。

正例是零帧同包尾跳与已证明的主体共用短条目，并将跳转入口列入 `forward_sources`。反例是仅因签名相同就合并含额外写入的函数，或把 `partial` 当作全包可生成。查询的正例是查询叶与其分派的全部计算源同属一个混合汇编文件，且每个计算源已被对应条目认领；反例是凭指令形态或入口名猜测查询，或把查询源并入 `entries`。
