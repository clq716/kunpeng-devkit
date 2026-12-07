---
name: sourcecode-build-verify
description: 当需要对 Go 项目执行 amd64 与 arm64 双架构编译、全仓回归测试、排查 ARM64 编译或运行报错，或对比汇编改动前后性能时使用本 Skill（即使只问为什么 arm64 单测报错或慢了也应触发）。不适用于首次环境预检或补丁打包交付。
license: MulanPSL-2.0
compatibility: 需要 Linux/arm64 环境、目标版本 Go 与 Python 3.9+；性能对比需 benchstat。
metadata:
  author: Kunpeng DevKit
---

# 阶段 5：全仓回归与排错指南

所有构建均在 `PROJECT_ROOT="$WORK_DIR/source"` 内执行，工作缓存隔离于 `GOCACHE="$WORK_DIR/build/gocache" GOMODCACHE="$WORK_DIR/build/gomodcache"`。

## 1. 全仓库双架构回归检查（阶段 5 仅执行 1 次）

阶段 4 单内核验证先用 `go_verify_gate.py pkg --stage fast` 验正确性并跑 `screen` ABBA 快筛，仅对胜出保留内核执行 `pkg --stage full`。全仓库多包回归统一放到阶段 5 执行 1 次，分层执行避免负向标签与无 `-short` 的 `-race` 组合过多导致耗时剧增：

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

## 2. 编译/测试失败排错（两级查询 + 收敛保护）

1. 权限类错误：命中 SSH/HTTPS 鉴权失败（`Permission denied` / `403` / `Repository not found`）时，严禁搜索服务器其他目录，立即向用户询问本地仓库路径并在副本 `go.mod` 添加 `replace`。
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
4. 收敛保护：同一问题连续 3 次修复后错误摘要不变或总尝试超过 20 次时，停止自动重试并向用户报告现状请求指引。

## 3. 性能择优验收

- 对 Plan 9 性能候选，在目标鲲鹏服务器执行同进程 ABBA 对比（`entries.json` 由 `plan9_verify_entries.py scaffold` 生成，各包完成后经 `merge` 汇总到 `abba/final/results.json`）：
  ```bash
  python3 -B "$SKILL_DIR/scripts/plan9_verify_entries.py" run \
    --spec "$WORK_DIR/build/verify/abba/$PKG_SLUG/entries.json" --mode final \
    --rounds-adaptive --gomaxprocs 1 --lock-file "$WORK_DIR/build/bench.lock" \
    --output "$WORK_DIR/build/verify/abba/final/$PKG_SLUG"
  ```
- 以端到端 `benchstat` 为准（见 [plan9-operator-workflow.md](../references/plan9-operator-workflow.md) §4），确认产物为 `ELF 64-bit LSB executable, ARM aarch64`（`file <binary>`），并提示用户在 x86 机器补跑 `amd64` 运行测试。
