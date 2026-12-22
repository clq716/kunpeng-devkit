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
| 计划校验失败或有 `pending` | 用 `plan9_analyzer.py query --cpg <图> --function <完整 ID> --region <区域>` 核对指令。签名不同时补 `wrapper`。用带 `--project-root` 的 `validate` 定位待核实项 | 禁止伪造证据。修正后重新 `materialize`，成功才编译 |
| `plan9_plan.py materialize` 报 `result-discarded`、`included-only` 或骨架未被调用 | 让原语结果进入下标、状态或返回值；确实不消费就不绑定该资产 | 修正 C 源后重新 `materialize` |
| `validate` 或 `materialize` 退出码 2 | 计划文件缺失或 JSON 无法解析，按 stderr 的路径与原因修正 | 重新运行原命令 |
| `c2plan9.py` 编译失败 | 没有生成记录落盘。按 `exception-handling.md` 排查 C 源、头文件与签名。若目标 Clang 不接受标签后直接声明，改用 `reduce: ;` 再声明，核对跳转与变量作用域 | 修正 C 源，重验计划并重新生成，成功才写出 `.build.json` |
| `state_manager.py entry` 报 `needs --build-record`、`stale generation record` 或 `has no entry` | 汇编或 C 源在生成记录之后改动，或入口不是经记录的流程生成：重新 `materialize` 并用带 `--build-record` 的 `c2plan9.py` 生成 | 不得手改生成记录里的摘要 |
| `entry` 报 `not listed on target` | `--source-symbol` 不在该目标文件的符号表里，用 `state_manager.py next-batch` 的输出核对符号名 | 修正后重新登记 |
| `entry` 报 `safety boundaries` | 安全边界后缀不同的源符号不能共用一个入口，按边界拆成两个入口 | 重新登记 |
| 报 `scalar_oracle`、`oracle`、`retune`、`sign-off` 或 `is not released` | 见[标量验证](plan9-scalar.md#5-拒绝项与处理)、[差分预言机](plan9-diff-oracle.md) | 不得代签 |
| 差分清单报 `no valid case passed`、`no case compared a non-empty reference output` 或 `were skipped or aborted` | 补齐真实用例与非空输出，移除子测试过滤、跳过或比较前返回的路径 | 重跑差分 |
| 差分清单报 `passed is not true` 或 `invalid diff manifest counter` | `passed` 必须为 JSON 布尔值 `true`，计数必须是非负整数。字符串 `"false"`、显式 `null`、布尔计数均无效 | 排查驱动后重跑，禁止直接改清单 |
| 差分清单报 `entry ... was never executed`、`no per-entry hit record`、`is missing from the manifest`、`is declared more than once` 或 `hits must be a non-negative integer count` | 驱动没有调用该入口，或清单缺条目、重复、计数非法（布尔、字符串、数组、小数、负数都无效）；用 `render-diff --entry` 或 `render-float-diff --entry` 声明，并在真正调用每个候选入口前执行 `hitCount`；stream、fixed-size、float-ulp 三种模式按同一规则验收 | 未命中或伪造计数不得计为通过 |
| 差分清单报 `returned empty output where the reference produced output` | 候选在参考有输出的用例上返回空结果，按首个失败样本定位区域 | 修复后重跑，不得放宽判据 |
| `gate` 报 `assembly changed after generation record` 或 `C source ... changed after generation` | 生成记录与当前产物不一致，重新生成、重新验证并重新登记 | 门禁放行前不得导出补丁 |
| 阶段 6 闭合报 `the C source archive cannot rebuild the kernels` | 归档缺少批次清单引用的输入、包含目录或生成记录里的依赖：确认 `build/csrc` 与 `build/layout` 完整后重新执行 `migration_workspace.py patch` | 核对通过后再闭合 |

- 正例（Good）：`validate` 诊断报失败后用同一函数的两次 `--region` 核对写点与出口，改计划重新 `materialize`。
- 反例（Bad）：把证据改成不存在的指令 ID；手改 `.build.json` 里的摘要；用只比较空输出的差分清单申请放行。

## 差分清单与入口命中

用 `go_verify_gate.py render-diff --entry <符号>` 或 `render-float-diff --entry <符号>` 生成驱动。`--out <名称>_test.go` 只写指定文件，省略时可重定向标准输出。同包驱动须使用不同的 `--test-name` 和文件名。缺微基准或保护页测试时按需运行 `render-bench` / `render-guard`。

声明只初始化计数。正例是在真实候选调用前执行 `hitCount(t, hits, "<符号>")`。只声明、在参考调用前计数或在返回后补计均无效。设置 `KP_DIFF_MANIFEST` 指向本次独立清单，用 `-run` 只选该驱动并完整执行子测试。过滤子测试、跳过或提前返回会增加 `cases_not_executed`，写清单失败会让测试报错。

`pkg` 的 `--diff-mode` 按驱动选择 `stream`（默认）、`fixed-size` 或 `float-ulp`。传入清单时每个 `--expect-symbol` 须对应唯一条目且命中为正整数。未指定期望符号可沿用无入口记录的有效清单。旧 schema 1 浮点清单可缺未执行和字节输出字段。未传 `--diff-manifest` 的旧调用保持兼容。
