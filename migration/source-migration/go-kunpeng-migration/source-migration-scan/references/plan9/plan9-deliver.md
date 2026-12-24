# 单包交付命令

`plan9_deliver.py run` 把一个包从提取做到登记。固定步骤由脚本执行，需要判断的内容通过 `next` 交给你。

## 1. 使用

```bash
python3 -B "$SKILL_DIR/scripts/plan9_deliver.py" run --work-dir "$WORK_DIR"
```

在 ARM64 目标机执行。Go、Clang、构建条件和目录取自阶段 3 确认的状态，不用传。每次处理一个包，先续做到一半的包，再按优先级领取。同一工作目录不要并行运行。入口多的包单次可能运行数分钟，请放宽工具超时；中断后重跑会接着做。

| 退出码 | `status` | 处理 |
| :--- | :--- | :--- |
| 0 | `delivered` | 本包已验证、登记并提交检查点，重跑命令做下一个包 |
| 0 | `idle` | 没有待迁移的包，进入阶段 5 |
| 2 | `action-needed` | 做完 `next` 里的每一项，重跑同一条命令 |
| 3 | `stopped` | 差分失败达到上限，把 `next` 的反例交给用户决定 |
| 1 | `error` | 按 `message` 修环境或输入，不改脚本 |

`next` 已列出文件、字段、调用位置和要读的文档。先一次做完所有项再重跑，不必另查 `--help` 或脚本源码。`after_these` 是下一批的入口。`log` 是该步骤的完整输出，不够用时才读。

| 选项 | 何时使用 |
| :--- | :--- |
| `--package <包>` | 指定要做的包，根包用 `.` |
| `--reference <入口>=<函数>` | 试跑报没有参考，且已逐行核对包内某个 Go 函数语义相同 |
| `--march <特性>` | 确认目标机支持更高特性后放宽，如 `armv8-a+sve` |
| `--in-place` | 调用方确实原地使用缓冲区 |
| `--cutoff <入口>[=[<参数>:]<长度>]` | 短于该长度的输入改走 Go，见[短输入与长输入](plan9-short-input.md) |
| `--long-input <入口>=<依据>` | 自写入口只处理整块数据，短输入只披露 |
| `--refresh` | 怀疑记录过期时重新提取和试跑，计划与 C 源保留 |

除 `--package`、`--refresh` 外都会记住，不用重复传。

## 2. 各动作的要求

| `action` | 做什么 |
| :--- | :--- |
| `run-baseline` | 按顺序执行 `commands`，两次全仓构建都通过才开始迁移，见[提前构建](../../../references/early-build.md) |
| `write-c` | 读 `read` 列出的上下文，把 C 写到 `file`，函数名用 `function`。再到计划里填该入口各区域的 `reason`、`reads`、`checks` |
| `complete-plan` | 填写 `fields` 列出的计划字段 |
| `confirm-callers` | 打开 `callers` 的每个位置核对，把结论和 `<文件:行>` 填进 `fields`。证明不了就把该区域改成自写 |
| `wire-go` | 在生成的 `*_arm64.go` 里补 `errors` 或 `callers` 需要的常量和分派函数，对照 `declared_at` |
| `rerun` | 已完成的有记录，直接重跑同一命令 |
| `deliver-first` | 先用 `--package` 做完列出的包 |
| `change-signature` | 生成器不支持该签名（如返回值超过两个）。入口改用输出指针，由保留原签名的 Go 函数转调，并在计划里写 `wrapper` |
| `fix-plan` | 按 `problems` 改计划或 C 源；带 `entry` 时按 `detail` 补该入口的 `differential` |
| `fix-environment` | 候选没有被测到，不计尝试：按 `detail` 处理，不改 C |
| `fix-difference` | 按 `counterexample` 改 C，规则见[差分预言机](plan9-diff-oracle.md)。逐个核对 `callers` 后确认不会传入该输入时，改填计划的 `differential.guaranteed` |
| `quick-verify` | 全部包交付后出现，是阶段 5 性能对比的完整参数，全仓校验通过后使用。项目在没有汇编时会跳过的用例，改用 `--tests`、`--benchmarks` 指定两边都能跑的 |
| `write-short`、`fix-calibrate`、`tune-long-input` | 短输入的实测与分派，见[短输入与长输入](plan9-short-input.md) |
| `sign-off` | 没有运行时参考，等待人工签收，禁止代签。输出允许不同的入口先试[还原验证](plan9-round-trip.md) |
| `review-probe` | CPU 探测函数的证据不足，按[查询函数](plan9-source-disposition.md)复核。`then` 是不受它影响、可以先做的工作 |
| `cover-symbols` | 把剩余源符号写进替代它的入口的 `sources`。已并入参考的[同族档位](isa-tier-dispatch.md#2-源侧多档位识别与去重不逐档通读)会自动登记 |
| `choose-output` | 目标 `*_arm64.s` 是项目原有文件，换一个 `target.asm_file` |

- `primitives` 列出本区域适用的库原语。用它时单独写一个 `primitive` 区域并删掉草稿里的 `overrides` 项，不用时在 `basis` 写明理由。
- 摘要里标了安全边界的变体（`safe`、`unsafe`、`overrun`）不合并。
- 循环里有一段是常见运算时，可先[单独试跑这一段](plan9-adopt.md#5-循环段)再写 C。

正例：`callers` 有两处，分别打开确认都传入不同的切片，填写 `x.go:25, x.go:55 pass separate slices`。
反例：没有打开调用位置就填“已确认”；为消除待办删掉计划字段。

## 3. 计划里的补充字段

| 字段 | 含义 |
| :--- | :--- |
| `build_tags` | 由源端汇编的约束推出，并加 `!noasmtest`。改动后重跑，按提示同步已接线的文件 |
| `entries[].confirm` | 试跑结果里需要对照源语义确认的事项 |
| `entries[].differential` | 差分的附加选项，键名与 `go_oracle.py verify` 相同，如 `{"guaranteed": [["n <= len(p)", "<文件:行>"]]}` |

## 4. 接线规则

- 给出入口函数体的 Go 回退文件，约束自动改为 `(原约束) && !(目标约束)`，`noasmtest` 等负向标签下仍走原实现。
- 缺的声明写进 `<输出名>_arm64.go`，只创建一次，之后由你维护。
- 汇编在短输入上更慢时自动加入长度判断，短输入仍走原来的 Go 实现。
- 每个未导出入口都必须在 ARM64 构建里有调用方，只生成不调用不算交付。

## 5. 不适用的情形

- avo 与 Sonic Native 目标按各自的生成器文档处理。
- 需要手工执行某一步时见[算子工作流](plan9-operator-workflow.md)。
- 每个包的运行记录在 `build/deliver/<包>/`，不要手改 `delivery.json`。
