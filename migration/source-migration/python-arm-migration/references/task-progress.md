# 可见 TODO 与任务恢复

## 1. 先展示进度

读取 SKILL 入口后立即展示六阶段 TODO，再开始环境准备、安装和下载。宿主有 TODO 工具时实际调用；没有或无法显示时，直接输出六行 Markdown 清单，不能只写进度文件。task-status 输出或工具结果若在界面折叠，仍须用会话中的 Markdown/简短状态说明让用户看到当前进度。阶段名称以对应 Skill 的六阶段表为准。

任务尚未建立时先在会话展示；PHP prepare 前不得为了状态记录提前创建 WORK_DIR。任务建立后使用 task-status 保存结构化状态，现有 Python progress.md / PHP reports/analysis.md 仅保存决定和证据链接，不再增加长篇进度文档。

```bash
ai-migration python-arm-migration task-status --work-dir "$WORK_DIR" --phase 1 --state completed \
  --action '工作副本和任务路径已核对' --next '检查项目与目标环境'
ai-migration python-arm-migration task-status --work-dir "$WORK_DIR" --phase 2 --state in_progress \
  --action '检查目标环境与扫描范围' --next '复核当前阶段发现项'
ai-migration python-arm-migration task-status --work-dir "$WORK_DIR"
```

## 2. 更新规则

- task-status 只记录和展示 Agent 选择的阶段，不执行迁移、不根据 scan/lint 命令名猜阶段。状态为 pending/in_progress/completed/waiting/not_applicable；记录在 reports/task-status.json，包含任务身份、当前阶段/动作、下一步和更新时间。
- 阶段切换、等待用户、新增修复或恢复任务时同步宿主 TODO、会话说明和 task-status。检查未执行不能因已生成最终报告就全部打勾；某阶段缺条件时保留 waiting，其他独立阶段可继续并如实显示。
- 长构建用 [build-job](long-builds.md) 和宿主异步会话，工具内部每 60 秒采样，不逐条送入模型。优先宿主可见进度/完成通知；没有原生通知时，稳定构建每 5 分钟一份合并状态，阶段变化、完成、失败即时说明。遵守宿主单次等待限制并续用同一会话，不循环重开 sleep/tail/ps（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 4 条）。只说明阶段、当前动作、必要事实和下一步，不额外计时或统计用量，不编造百分比，不反复重画 TODO，也不为刷新时间戳反复调用 task-status。
- 恢复时先读取 task-status、过程记录和实际进程/文件，恢复会话 TODO；失效或未完成的动作按真实情况更新，不重置已有全部阶段。
- 状态文件损坏或身份不符时报告错误，从实际记录重建；不能悄悄覆盖另一任务。新任务使用新目录，原有任务仅在用户明确续作时沿用。

## 3. root 入口与工具复用

默认在 root 登录会话直接完成流程，不要求创建普通账号、不自动 runuser/su，也不因 UID=0 认定环境失败。仍记录 UID/账号、系统、目标解释器和 ABI；非目标主机、架构/版本不匹配等条件照常核验。

先复用已验证可用的工具 Python、工具 venv 与 DevKit，只补齐缺少的组件，不因新任务重建或搬移已有工具环境。项目运行/构建依赖仍放在任务环境，原项目只读；源码 hook、构建和依赖探针按已审阅方案限制系统写入和网络。root 身份不扩大固定版本、系统变更和代码执行的授权范围。
