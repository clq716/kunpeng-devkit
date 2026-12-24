# 差分预言机、最小反例与交付策略

阶段 4 的差分由 `go_oracle.py verify` 驱动：按[三通道与准入](plan9-channels.md)给出的一致性分级生成矩阵、选对照、跑差分，失败时收缩出最小反例并按类别分流。通道 C 入口的两阶段顺序见[标量验证](plan9-scalar.md)。

## 1. 差分矩阵

`go_diff_matrix.py` 按入口的 Go 签名、`function.json["optimization"]` 与上下文包的 `oracle_consistency` 生成确定性的用例表，写到 `build/verify/oracle/<包>__<入口>.matrix.json`。

| 用例类 | 内容 |
| :--- | :--- |
| `length` | 与保护页测试同一张边界长度表（0 到 4096 共 23 个），向量宽度前后格，以及 1000 的常规长度 |
| `misaligned` | 起始地址余数同时避开 16 与 64 字节对齐 |
| `overlap` | 写入参数与另一个切片前向、后向、同址重叠，错开 1 个元素或一个向量 |
| `extreme` | 整数与浮点极值集合逐位旋转 |

比对方式取一致性分级：`bit-exact` 逐位，`float-ulp` 按 ULP 容差（默认 8），`round-trip` 按 `--invariant "<Go 布尔表达式>"` 或[还原验证](plan9-round-trip.md)判定。调用方守卫只识别 `len(x) >= N`、`n <= len(x)` 一类，不满足的用例记为契约之外，只统计不判失败；其余守卫原样列出。静态分析漏掉的守卫核对全部调用方后用 `--guaranteed <守卫> <文件:行>` 补充，写法同上，不认识的写法报错。切片末尾留 64 字节守卫区，越界写入表现为差异。

## 2. 四档预言机（原生执行）

| 档 | 前提 | 做法 |
| :--- | :--- | :--- |
| `pure-go` | 有通过准入、异名的纯 Go 参考 | 目标机同进程对拍候选与参考 |
| `baseline-golden` | `--baseline-tree "$SOURCE_ROOT"`（`-overlay` 导出）或 `--baseline-tags`（`purego`/`noasmtest`） | 原生导出基线黄金并回放，适用孪生与父入口 |
| `round-trip` | 输出允许与原实现不同，且能用标准库还原 | [还原验证](plan9-round-trip.md) |
| `pkg-tests-only` | 以上都不可用 | 只跑仓内 `go test` 与不变式，通过后待人工签收 |

基线导出失败时自动降档并记 `downgrades`。临时驱动 `<入口>_oracle_test.go` 跑完即删，每包同时只留一个。

```bash
python3 -B "$S/go_oracle.py" verify --work-dir "$WORK_DIR" --tree "$PROJECT_ROOT" --go "$PROJECT_GO" \
  --package "$PKG_REL" --signature "<Go 签名>" --context "$WORK_DIR/build/csrc/<包>/<入口>.context.json" \
  [--baseline-tree "$SOURCE_ROOT"] [--baseline-tags purego] \
  [--asm-file <候选汇编>] [--function-json <function.json>] [--oracle-mode <档>] [--max-attempts 3]
python3 -B "$S/go_oracle.py" counterexample --receipt <回执> --work-dir "$WORK_DIR" [--dry-run]
```

回执 `build/verify/oracle/<包>__<入口>.oracle.json` 带 `oracle_mode`、`passed`、`verification_status` 与函数 ID，可作 `--oracle-receipt`。仅跑包单测时记 `needs-human-signoff`，`gate` 拦截到签收为止。

## 3. 失败类别与有界修复

最小反例写在 `build/verify/oracle/<包>__<入口>.counterexample.json`：`failure_class`、`case_kind`、`length`、输入与期望、实际输出的十六进制、`first_diff_offset` 与尝试序号。

| `failure_class` | 依据 | 动作 |
| :--- | :--- | :--- |
| `local_boundary_or_alias` | 常规长度用例通过，或差异只占少数字节 | 修补对应的 C/ACLE 守卫或指针分支 |
| `compile_or_lowering` | 候选编译失败、信号、超时 | 换 ACLE 写法或降到 `NEON`、`scalar`，不改算法 |
| `whole_semantic_mismatch` | 常规长度也大面积不一致 | 停止向量层微调，退回通道 C 复查标量还原或基线一致性 |

同一入口默认最多 3 次失败尝试，候选文件摘要变了才计一次；第 3 次失败返回退出码 3，之后拒绝再跑。提高 `--max-attempts` 是人的决定。候选通过后历史清零。

编译诊断全部指向驱动 `<入口>_oracle_test.go` 时候选没有被测到，记 `environment`（`error_kind` 为 `oracle_driver`，退出码 1）：不计尝试，不改 C，按 `next_action` 核对签名与选项。

## 4. 长度阈值与调优重测

`quick-verify` 按基准名里的长度（`64B`、`16KB`、`size=1024`、`_10/`）给出 `segments`、`geomean_speed` 与 `cutoff`。短慢长快时按[短输入与长输入](plan9-short-input.md)加入长度判断。

候选在每个实测长度上都输给基线（`regression_scope` 为 `whole-range`）时，门禁只在调优并重测后放行：

```bash
python3 -B "$S/plan9_verify_entries.py" quick-verify --tree "$PROJECT_ROOT" --go "$PROJECT_GO" \
  --candidate <pkg>:<Symbol>:<id>:<tier>:<arm64_file> --retune-of <上一轮 results.json> \
  --output "$WORK_DIR/build/verify/abba/retune"
```

重测后必须重新登记，并显式绑定重测回执。`gate` 只自动读取 `abba/final/results.json`，不带 `--abba-receipt` 时仍按上一轮结果判退化：

```bash
python3 -B "$S/state_manager.py" entry --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  --pkg "<包>" --symbol <入口> --route c2plan9 --c2plan9-generated --operator-id "<候选或 none>" \
  --selected-isa "<tier>" --status done --asm-file "<包>/x_arm64.s" --abi0-verified --dual-tags-ok \
  --source-symbol <源符号> --build-record "$WORK_DIR/reports/plan9/<包>/x.build.json" \
  --gate-receipt "$PKG_RECEIPT" --fix-note "<调优说明>" \
  --abba-receipt final="$WORK_DIR/build/verify/abba/retune/results.json"
```

`gate` 重读两轮回执：上一轮同样全区间退化、候选摘要有变化、本轮测的是当前交付的汇编，才把退化降为警告并写入 `gate.disclosures`，报告「性能退化披露」逐条列出。手改 `.s` 仍被生成记录的 `output.sha256` 拒绝。

## 5. 按性能理由交付纯 Go

默认 `strict`：可迁移入口必须交付汇编。`perf-justified-pure-go` 需要三把锁同时成立，登记与 `gate` 各自重读证据：

1. 交付策略：`state_manager.py decision --id delivery_policy --choice perf-first`。
2. 一份 final ABBA 回执：功能通过的 ARM64 汇编候选在每个实测长度上都退化。
3. 人工确认：`KUNPENG_MIGRATION_HUMAN_SIGNOFF=1` 下执行 `state_manager.py signoff --kind perf-justified-pure-go --pkg <包> --symbol <入口> --by <签收人> --note <依据>`，只录一次。

```bash
python3 -B "$S/state_manager.py" entry --work-dir "$WORK_DIR" --pkg "$PKG_REL" --symbol <入口> \
  --route perf-justified-pure-go --status done --source-symbol <源符号> --abba-receipt final=<results.json>
```

- 正例（Good）：`perf-first`、候选全区间退化的回执、人工确认齐全，登记成功。
- 反例（Bad）：没有回执或候选其实获胜时登记；模型自行执行 `signoff`。

## 6. 拒绝项与处理

| 报错 | 处理 |
| :--- | :--- |
| `slots the matrix cannot generate` | 无指针、无填充的整数结构体已由分析给出布局；其余具名数值类型补 `--numeric-type '<类型>=[N]<元素>'`，含指针、填充或接口的参数用 `go_verify_gate.py render-diff` 手写驱动 |
| `the comparison is round-trip` | 补 `--invariant` 或 `--round-trip` |
| `Attempts exhausted` | 停机转人工，由人决定是否提高上限 |
| `without a retune and re-test` | 调优后带 `--retune-of` 重测，并按第 4 节带 `--abba-receipt final=<重测 results.json>` 重新登记 |
| `needs delivery_policy perf-first`、`needs a human confirmation`、`regressed over the whole measured range` | 补齐对应的锁，缺一把都不得交付纯 Go |
