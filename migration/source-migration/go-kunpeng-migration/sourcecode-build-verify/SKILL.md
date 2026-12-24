---
name: sourcecode-build-verify
description: 当需要对 Go 项目执行 amd64 与 arm64 双架构编译、全仓回归测试、排查 ARM64 编译或运行报错，或对比汇编改动前后性能时使用本 Skill（即使只问为什么 arm64 单测报错或慢了也应触发）。不适用于首次环境预检或补丁打包交付。
license: MulanPSL-2.0
compatibility: 需要 Linux/arm64 环境、目标版本 Go 与 Python 3.9+；可选 benchstat 用于人工辅助对比。
metadata:
  author: Kunpeng DevKit
---

# 阶段 5：全仓回归与验收

所有构建均在工作副本 `PROJECT_ROOT="$WORK_DIR/source/<源码目录名>"` 内执行。`GOCACHE`、`GOMODCACHE` 与模块代理由门禁脚本设置，不得把 `GOMODCACHE` 手工指向空目录；需要直接运行 `go` 时，先执行 `eval "$(python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" go-env --work-dir "$WORK_DIR" --format shell)"` 载入同一套环境变量，它同时把项目 Go 放到 `PATH` 首位。

## 1. 全仓双架构回归与门禁放行（阶段 5 仅执行 1 次）

阶段 4 已按单档位完成直出与单包快速校验（`pkg --stage quick`）；全仓回归、轻量 ABBA 与整仓验收统一放在阶段 5 执行：

```bash
python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" repo \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --preflight "$WORK_DIR/reports/preflight.json" \
  --go "$PROJECT_GO"
```

脚本按 `MemAvailable` 分层设定 `-p` 并发度防 OOM（全量非 `-short` 为 `MemAvailable(GB) // 6`，`-short`/`-race` 为 `MemAvailable(GB) // 3`，上限 4 且不超过 CPU 核数）；
遇无 `--- FAIL:` 的 `signal: killed` OOM 包会自动以 `-p 1` 重试恢复（不重试真实单测失败），顺序执行：
1. `arm64` + `amd64` 全仓 `go build ./...` & `go vet ./...`；
2. `arm64` 默认配置全量非 `-race` 功能回归 `go test -count=1 -p <p> ./...`；
3. `arm64` 默认配置全仓并发竞争测试 `go test -short -race -count=1 -p <p> ./...`；
4. 自动检出的负向回退标签（如 `noasm`/`noasmtest`/`nounsafe`/`purego`）`go build/vet` + `go test -short ./...`（严禁叠加 `-race`）；
5. 用满足 `go.mod` 最低版本的旧版 `compat_go`（来自 `preflight.json`，也可用 `--compat-go` 指定或 `--no-compat-go` 关闭）执行 `env -u GOROOT` 兼容构建，并写出 `$WORK_DIR/reports/repo_gate_receipt.json`。

若要区分新增和原有的 `go vet` 诊断，在首次回归加 `--compare-baseline-vet`，见[基线对比](references/vet-baseline.md)。原有失败仍阻止交付。

测试会自行构建并加载 Go 插件时，按[插件构建](references/build-error-quickfix.md#插件构建)判断是否需要在全仓命令追加 `--race-subbuilds`。

## 2. 编译/测试失败排错（两级查询 + 收敛保护）

1. 权限类错误：命中 SSH/HTTPS 鉴权失败（`Permission denied` / `403` / `Repository not found`）时，严禁搜索服务器其他目录，立即向用户询问本地仓库路径，再按 [kunpeng-confirmed-write.md](../dependency-analysis/references/kunpeng-confirmed-write.md) 的 `state_manager.py switch` 流程切换，不要直接改 `go.mod`。
2. 第 1 级（速查表）：查 [build-error-quickfix.md](references/build-error-quickfix.md) 按关键字修复。
3. 第 2 级（案例库）：未命中时按报错类别查索引定位案例 ID 与行号范围，再按行号范围分段读取案例正文（不整份加载），并将修复记录写入 `state_manager.py fix`：
   - 通用适配：[generic-kunpeng-migration-index.md](references/migration-cases/generic-kunpeng-migration-index.md)
   - 版本兼容：[version-compatibility-index.md](references/migration-cases/version-compatibility-index.md)
   - 项目构建与环境：[project-specific-index.md](references/migration-cases/project-specific-index.md)
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" fix \
     --work-dir "$WORK_DIR" \
     --summary "<错误摘要，如 asm: wrong argument size>" \
     --root-cause "<根因，如 FP 参数对齐计算多计 4 字节>" \
     --action "<修复措施，如修正 TEXT 帧声明为 $0-36>" \
     --files "<修改文件路径>"
   ```
4. 收敛保护：以 `migration_state.json` 的 `fixes` 记录为准。同一 `summary` 累计 3 条（错误摘要未变），或 `fixes` 总条数超过 20 时，停止自动重试并向用户报告现状请求指引。

## 3. 轻量 ABBA 性能验收与整仓放行

1. 对含微基准的已改造入口统一跑 1 次轻量 ABBA（默认 `3 rounds / 50ms / budget 45s`，直接生成 `$WORK_DIR/build/verify/abba/final/results.json`；异常退化读 `feedback` 调优后至多重测 1 次）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/plan9_verify_entries.py" quick-verify \
     --tree "$PROJECT_ROOT" --go "$PROJECT_GO" \
     --candidate <pkg>:<Symbol>:<id>:<tier>:<arm64_file> \
     --output "$WORK_DIR/build/verify/abba/final"
   ```
   阶段 4 用单包交付命令时，它最后一次输出的 `quick-verify` 项已给出全部候选和基线标签，直接使用。多个入口的测试或基准面不同时，用 `--entry-tests <pkg>:<Symbol>=T1,T2` 与 `--entry-benchmarks <pkg>:<Symbol>=B1,B2` 按入口覆盖，一次跑完，不必分批再 `merge`；剥离候选文件会破坏双架构标签互斥时，用 `--baseline-tags noasmtest` 让基线行带标签并保留候选文件。仍需 `merge` 时，各输入的 `mode`、`rounds`、`benchtime` 必须一致，否则合并会被拒绝；合并结果带 `merged: true`，`spec_sha256` 仅在唯一时保留。状态里 `rounds_per_entry` 是每条目轮数，`rounds_total` 是各条目之和。
   结果带每个候选的 `regression_scope`、`segments` 与 `cutoff`：短慢长快时按[短输入与长输入](../source-migration-scan/references/plan9/plan9-short-input.md)把 `cutoff.length` 落到 Go 分派并登记 `--cutoff-applied`；全区间退化时调优后带 `--retune-of <上一轮 results.json>` 重测，`gate` 核对两轮回执后才把它降为报告里的披露项。
2. 执行 `state_manager.py gate` 放行：自动读取 `repo_gate_receipt.json`、`build/verify/abba/final/results.json`、各目标 `arm64_file` 的 `TEXT` 符号与双标签，并复核生成器溯源、`operator_id`、修复记录或 `--fix-note`、c2plan9 入口的 C 源（`build/csrc` 有 C 源或 `reports/csrc_manifest.json` 非空）与 `reports/eval_report.json`（存在时），结果写入 `migration_state.json` 的 `gate`（进入阶段 6）；`gate` 不生成交付报告。按源符号登记的入口还要有与当前 `*_arm64.s` 和 C 源一致的生成记录；同时校验 CGO 残留、待确认项与依赖切换、`SOURCE_ROOT` 未改。混合文件的真实交付与已重验查询必须互斥且覆盖全部源符号，只对真实交付逐入口核验 ABBA 实测。放行后复评必须传 `--rerun`，复评记录写入 `gate.reruns`。

`reports/eval_report.json`（`performance.vs_official.<benchmark>.geomean_mine_over_official`，几何平均）由人工实测填写、没有脚本生成：official 数字必须来自对官方 arm64 实现的实测，取不到就不写该文件并在交付回复说明，严禁编造。存在时 gate 校验 `method.protocol` 必须写明 `-benchtime` 与 `-count`、`method.official_tree` 必须给出官方实现路径、主值必须包含对照行（`geomean_mine_over_official_fastgo_rows_only` 只能作为补充列，且主值负载数不得少于它）；缺失该文件只给警告。按性能理由交付纯 Go 须三把锁齐全：`delivery_policy` 决策、候选全区间退化的回执、人工确认，见[差分预言机](../source-migration-scan/references/plan9/plan9-diff-oracle.md)。
3. 确认编译产物为 `ELF 64-bit LSB executable, ARM aarch64`（`file <binary>`），并提示用户在 x86 机器补跑 `amd64` 运行测试。
