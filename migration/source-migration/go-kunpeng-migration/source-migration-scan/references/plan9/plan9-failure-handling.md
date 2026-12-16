# 阶段 4 摘要、计划与差分的失败处理

阶段 4 里 `plan9_plan.py`、按源符号的 `state_manager.py entry`、差分清单或函数摘要给出拒绝项、告警或空结果时读取。命令见 [plan9-operator-workflow.md](plan9-operator-workflow.md)，字段见 [plan9-plan-records.md](plan9-plan-records.md)。通用反问清单与其他工具失败见 [exception-handling.md](../../../references/exception-handling.md)。

## 1. 先向用户确认的情形

| 情形 | 必须确认的问题 | 禁止动作 |
| :--- | :--- | :--- |
| 摘要里所有候选都是 `incompatible` 或 `insufficient`，补证据后仍无法判断某个区域 | 说明该区域已确认的数据流与仍缺少的条件，请用户确认是否有可用的参考实现或实测依据。 | 禁止凭置信度绕过冲突，禁止跳过校验自写整核 |
| 入口在当前构建配置下没有调用方 | 请用户确认该入口是否受其他 GOAMD64 档位或构建标签保护、是否仍需迁移。 | 不得据此删除迁移目标 |

## 2. 脚本拒绝或返回空结果时的处理

| 触发条件 | 处理动作 | 恢复或出口 |
| :--- | :--- | :--- |
| `plan9_plan.py validate` 报区域、证据指令或签名不符（退出码 1） | 按失败项里的入口与区域回到摘要，用 `brief.py --function --region` 核对指令；入口签名与源函数不同时补 `wrapper` | 修正计划后重新 `validate`；不得把证据改成不存在的位置 |
| `plan9_plan.py materialize` 报 `result-discarded`、`included-only` 或骨架未被调用 | 让原语结果进入下标、状态或返回值；确实不消费就不绑定该资产 | 修正 C 源后重新 `materialize` |
| `validate` 退出码 2 | 计划文件缺失或 JSON 无法解析，按 stderr 的路径与原因修正 | 重新运行 `validate` |
| `c2plan9.py` 编译失败 | 没有生成记录落盘；按 `exception-handling.md` 排查 C 源、头文件与签名 | 修正后重跑，成功才写出 `.build.json` |
| `state_manager.py entry` 报 `needs --build-record`、`stale generation record` 或 `has no entry` | 汇编或 C 源在生成记录之后改动，或入口不是经记录的流程生成：重新 `materialize` 并用带 `--build-record` 的 `c2plan9.py` 生成 | 不得手改生成记录里的摘要 |
| `entry` 报 `not listed on target` | `--source-symbol` 不在该目标文件的符号表里，用 `state_manager.py next-batch` 的输出核对符号名 | 修正后重新登记 |
| `entry` 报 `safety boundaries` | 安全边界后缀不同的源符号不能共用一个入口，按边界拆成两个入口 | 重新登记 |
| 差分清单报 `no valid case passed`、`no case compared a non-empty reference output` 或 `were skipped or aborted` | 驱动没有真实用例、只比较了空输出或有未执行的用例；补齐用例，子测试里提前退出的用例要给出结论 | 重跑差分 |
| 差分清单报 `entry ... was never executed` 或 `no per-entry hit record` | 驱动没有调用该入口，或没有用 `render-diff --entry` 声明；在调用每个候选入口前执行 `hitCount` | 未命中不得计为通过 |
| 差分清单报 `returned empty output where the reference produced output` | 候选在参考有输出的用例上返回空结果，按首个失败样本定位区域 | 修复后重跑，不得放宽判据 |
| `gate` 报 `assembly changed after generation record` 或 `C source ... changed after generation` | 生成记录与当前产物不一致，重新生成、重新验证并重新登记 | 门禁放行前不得导出补丁 |
| 阶段 6 闭合报 `the C source archive cannot rebuild the kernels` | 归档缺少批次清单引用的输入、包含目录或生成记录里的依赖：确认 `build/csrc` 与 `build/layout` 完整后重新执行 `migration_workspace.py patch` | 核对通过后再闭合 |

- 正例（Good）：`validate` 失败后用 `brief.py --function --region` 找到正确的证据指令，改计划再跑。
- 反例（Bad）：把证据改成不存在的指令 ID；手改 `.build.json` 里的摘要；用只比较空输出的差分清单申请放行。
