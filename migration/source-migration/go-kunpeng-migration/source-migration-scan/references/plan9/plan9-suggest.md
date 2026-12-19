# 从当前分析生成入口建议

同包多个入口含可直调的整核或单站点骨架时，可先让工具列出短条目。先完成[当前包提取](plan9-operator-workflow.md)，确认输出位置和全包允许的指令集。下例用基础档，`PACKAGE` 为项目相对包目录，根包用 `.`。已有 ARM64 实现时先核对构建条件和符号冲突。

```bash
python3 -B "$SKILL_DIR/scripts/plan9_plan.py" suggest \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --analysis-dir "analysis/$TARGET_SLUG" --package "$PACKAGE" \
  --asm-file "$PACKAGE/unit_arm64.s" --march armv8-a
```

命令只向标准输出写 JSON，不改工程或已有计划。工具重算候选并核对图、帧、指令、当前源码及同包生效汇编。分析缺失、证据冲突或输入过期时，退出码非零，必须查明原因并重新提取，严禁沿用旧建议。

| 输出 | 下一步 |
| --- | --- |
| `suggested` | 逐条核对 `entries` 的来源、目标与档位。核实[直调条件](plan9-direct-entry.md)，以及转发和取址的独立证据。 |
| `partial` | 按 `unresolved[].source` 回查摘要和缺口。保留确认过的条目，逐一补充未认领的来源。不得删掉无法处理的源函数。 |
| `query_sources` | 同包已证实的单特性私有布尔查询源 ID。validate 与 materialize 会按当前源码独立重算查询证据。 |
| `required_reviews` | 按来源 ID 列出的调用条件。主体、尾跳和取址各自核对，缺证据时不得生成。 |
| `inputs` | 记录本轮摘要、图和资产指纹，证据更新后重算。 |

将确认过的 `entries` 写入[版本 2 计划](plan9-plan-records.md)，保留本轮 `package`、`briefs`、`cpg`，`query_sources` 原样并入计划顶层。生成前必须运行 `materialize`，仍有失败或待补项就停止。建议不计入编译、正确性或性能验收。

混合文件里未被条目认领的剩余源，只有同包已存在已证实的计算条目、且候选的查询证据与同包直接初始化分派全部核实时，才会进入 `query_sources`。核实被拒或证据不足时保留 `unresolved`、原因和 `partial`，不得为查询引入豁免，也不得把查询源写进 `entries` 抵扣覆盖。

内核和骨架都可以在实现元数据中声明调用条件。短条目与展开的区域计划按相同条件核对。命中整函数只能证明源操作符合资产形态，不能单独证明所有调用处的可访问范围。

出现 `required_reviews` 时，在计划顶层 `entry_reviews` 中以每个待核对的来源 ID 为键。每项必须提供 `file`（项目内相对 Go 或汇编路径）、`line`（从 1 起）、`sha256`（文件摘要）与 `reason`（结合引用行说明如何满足全部条件）。换源后重新核对。工具只核验证据位置、摘要和记录完整性。

例如[单字读取](../../../assets/plan9-arm64/optimizations/playbooks/plain-word-read.md)需核实内存类型、对齐和调用方顺序要求。应引用声明契约或实际调用处，严禁用指令形态、入口名或空泛的确认代替依据。

正例是零帧同包尾跳与已证明的主体共用短条目，并将跳转入口列入 `forward_sources`。反例是仅因签名相同就合并含额外写入的函数，或把 `partial` 当作全包可生成。查询的正例是查询叶与其分派的全部计算源同属一个混合汇编文件，且每个计算源已被对应条目认领；反例是凭指令形态或入口名猜测查询，或把查询源并入 `entries`。
