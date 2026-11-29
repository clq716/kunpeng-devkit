---
name: migration-summary
description: Go 鲲鹏迁移的总结报告与补丁交付子 Skill（v7）。由 scripts/state_manager.py 与 scripts/migration_workspace.py 一键汇总阶段耗时、修改清单、Plan 9 选型数据并导出 migration.patch。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Phase 5 收尾：硬闸门验收、报告渲染与补丁交付（v7.5）

**严禁中途停工并生成 `CONTINUATION_NOTES.md`，最终交付严禁使用 `migration_workspace.py patch --allow-partial` 绕过门禁**。当全仓库双架构回归通过（产出 `$WORK_DIR/reports/repo_gate_receipt.json`）后，执行以下 3 步确定性交付：

## 1. 执行完结硬闸门校验

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" gate \
  --work-dir "$WORK_DIR" \
  --project-root "$PROJECT_ROOT" \
  --source-root "$SOURCE_ROOT"
```

闸门强制校验 `required_targets` 全部结案（无 `pending`/`in_progress`）、`accel_tag_targets` 全部完成、存在且通过的 `repo_gate_receipt.json`（凡含 `migrated` 目标则缺失即阻断）、全部已迁移内核 `.abi0` & Go 1.16+ 双标签通过、无未修性能回归且原始源码只读未变；通过时按 `repo_gate_receipt.json` 精确拆分 Phase 4/5 计时并强制自动生成/刷新 `migration_summary_report.md` 与 `plan9_operator_optimization_report.md`。

## 2. 报告自动闭环与按需手动汇总

`state_manager.py gate` 通过后会自动扫描 `$WORK_DIR/build/verify` 渲染两份核心报告；如需手动重渲染或合并指定 ABBA 结果，可执行：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" render \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT"
python3 -B "$SKILL_DIR/scripts/plan9_verify_entries.py" report \
  --scan-dir "$WORK_DIR/build/verify" \
  --operator-report "$WORK_DIR/reports/plan9_operator_optimization_report.md"
```

两份报告输出路径固定为 `$WORK_DIR/reports/migration_summary_report.md` 与 `$WORK_DIR/reports/plan9_operator_optimization_report.md`。

## 3. 校验原始源码只读并自动导出全量补丁

按 [migration-workspace.md](../references/migration-workspace.md) 校验 `SOURCE_ROOT` 与起始基线逐字节一致，再省略 `--path` 自动基于 `baseline_head` 导出全量变动补丁 `$WORK_DIR/reports/migration.patch`（自动排除 `.so`/`.a`/`.o` 等二进制文件；脚本内已联动完结闸门）：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" check \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

## 4. 向用户输出最终摘要

在回复中简洁展示：
- 迁移状态、轨道（`lightweight` / `generator` / `perf-kernel`）与总耗时；
- 产物路径（`migration_summary_report.md`、`plan9_operator_optimization_report.md`、`migration.patch`）；
- 核心修改统计与实测性能变化（端到端 `benchstat`）；
- **必须执行**（如在 x86 机器对干净副本应用补丁并运行 `go test ./...`）与 **建议关注**（若实际改造了 Sonic Native 则附上鲲鹏平台限定说明；未触及则省略）。
