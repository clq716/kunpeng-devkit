# 200 仓 / 12 小时无人值守长程编排指南

面向连续数小时至 12 小时的大批量本地仓库资产沉淀任务，使用外层循环管理状态与预算，并用短生命周期子 Agent 隔离每次代码合成，防止长程上下文膨胀与无效重试。

## 1. 长程运行核心机制

| 机制 | 对应脚本与产物 | 作用 |
| --- | --- | --- |
| 仓库流式扫描与异常隔离 | `repo_harvester_scan.py` | `as_completed` 逐仓实时落盘，单仓分析器超时或截断文件上限均隔离记录，不中止整批 |
| 覆盖率刷新与磁盘回收 | `arch_pair_diff.py --refresh-coverage --prune-cpg` | 用 `pair_diff.json` 与已核验的迁移摘要重新匹配三库，缓存完成后可回收超大 `cpg.json`。若摘要或对应分析索引已变化，先重新扫描和配对 |
| 簇级状态机与失败熔断 | `cluster_queue.py sync` / `claim` / `complete` | 维护 `corpus/cluster_state.json`，单簇失败达到上限（默认 2 次）自动熔断为 `rejected`，超时遗留的 `in_progress` 自动回收 |
| 12 小时软硬预算 | `cluster_queue.py budget-init` / `budget-check` | 默认上限 12h，提前 20 分钟触达软截止线停止拉起新批次，仅收尾在途资产并刷新看板 |
| 裁剪数据包导出 | `cluster_queue.py export-bundle` | 为每个被认领的簇裁剪出 15–30 KB 的 `bundles/<cid>.json`，只含母本汇编片段、纯 Go 回退与邻近算子清单 |
| 批量 920B 合包门禁 | `asset_verify_gate.py --batch-work-dir` | 并发执行本地 Gates 1–4 后，把过关的所有 kernel 合并为一个静态 ARM64 包一次上传 920B（含 SSH 退避重试），再回写各包报告 |
| 单簇异常隔离与波次控制 | `templates/long_run_workflow.py.tmpl` | `run_one_worker` 用 `try/except` 隔离单簇异常避免取消同批并发；孤立半成品目录移入 `_abandoned`；`max_batches` 支持按波次分段执行 |

## 2. 标准执行流程（配合 `run_workflow` 与 `/goal`）

1. 长任务启动时可让用户使用 `/goal` 开启过夜/长程模式，外层协调者按 [templates/long_run_workflow.py.tmpl](../templates/long_run_workflow.py.tmpl) 加载 `run_workflow` 脚本（可设置 `max_batches` 如 5–8 批作为一个波次，波次间执行校验与提交后再续跑）。
2. 初始化阶段执行 `batch_queue.py init`、`cluster_queue.py budget-init --max-hours 12 --resume`、`repo_harvester_scan.py --resume --deadline-epoch <soft_deadline>` 与 `arch_pair_diff.py --prune-cpg`。
3. 提炼循环每轮只认领 5 个高价值簇并导出 `bundles/`，并行拉起独立子 Agent 合成各自 `staging/<asset-id>/`；单簇子 Agent 异常只记录为 `failed` 并触发熔断，不取消同批其他簇；子 Agent 完成后上下文立即释放。
4. 若本批存在已产出待验包，主控调用 `asset_verify_gate.py --batch-work-dir` 统一验收并由 `asset_promoter.py promote --auto-promote` 写入三库、更新 `doc/source-migration/go-kunpeng-migration/资产沉淀报告.md`。
5. 每轮结束运行 `arch_pair_diff.py --refresh-coverage`、`cluster_queue.py sync` 与 `cluster_queue.py progress`，实时更新 `reports/PROGRESS.md`。

## 3. 中断恢复与兜底

- 进程被重启或波次完成后：使用原 `--work-dir` 传入 `budget-init --resume` 与 `repo_harvester_scan.py --resume`（配合 `max_batches` 可在 `/goal` 循环中连续推进多个波次），并运行 `cluster_queue.py sync` 自动回收卡在 `in_progress` 超过 45 分钟的簇。
- 触达软截止线后：停止继续 `claim`，完成当前批次门禁合入与远端 `/tmp/kp-verify-*` 清理，最后运行 `cluster_queue.py progress` 输出 `reports/PROGRESS.md`。
