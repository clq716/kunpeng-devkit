---
name: migration-summary
description: Go 鲲鹏迁移全仓回归通过后的交付校验、报告生成与 migration.patch 导出（Phase 5）。不适用于迁移未完成的中途汇总。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Phase 5 收尾：交付校验、报告生成与补丁导出（v7.5）

严禁中途停工并生成 `CONTINUATION_NOTES.md`，最终交付严禁使用 `migration_workspace.py patch --allow-partial` 绕过检查。当全仓库双架构回归通过（产出 `$WORK_DIR/reports/repo_gate_receipt.json`）后，按以下步骤完成交付：

## 1. 执行交付校验

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" gate \
  --work-dir "$WORK_DIR" \
  --project-root "$PROJECT_ROOT" \
  --source-root "$SOURCE_ROOT"
```

校验目标：`required_targets` 全部结案（无 `pending`/`in_progress`）、`accel_tag_targets` 全部完成、存在且通过的 `repo_gate_receipt.json`（凡含 `migrated` 目标则缺失即阻断）、全部已迁移内核 `.abi0` 与 Go 1.16+ 双标签通过、无未修性能回归且原始源码只读未变。
通过时按 `repo_gate_receipt.json` 精确拆分 Phase 4/5 计时，并自动生成或刷新 `migration_summary_report.md` 与 `plan9_operator_optimization_report.md`。

## 2. 报告自动生成与按需重渲染

`state_manager.py gate` 通过后会自动扫描 `$WORK_DIR/build/verify` 渲染两份报告；如需手动重渲染或合并指定 ABBA 结果，可执行：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" render \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT"
python3 -B "$SKILL_DIR/scripts/plan9_verify_entries.py" report \
  --scan-dir "$WORK_DIR/build/verify" \
  --operator-report "$WORK_DIR/reports/plan9_operator_optimization_report.md"
```

两份报告输出路径固定为 `$WORK_DIR/reports/migration_summary_report.md` 与 `$WORK_DIR/reports/plan9_operator_optimization_report.md`。

## 3. 校验原始源码只读并导出全量补丁

按 [migration-workspace.md](../references/migration-workspace.md) 校验 `SOURCE_ROOT` 与起始基线逐字节一致。
再省略 `--path` 基于 `baseline_head` 导出全量变动补丁 `$WORK_DIR/reports/migration.patch`（自动排除 `.so`/`.a`/`.o` 等二进制文件；脚本内已联动 `gate` 校验）：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" check \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

## 4. 向用户输出最终摘要

交付回复必须包含以下 5 项可核对字段：
1. 迁移状态、实际运行轨道（`lightweight` / `generator` / `perf-kernel`）与总耗时（取自 `migration_summary_report.md`）。
2. 三项交付物绝对路径：`migration_summary_report.md`、`plan9_operator_optimization_report.md`、`migration.patch`。
3. 修改文件总数、新增 `*_arm64.s` 数量及实测性能变化（带单位的端到端 `benchstat` 对比数值）。
4. 必须执行的后续验证命令（例如在 x86 机器对干净副本应用补丁并运行 `go test ./...`）。
5. 条件说明：仅当实际改造并接入了 Sonic Native 时附上「Native迁移优化仅支持鲲鹏平台运行。」；未触及则省略。
