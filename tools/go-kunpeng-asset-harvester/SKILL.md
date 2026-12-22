---
name: go-kunpeng-asset-harvester
description: 当用户需要从本地已下载的单个或批量开源 Go 仓库中提取通用的鲲鹏 ARM64 Plan 9 资产（指令映射、内联原语、算子契约、多档 C kernel、骨架或优化范式），对比开源项目的 amd64 与 arm64 多路径汇编实现，挖掘仅有 amd64 汇编项目的算子缺口，将已完成迁移项目的有效实现脱敏回流进资产库，或在远程鲲鹏 920B（SVE）真机上批量验收新旧算子并更新资产沉淀溯源报告时使用本 Skill。不得用于直接改造业务 Go 仓库生产代码（请改用 go-kunpeng-migration）、不得用于远程拉取 Git 仓库，也不适用于 C/C++、Java 或 SQL 迁移任务。
compatibility: 需要 Python 3.9+、标准 Clang（支持 aarch64 交叉编译）与 Go 工具链；执行远程鲲鹏 920B 真机验证时需具备可达的 SSH 通道与只读私钥。
---

# Go 鲲鹏资产沉淀工作流

从本地开源 Go 项目集合或历史迁移产物中，批量提炼脱敏、可验证、即插即用的 ARM64 Plan 9 三库资产，经本地离线门禁与远程鲲鹏 920B（SVE）真机校验后，输出审查包或自动合入 `go-kunpeng-migration/assets/plan9-arm64/`，并同步更新迁移 Skill 的溯源报告。

## 必须先确认的反问清单

遇到以下任意缺失信息时，先向用户明确提问，不得猜测路径或凭据：

1. 未提供本地项目目录、本地路径清单文件、迁移工作目录，且不是存量算子真机验收模式时，询问待采集的本地目录位置。
2. 未指定目标 `go-kunpeng-migration` 路径且同仓库默认路径不存在时，询问目标迁移 Skill 根目录。
3. 需要开启远程鲲鹏 920B 真机验收但未提供主机地址或私钥路径（且未设置 `KP_ARM64_HOST` / `KP_ARM64_SSH_KEY`）时，询问连接信息；严禁把主机地址或密钥路径硬编码进仓库文件。
4. 批量运行未说明合入方式时，默认采用暂存审查模式（`stage`），除非用户明确要求 `--auto-promote` 自动合入。

## 硬约束

- 只读采集：严禁修改任何被扫描的本地开源仓库源码。
- `scripts/target_bridge.py` 通过迁移 Skill 定位独立工具 `tools/plan9-analyzer`，可用 `PLAN9_ANALYZER_HOME` 指定本地目录。使用 `prepare` 和 `analyze --save-cpg` 获取 AMD64 的 L0–L3 证据与双架构 CPG。仅有 ARM64 时通过 `plan9_api.run` 取图。
- 三库匹配、C 转汇编和上游 C 探测复用迁移 Skill 的 `plan9_match.py`、`asset_registry.py`、`c2plan9.py` 与 `upstream_c_sniff.py`，不得复制脚本。
- 资产与溯源分离：合入 `assets/plan9-arm64/` 的文件严禁出现开源项目名、仓库组织名、私有结构体偏移或 libc 依赖；“基于哪些项目沉淀了哪些资产”的台账统一写入 `doc/source-migration/go-kunpeng-migration/`。
- 先聚类后提炼：批量处理多仓时先全量执行纯脚本扫描与跨仓语义指纹聚类，每个簇只选 1–2 个母本交由模型提炼，并按 10% 局部差异四分流规则避免算子膨胀。
- 门禁阻断：候选资产未通过本地四道门禁（以及配置远程主机时的 920B 第五道真机门禁）前，严禁写入目标三库。

## 标准执行流程

### 1. 初始化本地队列或存量验收任务

- 单仓或百仓采集：调用 `python3 -B scripts/batch_queue.py init --work-dir <WORK_DIR>`，传入 `--repo-dir`、`--repos-root`（自动发现含 `go.mod` 或 `.s` 的本地子目录）或 `--repo-list`。已有任务用 `--resume` 断点续跑。
- 存量既有 38 算子真机摸底：直接跳转第 4 步，运行 `remote_arm64_verify.py --verify-existing` 并联动 `provenance_report.py` 刷新报告。

### 2. 纯脚本全量扫描、双架构对拍与跨仓聚类

1. 若执行大批量或 12 小时级长程任务，先执行 `python3 -B scripts/cluster_queue.py budget-init --work-dir <WORK_DIR> --max-hours 12 --soft-margin-minutes 20 --resume`，记录时间预算与断点状态。
2. 调用 `python3 -B scripts/repo_harvester_scan.py --work-dir <WORK_DIR> --target-skill <TARGET> --resume --workers 8`，并发扫描本地仓 `*_amd64.s`、`*_arm64.s`、纯 Go 回退、测试与上游 C/`avo` 线索，支持 `--per-repo-timeout`、`--max-asm-files` 与 `--deadline-epoch`。
3. 调用 `python3 -B scripts/arch_pair_diff.py --work-dir <WORK_DIR> --target-skill <TARGET> [--prune-cpg]`，按函数匹配三库，再做家族聚类、四类分桶和簇内 10% 差异分流。结果写入 `corpus/global_corpus_index.json`。再执行 `cluster_queue.py sync` 同步持久化簇状态。
4. `scans/<slug>/analysis/<slug>/` 保存源端证据，`matching/<slug>/` 保存迁移摘要，两者位于同一仓库扫描目录下。仅含 ARM64 时只生成图，CPG 位于 `cpg/<slug>/cpg.json`。刷新覆盖前保留 `pair_diff.json`、分析索引和迁移摘要及其索引。

### 3. 高价值簇裁剪包导出与子 Agent 合成

1. 调用 `cluster_queue.py claim` 认领排名前 K 的高价值未处理簇，再调用 `cluster_queue.py export-bundle --all-in-progress` 生成轻量的 `bundles/<cluster-id>.json`（同时针对母本目标 `.s` 文件定向抽取历史 bugfix、性能演进与回退预警等 `git_insights` 摘要，无 `.git` 历史时自动降级跳过；长程任务配合 `templates/long_run_workflow.py.tmpl` 用短生命周期子 Agent 并发合成，防止主上下文膨胀）。
2. 参考 `templates/` 脚手架将脱敏候选载荷写入 `<WORK_DIR>/staging/<asset-id>/payload/`，并在 `manifest.json` 填写来源项目、聚类指纹与差异分流类型：

- 单个指令映射增量写入 `payload/atoms/isa-mapping.csv`。
- 5–30 行无状态 C99/ACLE 操作写入 `payload/atoms/primitives/<domain>_ops.{h,json}`。
- 独立算法热函数写入 `payload/operators/<id>.json` 与 `payload/optimizations/kernels/<id>/`（必含 `scalar.c`，按 920B 能力补齐 `neon.c`/`sve.c`/`dotprod.c`/`hw_crc32.c`）。
- 外层编码/结构体不同而内层热循环一致的函数，将共性热逻辑抽为原语或子 kernel，外层框架写入 `payload/optimizations/skeletons/<id>/`。
- 语义等价但 ARM64 实现更优的候选不新增算子，标记 `variant_triage: "perf_tier_upgrade"` 作为既有算子档位升级候选。

### 4. 五道质量门禁与远程 920B 真机验收

运行总控门禁（单包传 `--staging-dir`，整批合包验证传 `--batch-work-dir <WORK_DIR>`）：

```bash
python3 -B scripts/asset_verify_gate.py \
  --batch-work-dir <WORK_DIR> \
  --target-skill <TARGET> \
  [--arm64-host <user@host> --ssh-key <key-path>]
```

门禁依次执行：
1. Shadow Registry 叠加校验（`asset_registry.py validate --strict`）与动态仓名脱敏审计（`sanitize_audit.py`）。
2. 全档位 `c2plan9.py` 编译 + `go tool asm` 校验；对 `optimizations/skeletons/` 与 `atoms/primitives/` 头文件同时执行 Clang aarch64 双档（`armv8-a` 与 `armv8-a+crc+crypto+dotprod+sve`）freestanding 编译及原语函数清单一致性校验。
3. 宿主机 `scalar.c` 差分测试与 `PROT_NONE` 边界保护页校验（可配合 `oracle_extractor.py`）。
4. Shadow Registry 路由回归必须保持既有算子零抢占，新算子正例全部命中。整核正例须提供签名、站点、内存效果和出口证据，名称只供召回。清单 `routing_test_cases` 中 `expected_operator` 为 `null` 的反例不得触发整核直用。
5. 配置 `--arm64-host` 时，由 `remote_arm64_verify.py` 在宿主机交叉编译静态 ARM64 测试包（`CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go test -c`），上传至远程 920B 执行全档位差分、`PROT_NONE` 保护页与轻量 ABBA（升级候选额外跑新旧版本 ABBA 对拍）；仅含头文件/骨架/范式而不含独立 kernel 的包在 Gate 5 标为不适用，通过前四道门禁后即可自动合入。

对既有全部存量 kernel 做远程 920B 验收时运行：

```bash
python3 -B scripts/remote_arm64_verify.py \
  --verify-existing --target-skill <TARGET> \
  --arm64-host <user@host> --ssh-key <key-path> \
  --output <WORK_DIR>/reports/existing_assets_920b_report.json
```

### 5. 暂存审查、自动合入与溯源报告同步

- 默认审查模式：`python3 -B scripts/asset_promoter.py stage --work-dir <WORK_DIR> --target-skill <TARGET>`，生成 `reports/REVIEW_SUMMARY.md` 与 `reports/harvest_metrics.json`，不改动目标三库。
- 显式合入或自动合入：执行 `asset_promoter.py promote --apply` 或 `--auto-promote`；写入前自动在 `<WORK_DIR>/rollback/<batch-id>/` 保存备份，写入后自动去重合并 `isa-mapping.csv`、同步 `BACKLOG.md`、复跑 `asset_registry.py validate --strict`，并调用 `provenance_report.py` 更新 `doc/source-migration/go-kunpeng-migration/asset-provenance-ledger.json` 与 `资产沉淀报告.md`。之后执行 `cluster_queue.py complete`、`arch_pair_diff.py --refresh-coverage`、`cluster_queue.py sync` 与 `progress` 刷新看板。
- 异常回滚：执行 `asset_promoter.py rollback --work-dir <WORK_DIR> --batch-id <batch-id> --target-skill <TARGET>`，原子恢复目标三库与溯源报告。
- 晋升复核：执行 `python3 -B scripts/promotion_report.py --target-skill <TARGET> --run <分析运行目录>`，按语料复用、实测记录与分层角色给出复核建议；分层、治理规则与四项晋升标准见[分层与晋升](references/asset-abstraction-rules.md#5-分层治理与晋升协议)。

## 异常降级规则

- 单个本地仓库目录损坏、缺少 `.s` 文件或分析器结果报 `partial` 时，记录诊断并标记该仓为 `skipped` 或 `failed`，继续处理队列中的其余仓库。
- 缺少 `clang` 或 `go` 工具链时立即中止门禁并输出缺失路径，不得跳过编译验证伪造通过结论。
- 远程 920B SSH 不可达时，阻断 `--auto-promote` 自动合入，并降级输出本地四门禁结果至 `staging/`，标明 `arm64_runtime_verified: false`。
- 路由防劫持门禁检出既有算子被抢占时，列出冲突算子与触发词，要求补充 `exclude_*` 或收窄规则，严禁强行合入。

## 按需参考文档索引

| 文档 | 何时加载 |
| --- | --- |
| `references/dual-arch-comparison-guide.md` | 需要解读 `amd64` 与 `arm64` 多路径实现差异、指令习语对齐或循环展开路数时 |
| `references/asset-abstraction-rules.md` | 准备合成候选资产、处理 10% 同族差异四分流或排查脱敏违规时 |
| `references/match-rules-authoring.md` | 编写 `operators/<id>.json` 的 `match_rules` 或修复路由抢占冲突时 |
| `references/batch-harvesting-playbook.md` | 组织几十到几百个本地开源仓库的批量采集、断点续跑与覆盖率追踪时 |
| `references/long-running-orchestration.md` | 执行 200 仓 / 12 小时无人值守任务，需要时间预算控制、熔断与子 Agent 编排时 |
| `references/remote-920b-verification.md` | 配置远程鲲鹏 920B（SVE）交叉编译测试、存量算子验收或新旧 ABBA 裁决时 |
