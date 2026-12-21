# 本地百仓批量采集与断点续跑手册

面向本地已下载的几十至几百个开源 Go 仓库，按“先全量低成本扫描聚类，后高价值簇分批提炼合入”执行，控制模型开销并避免重复造轮子。

## 1. 准备本地目录队列

`batch_queue.py` 仅读取本地路径，不执行任何 Git 网络操作，支持三种输入：

```bash
# 方式 1：扫描本地父目录下的全部 Go 仓库子目录
python3 -B scripts/batch_queue.py init --work-dir <WORK_DIR> --repos-root /path/to/local-go-repos --max-depth 2

# 方式 2：传入本地路径清单文件（TXT 每行一个目录，或 JSON/CSV）
python3 -B scripts/batch_queue.py init --work-dir <WORK_DIR> --repo-list /path/to/repos.txt

# 方式 3：单仓模式
python3 -B scripts/batch_queue.py init --work-dir <WORK_DIR> --repo-dir /path/to/one-repo
```

## 2. 两阶段执行节奏

### 阶段 A：纯脚本全量扫描与跨仓聚类（零模型消耗）

1. 执行 `cluster_queue.py budget-init --work-dir <WORK_DIR> --max-hours 12 --resume` 初始化或延续时间预算。
2. 执行 `repo_harvester_scan.py --work-dir <WORK_DIR> --target-skill <TARGET> --resume --workers 8`，流式扫描 `pending` 仓库并隔离超时仓。
3. 执行 `arch_pair_diff.py --work-dir <WORK_DIR> --target-skill <TARGET> --prune-cpg`，生成 `corpus/global_corpus_index.json` 并按需回收大体积 `cpg.json`，随即执行 `cluster_queue.py sync` 持久化簇状态。

### 阶段 B：按批次认领、批量门禁与秒级覆盖率刷新

1. 每批调用 `cluster_queue.py claim` 认领 5 个高价值簇并运行 `export-bundle --all-in-progress`，生成轻量 `bundles/<cid>.json` 交由子 Agent 独立合成。
2. 对本批全部 `staging/` 执行 `asset_verify_gate.py --batch-work-dir <WORK_DIR>`（通过 Gates 1–4 的 kernel 自动合包一次上传 920B）。
3. 使用 `asset_promoter.py promote --auto-promote`（或人工审阅后 `--apply`）合入通过门禁的资产，并调用 `cluster_queue.py complete` 更新成功或失败熔断状态。
4. 运行 `arch_pair_diff.py --refresh-coverage`（读取 `pair_diff.json` 和对应迁移摘要，核验索引后重算）、`cluster_queue.py sync` 与 `progress` 刷新 `reports/PROGRESS.md`。

## 3. 断点续跑与容错隔离

- 中断恢复：直接重跑同命令加 `--resume`，已处于 `scanned`、`merged` 或 `skipped` 的仓库自动跳过。
- 失败重跑：通过 `batch_queue.py status --work-dir <WORK_DIR>` 查看 `failed` 列表，排障后用 `--retry-failed` 单独重试。
- 批量回滚：若某一批自动合入后需要撤回，执行 `asset_promoter.py rollback --work-dir <WORK_DIR> --batch-id <BATCH_ID> --target-skill <TARGET>`，目标三库与溯源报告会同步恢复到该批次合入前状态。
