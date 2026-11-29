---
name: sourcecode-build-verify
description: Go 鲲鹏迁移的编译验证与排错子 Skill（v7）。负责双架构编译与 vet、两级错误速查与案例库排错、全量测试与性能择优收尾。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 编译验证与循环排错指南（v7）

本指南既服务于 Phase 3（绿基线）、Phase 4（单入口 5 关验证），也负责 Phase 5 的全仓库双架构最终回归。所有构建均在 `PROJECT_ROOT="$WORK_DIR/source"` 内执行，工作缓存隔离于 `GOCACHE="$WORK_DIR/build/gocache" GOMODCACHE="$WORK_DIR/build/gomodcache"`。

## 1. 全仓库正交双架构回归检查（Phase 5 仅执行 1 次）

Phase 4 单内核闭环统一先用 `go_verify_gate.py pkg --stage fast` 快速验正确性并跑 `screen` ABBA 快筛，仅对胜出保留内核再执行 `pkg --stage full`；**全仓库多包回归统一收敛到 Phase 5 执行 1 次**，采用正交分层避免负向标签与无 `-short` 的 `-race` 相乘爆炸：

```bash
python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" repo \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --preflight "$WORK_DIR/reports/preflight.json" \
  --go "$PROJECT_GO"
```

脚本内部按 `MemAvailable` 分层设定 `-p` 并发度防 OOM（全量非 `-short` 为 `MemAvailable // 6`，`-short`/`-race` 为 `MemAvailable // 3` 且 `-short -race` 采用完整 `--timeout-sec` 避免低内存主机提前截断；若遇无 `--- FAIL:` 的 `signal: killed` OOM 包，自动以 `-p 1` 单包重试恢复并继续后续阶段，绝不重试真实单测失败），顺序执行：
1. `arm64` + `amd64` 全仓 `go build ./...` & `go vet ./...`；
2. `arm64` 默认配置**全量非 `-race` 功能回归** `go test -count=1 -p <p> ./...`；
3. `arm64` 默认配置**全仓并发竞争测试** `go test -short -race -count=1 -p <p> ./...`；
4. 自动检出的负向回退标签（如 `noasm`/`noasmtest`/`nounsafe`/`purego`）`go build/vet` + `go test -short ./...`（**严禁叠加 `-race`**）；
5. 自动从 `preflight.json` 读取（且满足 `go.mod` 最低版本要求的）旧版 `compat_go`（如 Go 1.16.15，亦可用 `--compat-go` 指定或 `--no-compat-go` 关闭）`env -u GOROOT` 验证向下兼容构建；同时写出 `$WORK_DIR/reports/repo_gate_receipt.json` 供 Phase 5 硬闸门核验。

## 2. 编译/测试失败排错（两级查询 + 收敛保护）

1. **权限类错误**：命中 SSH/HTTPS 鉴权失败（`Permission denied` / `403` / `Repository not found`）时，**严禁搜索服务器其他目录**，立即向用户询问本地仓库路径并在副本 `go.mod` 添加 `replace`。
2. **第 1 级 — 速查表**：查 [build-error-quickfix.md](references/build-error-quickfix.md) 按关键字修复。
3. **第 2 级 — 案例库**：未命中时查 `references/migration-cases/`（`generic` / `version` / `project` 索引与案例库），并将修复记录写入 `state_manager.py fix`：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" fix \
     --work-dir "$WORK_DIR" \
     --summary "<错误摘要，如 asm: wrong argument size>" \
     --root-cause "<根因，如 FP 参数对齐计算多计 4 字节>" \
     --action "<修复措施，如修正 TEXT 帧声明为 $0-36>" \
     --files "<修改文件路径>"
   ```
4. **收敛保护**：同一问题连续 3 次修复后错误摘要不变或总尝试超过 20 次时，停止自动重试并向用户报告现状请求指引。

## 3. 性能择优验收

对涉及 Plan 9 性能候选的入口，统一通过 `scripts/plan9_verify_entries.py run --mode final --rounds-adaptive --lock-file "$WORK_DIR/build/bench.lock"` 在目标鲲鹏服务器执行同进程 ABBA 对比，并以端到端 `benchstat` 作为最终采纳依据（详见 [plan9-operator-workflow.md](../references/plan9-operator-workflow.md) §5）。确认最终可执行产物为 `ELF 64-bit LSB executable, ARM aarch64`（`file <binary>`），并提示用户在 x86 机器补跑 `amd64` 运行测试。
