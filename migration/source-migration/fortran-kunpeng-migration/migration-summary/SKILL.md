---
name: migration-summary
description: 当 Fortran 项目已完成全仓构建、测试与数值回归验收，需要生成迁移总结报告、导出干净补丁并按验证等级向用户交付时使用本 Skill（仅说收尾出报告与 patch 也触发）。不适用于尚未完成验收的中途汇报。
license: MulanPSL-2.0
compatibility: 需要 Python 3.9+、git 与已通过 gate 检查的隔离工作目录。
metadata:
  author: Kunpeng DevKit
---

# 阶段 6：报告、补丁与交付

前置条件：阶段 5 已运行 `state_manager.py gate` 且 `gate.passed == true`。严禁带 `--allow-partial` 闭合阶段 6。

## 1. 生成报告与导出补丁

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" render \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  [--followup "<必须执行项>"] [--attention "<建议关注项>"]
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 6 --event end
python3 -B "$SKILL_DIR/scripts/state_manager.py" render --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT"
```

## 2. 交付输出格式（严禁虚报未验证等级）

```text
================ Fortran 鲲鹏迁移完成 ================
状态：<验收通过>   验收等级：<L1_build | L2_test | L3_numeric>

【产物】
- 总结报告：$WORK_DIR/reports/migration_summary_report.md
- 用户决策记录：$WORK_DIR/reports/user_decisions.md
- 规则发现项台账：$WORK_DIR/reports/findings_report.md
- 迁移补丁：$WORK_DIR/reports/migration.patch
- 原始源码校验：<与本轮起始基线一致>

【必须执行】
- [ ] <取自报告「必须执行」段>

【未验证提示与兼容放宽开关】
- <若未执行 L2/L3 或使用了 waivers，必须在此如实列出>
=======================================================
```
