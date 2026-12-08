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

1. 执行 `repo_harvester_scan.py --work-dir <WORK_DIR> --target-skill <TARGET> --workers 8`，并发扫描所有 `pending` 仓库并提取双架构 CFG/CPG。
2. 执行 `arch_pair_diff.py --work-dir <WORK_DIR> --target-skill <TARGET>`，合并全部仓库的语义指纹，输出 `corpus/global_corpus_index.json` 与 `corpus/gap_leaderboard.json`。
3. 检查高价值簇排序：优先处理“跨仓频次 >= 2 且同时具备 `amd64` + `arm64` + 纯 Go fallback”的簇，以及命中 `BACKLOG.md` 待办项的簇。

### 阶段 B：按批次提炼、门禁校验与覆盖率刷新

1. 每批从 `global_corpus_index.json` 选取 5–10 个最高价值簇，每个簇仅读取排名前 1–2 个母本仓的 `cluster_bundle.json` 进行抽象合成。
2. 对批次内所有 `staging/<asset-id>/` 运行 `asset_verify_gate.py`（建议传入远程 920B 参数完成五道完整门禁）。
3. 使用 `asset_promoter.py promote --auto-promote`（或人工审阅后 `--apply`）合入通过门禁的资产，并自动更新 `doc/source-migration/go-kunpeng-migration/` 溯源报告。
4. 重新运行 `arch_pair_diff.py --refresh-coverage`，刚合入的新算子会自动把剩余仓库中同构簇标为 `covered`，避免后续批次重复提炼。

## 3. 断点续跑与容错隔离

- 中断恢复：直接重跑同命令加 `--resume`，已处于 `scanned`、`merged` 或 `skipped` 的仓库自动跳过。
- 失败重跑：通过 `batch_queue.py status --work-dir <WORK_DIR>` 查看 `failed` 列表，排障后用 `--retry-failed` 单独重试。
- 批量回滚：若某一批自动合入后需要撤回，执行 `asset_promoter.py rollback --work-dir <WORK_DIR> --batch-id <BATCH_ID> --target-skill <TARGET>`，目标三库与溯源报告会同步恢复到该批次合入前状态。
