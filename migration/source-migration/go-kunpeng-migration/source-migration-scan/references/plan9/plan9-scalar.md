# 通道 C 的标量还原与验证

通道 C 入口没有可用的算法参考，禁止一步完成长汇编逆向与向量重构。通道归属见[三通道与准入](plan9-channels.md)。

## 1. 两阶段顺序

1. 用 `scripts/plan9-analysis/plan9_analyzer.py query --region` 按自然循环读 `lifted.txt` 与解码后的常量表，写出不含向量技巧的纯标量 `scalar.c`，放在 `build/csrc/<包>/`。
2. 用 `go_oracle.py verify` 跑运行期预言机验证 `scalar.c`，见[差分预言机](plan9-diff-oracle.md)。同包有通过准入的 Go 参考时走 `pure-go` 同进程对拍；跨构建孪生、仅有上层公共父入口纯 Go 回退或已有 ARM64 基线时，传入 `--baseline-tree "$SOURCE_ROOT"`（或 `--baseline-tags`）走 `baseline-golden` 原生导出黄金向量对拍。
3. 验证通过后才据 `scalar.c` 写向量 C/ACLE。没有运行期预言机时如实记为等待人工签收，`gate` 拦截该入口。

## 2. 记录字段

[计划](plan9-plan-records.md)条目的 `scalar_oracle` 与状态文件的 `entries[].scalar_oracle` 使用同一组字段。

| 字段 | 取值 |
| :--- | :--- |
| `scalar_oracle_src` | `$WORK_DIR` 下标量 C 的路径 |
| `oracle_mode` | `none`、`pkg-tests-only`、`round-trip`、`baseline-golden`、`pure-go`，后三个是运行期预言机 |
| `verification_status` | `pending`、`verified`、`needs-human-signoff`、`signed-off` |
| `oracle_receipt` | `verified` 时的对拍回执路径 |
| `scalar_verified`、`review_required` | 由状态推出，不得手填相反的值 |

`plan9_plan.py` 只校验声明的一致性：`verified` 须附通过的回执且覆盖来源，`signed-off` 须有状态文件里由 `signoff` 写入的签收，`pending` 与 `needs-human-signoff` 照常物化。结论写进 `materialize.json` 的 `scalar_oracles`，需要标量验证的来源写进同一产物的 `channel_c_entries`。

## 3. 对拍回执

JSON 对象，由差分探针写出：`oracle_mode` 与记录一致，`passed` 为 `true`，`function_id`（或 `function_ids`）是入口的来源，或 `symbol` 与 `package` 指向该入口。

## 4. 登记、签收与门禁

其余登记参数见[登记命令](plan9-plan-records.md#4-登记与归档)。

```bash
S="$SKILL_DIR/scripts"
# 已验证：回执须通过且覆盖该入口
python3 -B "$S/state_manager.py" entry --work-dir "$WORK_DIR" --pkg "$PKG_REL" --symbol "$SYMBOL" \
  --scalar-oracle-src "build/csrc/<包>/<入口>_scalar.c" --oracle-mode baseline-golden \
  --verification-status verified --oracle-receipt "build/verify/oracle/<包>__<入口>.oracle.json"
# 没有运行期预言机：如实登记，gate 拦截
python3 -B "$S/state_manager.py" entry --work-dir "$WORK_DIR" --pkg "$PKG_REL" --symbol "$SYMBOL" \
  --oracle-mode pkg-tests-only --verification-status needs-human-signoff
# 人工签收：签收人先在环境里设置 KUNPENG_MIGRATION_HUMAN_SIGNOFF=1
python3 -B "$S/state_manager.py" signoff --work-dir "$WORK_DIR" --pkg "$PKG_REL" --symbol "$SYMBOL" \
  --by "<签收人>" --note "<核对了什么、为何允许交付>"
```

通道 C 入口登记为完成（目标状态 `migrated` 同样）必须带标量验证记录：命令行给出，或按物化记录补录；两者都没有、或记录是 `pending` 时拒绝登记。入口属于通道 C 的事实取物化记录的 `channel_c_entries`，没有记录链时按 `matching/*/migration-briefs.json` 兜底。`gate` 核对所有交付了汇编的通道 C 入口：缺记录、记录不合法，或 `verification_status` 为 `pending`、`needs-human-signoff`，一律阻断；`verified` 复核回执仍通过，`signed-off` 复核状态文件里的签收。签收只能录入一次。

- 正例（Good）：`oracle_mode=baseline-golden`、`verification_status=verified`，回执通过且 `function_id` 是该入口的来源。
- 反例（Bad）：只有包单测却记为已验证；通道 C 入口不带记录登记为完成，或从状态文件里删掉它的记录；在计划里手写 `signoff`；模型自行执行 `signoff`。

## 5. 拒绝项与处理

| 报错 | 处理 |
| :--- | :--- |
| `requires a runtime oracle` | `verified` 只能配 `baseline-golden` 或 `pure-go`。包单测改记 `needs-human-signoff` |
| `needs oracle_receipt`、`oracle receipt ...` | 补对拍回执，回执须通过、预言机一致并覆盖该入口 |
| `must be an existing file under the work dir` | 路径须是 `$WORK_DIR` 内的现有文件 |
| `human sign-off record is missing` | 先由人执行 `signoff`，不得在计划里手写 |
| `recorded only on request` | 签收人须在环境里设置 `KUNPENG_MIGRATION_HUMAN_SIGNOFF=1`，模型不得代签 |
| `is not released: needs human sign-off` | 补测通过并重新登记，或由人签收后重跑 `gate` |
| `is a channel C entry ... registering it done needs a scalar verification record`、`without a scalar oracle record` | 带 `--oracle-mode` 与 `--verification-status` 登记，或在计划里声明 `scalar_oracle` 后重新物化 |
| `cannot be registered done while its scalar verification is pending` | 先验证 `scalar.c`，再登记为完成 |
