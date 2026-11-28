---
name: source-migration-scan
description: Go 鲲鹏迁移的源码适配与热点优化子 Skill（v7）。按 preflight.json 条件执行 DevKit 扫描（仅 CGO/C/C++），完成构建配置、build tags 互斥修复、生成器路线分流及 Plan 9 汇编优化接入。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Phase 3 & 4：源码适配与热点优化（v7）

所有修改均在隔离副本 `PROJECT_ROOT="$WORK_DIR/source"` 中执行，`SOURCE_ROOT` 全程只读，且必须保持 `amd64` / `arm64` 双架构兼容。

## 1. 条件执行 DevKit 扫描（仅 CGO / C / C++ 触发）

* 读取 `$WORK_DIR/reports/preflight.json` 的 `project.routing.devkit_required`：
  - **`false`（纯 Go + Plan 9 汇编）**：**直接跳过 DevKit 扫描**（DevKit 对 Plan 9 汇编零覆盖），由 Go 工具链 + `plan9-cfg/brief.py` 接管。
  - **`true`（含 CGO / `.S` / 独立 C/C++）**：运行 DevKit 扫描（`-s go,c,c++,asm`），按报告的 Rule 项逐条适配 CGO intrinsics（`neon` / `ksl` / `disable`）与内联汇编（详见 [generic-kunpeng-migration-cases.md](../sourcecode-build-verify/references/migration-cases/generic-kunpeng-migration-cases.md)）；缺失 DevKit 时参见 [devkit-download.md](references/devkit-download.md)。

## 2. 生成器来源分流（优先于手写 Plan 9）

* **Sonic Native**：按 [native-loader-migration.md](references/native-loader-migration.md) 仅通过 `asm2arm_tool` 生成并接入 NEON / 按需 SVE 产物，不手改生成物。
* **`avo` 生成源**：若 `preflight.json` 显示 `has_real_arm64_codegen == true` 且 Phase 2 选定 `avo` 路线，按 [avo-generation.md](references/avo-generation.md) 使用 arm64 生成分支重新生成（注意检查上游性能优化标志）；否则直接进入第 4 节 Plan 9 闭环。

## 3. 构建配置与 Build Tags 互斥修复（打通绿基线）

1. **构建配置**：按需补齐 `Makefile` / `.bazelrc`（`--platforms=@io_bazel_rules_go//go/toolchain:linux_arm64`）或 Blade（确保支持 arm64，建议 `>= 3.0`）。
2. **修复纯 Go 加速标签（`missing_arm64_accel_files`）**：对 `preflight.json` 检出的小端/非安全纯 Go 加速文件（例如 `internal/le/unsafe_enabled.go` 及其对照禁用文件只列了 `amd64 || ppc64le || riscv64` 却漏了 `arm64`），同步补入 `arm64` 并调用 `state_manager.py accel-tag --status done` 销账。
3. **负向标签互斥（强制）**：
   - 依据 `preflight.json` 的 `build_tags` 清单，新增 `*_arm64.go` / `*_arm64.s` 时若包内存在 `noasmtest`/`purego`/`noasm` 兜底文件，实现文件必须写成双兼容头 `//go:build arm64 && !noasmtest` + `// +build arm64,!noasmtest`；
   - 将旧式裸 `!amd64` 兜底升级为 `(!amd64 && !arm64) || noasmtest`；
   - 若项目曾用 `!arm64` 整体禁用 arm64，逐文件剥离纯 Go 文件中的 `!arm64`，保留范围外 OS 约束（如 `darwin/arm64`）。
4. **快速互斥核查**：
   ```bash
   GOOS=linux GOARCH=arm64 go build ./...
   GOOS=linux GOARCH=arm64 go build -tags noasmtest ./...
   GOOS=linux GOARCH=amd64 go build ./...
   ```

## 4. Plan 9 汇编迁移与优化（无人值守按热度队列推进）

绿基线通过后：
- **`lightweight` 轨**：直接完成少量无纯 Go 回退的标量/运行时汇编（参考 [go-plan9-asm-amd64-to-arm64-reference.md](references/plan9/go-plan9-asm-amd64-to-arm64-reference.md) 与 `scripts/isa_lookup.py`），销账 `required_targets` 后进入 Phase 5 回归。
- **`perf-kernel` 轨**：先跑端到端 benchmark + `-cpuprofile`，执行 `state_manager.py prioritize --auto-prune-cold` 自动将 `< hot_threshold`（默认 `5%`）且已有纯 Go 回退的冷入口标为 `pure-go-verified`，剩余热点按热度降序排列；随后按 [plan9-operator-workflow.md](../references/plan9-operator-workflow.md) 通过 `state_manager.py next-batch` + `migration_workspace.py wt-add/wt-merge` 按包并行推进独立 Worker（单包由 `go_verify_gate.py pkg` 验证，`bench.lock` 串行测速）直至全部结案。

## 5. 残留检查

涉及 CGO 时确认无未隔离的 `_mm*`/`__m128`/`__m256`/`__m512` 与 `__asm__` 残留；所有非 CGO Go 包目录下不得遗留 `.c` 源码文件（C 源码统一存放于 `$WORK_DIR/build/csrc/`）。
