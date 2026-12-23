---
name: migration-summary
description: 当 Go 项目全仓双架构回归与验收已通过，需要生成迁移总结与算子报告、导出干净补丁并向用户交付时使用本 Skill（即使只说收尾出报告和 patch 也应触发）。不适用于迁移尚未完成的中途汇总。
license: MulanPSL-2.0
compatibility: 需要 Python 3.9+、git 及已完成回归验证的隔离工作目录。
metadata:
  author: Kunpeng DevKit
---

# 阶段 6：报告、补丁与交付

交付硬约束（不生成 `CONTINUATION_NOTES.md`、不使用 `--allow-partial`）见主 `SKILL.md` 基本原则 7。`migration_state.json` 带 `partial_bypass` 记录时，`phase --phase 6 --event end` 会拒绝闭合。
前置条件：阶段 5 已执行 `state_manager.py gate` 并通过（验收结果写入 `migration_state.json` 的 `gate`）。

## 1. 生成交付报告

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" render \
  --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
  [--followup "<必须执行项>"] [--attention "<建议关注项>"]
```

`render` 在存在迁移目标（`required_targets` 非空）时会重跑门禁校验，未通过直接拒绝；随后写出三份文件：

| 文件 | 内容 |
| :--- | :--- |
| `reports/migration_summary_report.md` | 十二节总结报告（见第 4 节） |
| `reports/user_decisions.md` | 阶段 3 逐条用户决策 |
| `reports/plan9_operator_optimization_report.md` | 算子候选、同入口实测、算子库匹配情况、待验证汇总 |

`--followup` 与 `--attention` 可重复传入，幂等写入 `migration_state.json` 的 `delivery`，用于补充脚本无法推导的人工项。

## 2. 导出补丁

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
```

脚本先校验 `SOURCE_ROOT` 与起始基线逐字节一致，再导出 `$WORK_DIR/reports/migration.patch`（自动排除 `.so`/`.a`/`.o` 等二进制文件，二进制改动写入 `reports/binary_files.txt`），并联动门禁校验；门禁未通过时直接阻断。

## 3. 闭合阶段 6 并刷新报告

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 6 --event end
python3 -B "$SKILL_DIR/scripts/state_manager.py" render --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" --allow-late-render
```

`phase --phase 6 --event end` 会校验 `migration_summary_report.md` 与 `migration.patch` 已存在，缺一即报错；闭合后用 `render --allow-late-render` 写入实际耗时，刷新时间记入 `delivery.late_render`。

## 4. 报告结构（脚本渲染，禁止手写）

`migration_summary_report.md` 由 `state_manager.py render` 确定性生成，共十二节：

1. 重要提示与建议：必须执行 / 性能退化披露（调优重测后仍全区间退化的候选，按严格汇编模式交付）/ 建议关注 / 本次迁移产出。
2. 各阶段执行时长：阶段 1–6 逐行加合计行；未闭合的阶段显示「进行中」。
3. 待验证与未实测项：非 arm64 主机、缺 repo 回执、缺 `compat_go`、未 profile 目标、ABBA 待验证与功能失败、未知待验证依赖、x86 运行测试未执行。
4. 关键决策与用户确认。
5. 强制迁移目标清单：行数、CPU 占比、路线、选定 ISA、编译/算子、ABI0、双标签、状态。
6. Plan 9 入口迁移与优化选型明细。
7. 修改文件清单（路径 / 改动 / 修改点描述 / 修改原因 / 来源）、修改统计、未纳入 patch 的二进制改动。
8. 修复记录。
9. 依赖切换（阶段 3）。
10. 迁移过程摘要：每阶段关键结果与数据来源。
11. 编译与验证命令、编译产物：命令取回执 `steps[].cmd` 实际值；产物路径如实标注，无法确认写「未记录」，严禁拼装命令。
12. 相关文件路径索引。

## 5. 向用户输出最终回复（固定结构）

交付回复必须按以下结构输出，完整明细留在报告文件里：

```text
================ 鲲鹏迁移完成 ================
状态：<阶段 5 验收通过>   总耗时：<XX分XX秒>（6 个阶段）

【各阶段时长】（耗时取报告「二、各阶段执行时长」）
- 1 环境检测与准备：<XX分XX秒>
- 2 依赖分析与静态兼容性评估：<XX分XX秒>
- 3 汇总待确认项与条件确认：<XX分XX秒>
- 4 源码适配与按包优化：<XX分XX秒>
- 5 全仓回归与验收：<XX分XX秒>
- 6 报告、补丁与交付：<XX分XX秒>

【产物】
- 总结报告：$WORK_DIR/reports/migration_summary_report.md
- 算子优化报告：$WORK_DIR/reports/plan9_operator_optimization_report.md
- 用户决策记录：$WORK_DIR/reports/user_decisions.md
- 迁移 patch：$WORK_DIR/reports/migration.patch
- 原始源码校验：<与本轮起始基线一致>
- 编译命令：<取自 repo_gate_receipt.json 的实际命令>
- 编译产物路径：<实际路径或「未记录」>

【修改统计】
- 修改文件 <N> 个：源码 <N> / Go 汇编 <N> / 构建配置 <N> / 其他 <N>
- 新增 *_arm64.s <N> 个，修复记录 <N> 条

【必须执行】
- [ ] <逐条列出报告「必须执行」段>

【建议关注】
- <逐条列出报告「建议关注」段，无则省略本段>

【本次迁移产出】
- kunpeng_confirmed.md 新增登记：<依赖名>
- 修复记录条数 / 全仓回归步骤数 / 最终编译状态 / 编译方式
================================================
```

条件说明：仅当本次确有 Native 改造、重生成或集成时附上「Native迁移优化仅支持鲲鹏平台运行。此说明仅针对本次新增或更新的 arm64 Native 优化路径，原有 x86 分支保持原来的运行支持范围。」；仅识别依赖或准备工具不触发。

## 6. 快速检查清单

- [ ] 阶段 5 `state_manager.py gate` 已通过，`migration_state.json` 的 `gate.passed` 为 true
- [ ] 每个交付入口都必须有满足容差的 final 实测，核对包、交付名、胜选档位与 `selected_isa`。逐入口重读 `entry` 指定的原始回执，未指定时才查 `build/verify/abba/final/results.json`。不得跨入口套用分派或豁免；按性能理由交付纯 Go 的 `perf-justified-pure-go` 入口除外，改为核对三把锁与报告披露
- [ ] `render` 已生成三份报告，且报告含「必须执行」「建议关注」「待验证与未实测项」三段
- [ ] 报告「各阶段执行时长」含阶段 1–6 与合计行，阶段 6 已闭合不再显示「进行中」
- [ ] 编译命令取自回执实际值，产物路径无法确认时写「未记录」
- [ ] `migration.patch` 已生成，`binary_files.txt` 已记录二进制改动
- [ ] 原始源码与本轮起始基线核对一致，补丁在副本基线可应用
- [ ] 算子优化报告含「算子库匹配情况」「资产沉淀缺口（四分桶提示）」与「待验证汇总」章节
- [ ] 已按第 5 节固定结构向用户输出最终回复
