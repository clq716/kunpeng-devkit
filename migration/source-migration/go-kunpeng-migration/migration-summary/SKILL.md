---
name: migration-summary
description: Go 鲲鹏迁移的总结报告与补丁交付子 Skill（v7）。由 scripts/state_manager.py 与 scripts/migration_workspace.py 一键汇总阶段耗时、修改清单、Plan 9 选型数据并导出 migration.patch。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Phase 5 收尾：报告渲染与补丁交付（v7）

当全仓库双架构回归通过后，执行以下 3 步确定性交付（不再手工拼抄零散日志）：

## 1. 一键渲染迁移总结报告

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 5 --event end
python3 -B "$SKILL_DIR/scripts/state_manager.py" render \
  --work-dir "$WORK_DIR" \
  --project-root "$PROJECT_ROOT"
```

输出路径：`$WORK_DIR/reports/migration_summary_report.md`。若本次生成了 `plan9_verify_entries.py` 性能结果，同步渲染算子优化报告：

```bash
python3 -B "$SKILL_DIR/scripts/plan9_verify_entries.py" report \
  --spec "$WORK_DIR/reports/entry-run/results.json" \
  --operator-report "$WORK_DIR/reports/plan9_operator_optimization_report.md"
```

## 2. 校验原始源码只读并导出补丁

按 [migration-workspace.md](../references/migration-workspace.md) 校验 `SOURCE_ROOT` 与起始基线逐字节一致，再将本轮改动导出为 `$WORK_DIR/reports/migration.patch`（自动排除 `.so`/`.a`/`.o` 等二进制文件）：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" check \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR" --path <相对改动文件1> --path <相对改动文件2>
```

## 3. 向用户输出最终摘要

在回复中简洁展示：
- 迁移状态、轨道（`lightweight` / `generator` / `perf-kernel`）与总耗时；
- 产物路径（`migration_summary_report.md`、`plan9_operator_optimization_report.md`、`migration.patch`）；
- 核心修改统计与实测性能变化（端到端 `benchstat`）；
- **必须执行**（如在 x86 机器对干净副本应用补丁并运行 `go test ./...`）与 **建议关注**（若实际改造了 Sonic Native 则附上鲲鹏平台限定说明；未触及则省略）。
