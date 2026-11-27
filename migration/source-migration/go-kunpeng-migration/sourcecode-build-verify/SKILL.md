---
name: sourcecode-build-verify
description: Go 鲲鹏迁移的编译验证与排错子 Skill（v7）。负责双架构编译与 vet、两级错误速查与案例库排错、全量测试与性能择优收尾。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# 编译验证与循环排错指南（v7）

本指南既服务于 Phase 3（绿基线）、Phase 4（单入口 5 关验证），也负责 Phase 5 的全仓库双架构最终回归。所有构建均在 `PROJECT_ROOT="$WORK_DIR/source"` 内执行，工作缓存隔离于 `GOCACHE="$WORK_DIR/build/gocache" GOMODCACHE="$WORK_DIR/build/gomodcache"`。

## 1. 全仓库双架构回归检查

```bash
cd "$PROJECT_ROOT" || exit 1
# 1. ARM64 原生构建、vet 与全量测试（默认 + 负向回退标签）
GOOS=linux GOARCH=arm64 go build ./...
GOOS=linux GOARCH=arm64 go vet ./...
GOOS=linux GOARCH=arm64 go test -race ./...
# 若项目存在 noasmtest / purego 等负向回退标签：
GOOS=linux GOARCH=arm64 go test -tags noasmtest ./...

# 2. AMD64 交叉编译与 vet（确保未破坏 x86 兼容性）
GOOS=linux GOARCH=amd64 go build ./...
GOOS=linux GOARCH=amd64 go vet ./...
```

> 若在含多个 Go 版本的机器上切换工具链（例如用 Go 1.16.15 验证向下兼容），务必加 `env -u GOROOT` 避免宿主 `GOROOT` 泄漏。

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

对涉及 Plan 9 性能候选的入口，统一通过 `scripts/plan9_verify_entries.py run --rounds-adaptive` 在目标鲲鹏服务器执行同进程 ABBA 对比，并以端到端 `benchstat` 作为最终采纳依据（详见 [plan9-operator-workflow.md](../references/plan9-operator-workflow.md) §5）。确认最终可执行产物为 `ELF 64-bit LSB executable, ARM aarch64`（`file <binary>`），并提示用户在 x86 机器补跑 `amd64` 运行测试。
