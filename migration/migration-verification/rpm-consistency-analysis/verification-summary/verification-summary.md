# 阶段 6：验证总结报告

本阶段汇总整个验证过程，生成结构化总结报告，并输出各阶段执行时长。

**执行方式**：作为 rpm-consistency-analysis 主 Skill 的阶段 6 子 Skill 调用，由主 agent 直接执行（不拉起子 agent）。

**前置条件**：阶段 5 已完成（全部包处理完毕，或用户选择中止/跳过剩余包）。

**输入参数**：

本子 Skill 接收以下三个路径/来源变量作为输入：

- `<源 RPM 仓库 URL 或本地 RPM 目录绝对路径>` -> `PACKAGE_SOURCE`
- `<工作目录绝对路径>` -> `WORK_DIR`
- `<skill目录绝对路径>` -> `SKILL_DIR`（rpm-consistency-analysis skill 目录）

- `REPORTS_DIR`：从 `migration-state.json` phase 2 的 `detail.reports_dir` 读取，缺省为 `$WORK_DIR/reports/batch_1`。

---

# 使用流程

## 1. 收集各阶段执行时长

读取 `$WORK_DIR/migration-state.json`，`timeline[]` 按阶段原编号 1-6 记录全部阶段的 `start_time` / `end_time`。对每个阶段：时长 = `end_time` - `start_time`；对应 phase 的 `status` 为 `aborted` 时标注「未完成」。

| 阶段 | 描述 | 开始时间 | 结束时间 | 时长 |
|------|------|---------|---------|------|
| 1 | 环境检测与准备 | <时间> | <时间> | <XX分XX秒> |
| 2 | 包清单获取与依赖分析 | <时间> | <时间> | <XX分XX秒> |
| 3 | 用户确认 | <时间> | <时间> | <XX分XX秒> |
| 4 | RPM 安装与功能测试 | <时间> | <时间> | <XX分XX秒> |
| 5 | 失败分析与用例补充循环 | <时间> | <时间> | <XX分XX秒> |
| 6 | 验证总结报告 | <时间> | <时间> | <XX分XX秒> |
| **合计** | | | | <总时长> |

## 2. 生成汇总报告

```bash
export OE_WORK_DIR="$WORK_DIR" OE_REPORTS_DIR="$REPORTS_DIR"
cd "$SKILL_DIR/scripts"
python3 gen_summary.py --out "$WORK_DIR/reports/report_summary.md"   # 汇总当前批次目录 → $WORK_DIR/reports/report_summary.md
python3 gen_summary.py --dir "$REPORTS_DIR" --out "$WORK_DIR/reports/report_summary.md"   # 显式指定批次目录
```

> 两份最终展示产物（`report_summary.md`、`verification_summary_report.md`）都生成在 `$WORK_DIR/reports/` 下，不再复制到其他目录。汇总报告位于批次目录的上一级，其中指向逐包报告的链接为相对路径 `batch_<N>/report_<包名>.md`；对应报告文件不存在时显示「（缺少报告）」，不会产生失效链接。

`report_summary.md` 内容：

- **环境信息表**：时间/源OS/目标OS/内核/架构/RPM 版本/包来源（源仓库 URL 或本地目录）/安装与测试方式；
- **总体结论**：安装成功数、功能通过/部分/失败数；
- **全量汇总表**：序号/包名/版本/架构/类别/安装结果/安装耗时/用例总数/通过/失败/通过率/总体结论（按包名字母序，含跳转链接 `batch_<N>/report_<name>.md`）；
- **安装失败清单**（含根因摘要）、**跳过验证清单**（按原因列出源码包/调试包/核心系统类库）、**通过清单**；
- **逐包详情**（在各 `report_<包名>.md` 中）：RPM 元数据 + 主要依赖 + 安装输出摘要 + 功能测试用例表（用例/命令/结果/耗时/输出摘要）。

若某阶段文件缺失，可基于本次验证上下文补充，但不得编造数据；无法确认时标注「未执行」。

## 3. 生成总结报告

整合以下内容为一份 Markdown 报告，保存到 `$WORK_DIR/reports/verification_summary_report.md`（与 `report_summary.md` 同目录）。报告中如引用逐包验证报告，链接同样写成相对路径 `batch_<N>/report_<包名>.md`，不得使用绝对路径或省略 `batch_<N>/` 前缀：

```
# RPM 跨版本兼容性验证总结报告
## 1. 任务信息      （task_id / 源版本 → 目标版本 / 包来源 / 验证方式 / 验证范围）
## 2. 各阶段执行时长 （第 1 节表格）
## 3. 总体结论      （计划验证数 / 安装成功 / 功能通过·部分通过·失败 / 跳过）
## 4. 失败分析汇总  （真实兼容性问题清单 + 根因，取自 failure_analysis.md）
## 5. 用例补充记录  （新增用例的包与用例数、重跑后结果）
## 6. 跳过验证清单  （按原因）
## 7. 重要提示与建议
```

**重要提示与建议**提取来源：

| 来源 | 提取内容 |
|---|---|
| 阶段 1 环境报告 | 未处理的验证目标环境问题（如缺少工具）、`key_auth` 公钥写入说明 |
| 阶段 2 包计划报告 | `catalog.json` 缺失导致用例退化、命中核心类库依赖提示的包 |
| 阶段 3 用户决策 | 用户选择跳过的包与原因 |
| 阶段 5 失败分析 | 仍未通过的真实兼容性问题、需人工复核的包 |
| 验证目标状态 | 成功安装的包仍保留在验证目标上（未卸载），如需复用环境请自行清理或重置 |

---

## 4. 输出要求（硬性约束）

报告生成后，必须按以下结构向用户输出最终回复。这是用户看到的验证收尾信息，**不得省略关键段、不得自由发挥**；完整明细落报告文件，终端只给摘要 + 路径。

```
================ RPM 兼容性验证完成 ================
状态：<全部通过 / 存在未通过包 / 用户中止>   总耗时：<XX分XX秒>（6 个阶段）

【各阶段时长】
- 1 环境检测与准备：<XX分XX秒>
- 2 包清单获取与依赖分析：<XX分XX秒>
- 3 用户确认：<XX分XX秒>
- 4 RPM 安装与功能测试：<XX分XX秒>
- 5 失败分析与用例补充循环：<XX分XX秒>

【验证结果】
- 计划验证 <N> 个包：安装成功 <N>，功能通过 <N> / 部分通过 <N> / 失败 <N>；跳过 <N>（源码包 <N> / 调试包 <N> / 核心系统类库 <N>）
- 仍未通过：<包名...>（根因见总结报告第 4 节）

【产物】
- 总结报告：$WORK_DIR/reports/verification_summary_report.md
- 汇总报告：$WORK_DIR/reports/report_summary.md
- 逐包报告与原始 JSON：$REPORTS_DIR/
- 失败分析：$WORK_DIR/reports/failure_analysis.md

【建议关注】
- 成功安装的包仍保留在验证目标上，未做卸载
- <真实兼容性问题包> 建议反馈给包维护方或在目标 OS 重新构建
- 无则省略本段
================================================
```

**填充说明**：
- 各段数据来源：各阶段时长←第1节；验证结果←`report_summary.md` 总体结论；仍未通过←`failure_analysis.md`；产物路径←第 2-3 节。
- 某阶段因人工介入未正常结束（对应 phase `status` 为 `aborted`），【各阶段时长】对应行标注「未完成」。
- 各段无内容则省略该段，不留空壳。

## 5. 快速检查清单

- [ ] `migration-state.json` 已读取，`timeline[]` 各阶段时长已计算
- [ ] `gen_summary.py --out` 已生成 `$WORK_DIR/reports/report_summary.md`
- [ ] 失败分析、用例补充记录、跳过清单已从各阶段报告提取
- [ ] 总结报告已生成并保存到 `$WORK_DIR/reports/verification_summary_report.md`
- [ ] 两份报告中所有指向逐包报告的链接均为 `batch_<N>/report_<包名>.md`，且目标文件存在、无「（缺少报告）」以外的失效链接
- [ ] 已按「输出要求」向用户输出最终回复：状态 / 各阶段时长 / 验证结果 / 产物 / 建议关注
