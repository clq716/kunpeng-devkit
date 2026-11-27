---
name: php-arm-migration
description: 将 Linux x86_64 PHP 项目迁移到鲲鹏 ARM64，分析 Composer、扩展、FFI、原生文件和构建配置，修改工作副本并验证依赖、语法与适用构建。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
  version: 1.11.0-dts
---

# PHP 鲲鹏 ARM64 源码迁移

## 1. 职责与范围

**先展示六阶段 TODO，再执行环境准备。** 宿主有 TODO 工具就实际调用；没有或未显示时立即输出六行 Markdown。阶段切换、等待、修复、恢复及时更新；无原生通知时稳定长构建每 5 分钟更新，完成/失败即时提醒，详见[进度与 root 执行](references/task-progress.md)。

Agent 负责六阶段编排、调用关系分析、依赖选择、修改和验证。本阶段完成源码与依赖适配，以及适用的语法、安装、打包和原生构建验证；应用启动、业务及性能测试按后续任务开展。

实际迁移不采集、汇总或估算性能、阶段耗时、token 消耗和费用，不制作相应统计文件。过程记录与报告聚焦迁移改动、验证结果、人工事项位置和证据；工具用于超时、进程身份及恢复的内部状态照常维护。

原项目只读，只改工作副本；保留 PHP/依赖版本和锁约束，不任意升级、忽略平台要求或猜测 ABI。Agent 先完成获准可执行的修改、获取、替换和构建，不因 .so/C 扩展类型直接转人工。缺组件时按[组件获取与安装](references/component-installation.md)查清具体方案、沿用授权或集中确认，实际安装、验证并继续独立工作。系统变更按确认范围提权；项目依赖、hooks 和源码构建默认由 root 在任务范围内执行，源码执行按已审阅方案隔离网络，默认禁用未批准的生命周期脚本/插件。

## 2. 全局规则（各阶段通用）

以下四条规则贯穿全部阶段，各参考文档只做一句话提示并引回本节，不再重复完整阐述。

1. **不统计性能、耗时、token 和费用**：不新增 performance.json 或统计章节，不读取会话数据库做用量分析；过程记录与报告聚焦迁移改动、验证结果、人工事项位置和证据。工具自动维护的时间戳、超时及恢复状态仅用于执行控制，不要求 Agent 另行计时或整理统计。
2. **单一最终报告**：只用 `render-report --work-dir DIR --input PATH` 从核实后的 `delivery-summary.json` 同源生成 `output/migration-report.md`，不另写第二套结论；`reports/analysis.md` 为过程记录。报告内容与交付数据指纹、证据链接一致后再完成阶段 6。
3. **不因原生类型直接转人工**：`.so`/C 扩展等原生组件先调查匹配的 ARM64 上游发行物或获准源码重建，由 Agent 实际完成并验证；调查后确需专项适配或供应商材料时，按[交付说明](references/reporting.md)给出准确位置和调查依据。
4. **长构建低频会话更新**：稳定时无原生通知每 5 分钟提供一份合并状态，阶段变化、完成、失败即时说明；不循环重开 sleep/tail/ps，遵守宿主单次等待限制并续用同一会话，详见 [build-job 助手](references/long-builds.md)。

## 3. 工作目录约定

任务根默认 `/opt/kunpeng-migration/source-migration/php-arm-migration/tasks`，用户指定位置优先。TASK_ID 为 `<源码目录名>-<YYYYMMDD-HHMMSS>`，重名追加数字；SOURCE_ROOT 与 WORK_DIR 不得相互包含；PROJECT_ROOT 位于 WORK_DIR/source/ 内，与原项目分离。

- prepare 一次创建新 WORK_DIR 和 `source/<源码目录名>/`；执行前不要创建 WORK_DIR。变量示例见[准备与工具](references/preparation-and-tools.md)。
- `reports/` 保存完整检查证据；`output/` 保存 migration-report.md、migration.patch、build-artifacts；downloads/build/logs/backups 分别保存制品、暂存、日志和备份。
- prepare 保存 reports/workspace.json 和 reports/source-manifest.json。原目录后续可能不可读时传 --snapshot-baseline，保存 backups/source-baseline/。比较前检查读取条件，不能将读取失败解释为全部新增。
- 默认只维护简短 reports/analysis.md：实际加载的 Skill 绝对路径/版本、任务路径、目标/版本、授权、问题和修改决定、当前/下一步、证据链接；复杂调查才另成文档。继续任务沿用原目录，核对现场，不重新 prepare。

## 4. 文档路由

只读取当前阶段相关说明，不默认通读全部参考文档、README 或历史项目报告。

| 场景 | 文档 |
|---|---|
| 阶段 1～2 | [准备与工具](references/preparation-and-tools.md) |
| 阶段 3 | [分析与修改](references/analysis-and-editing.md) |
| 阶段 4 | [依赖与构建](references/dependencies-and-build.md) |
| 阶段 5、恢复任务 | [验收与恢复](references/acceptance-and-recovery.md) |
| 阶段 6 | [交付说明](references/reporting.md) |
| 原生文件/未知兼容性 | [原生复核](references/native-review.md) |
| 缺必要组件/外部工具 | [组件获取与安装](references/component-installation.md)、[工具清单](assets/migration-tools.json) |
| 报告读取与批量取证 | [摘要查询](references/report-views.md) |
| 长构建、等待和进程恢复 | [build-job 助手](references/long-builds.md) |

## 5. 阶段 1：确认范围并建立工作区

确认源目录、目标 Linux aarch64、PHP 版本及必需产物。迁移工具为预构建的 `ai-migration`，调用 `ai-migration php-arm-migration <子命令> ...`；目标 PHP 用 --target-php 独立选择。先核对 Skill/源码可读、`ai-migration` 可执行及任务/临时目录可写；路径不可遍历时部署到获准可读目录并核对哈希。缺引导组件先准备，再 prepare；记录真实返回路径。

## 6. 阶段 2：扫描并定位风险

在目标执行 scan --environment，保存 scan-before.json；无目标时可先做静态 scan，明确环境未核验。使用 summarize 查看概况，再按类型/包/文件批量取上下文。覆盖 vendor/定制目录；截断、未读、未知和未检查归档保留缺口并补查。PHP 主流程不依赖 DevKit。

## 7. 阶段 3：分析并修改

调查实际调用和配置，为问题编号，记录依据、处理和验证。词法分类/目录名/平台分支不能直接证明兼容。源指纹、review_key 和相关上下文一致时可沿用已记录判断；新增、变化或外部条件变化时重查。在副本作最小必要修改、备份并保存 diff，不制造无意义补丁。

## 8. 阶段 4：准备依赖并构建

核对同一目标 PHP、phpize/php-config、Composer 锁、真实平台要求及实际安装文件。先根据 PHP 主版本、项目说明和构建配置选定源码树，首轮不额外加入 LTO 等优化试验，必要的原有参数保留。Agent 完成获准依赖准备，长构建使用 build-job 和已审阅隔离方案，保存命令/退出码/日志和产物；纯 PHP 无原生构建时说明不适用依据。同因失败无新依据时停止该项，继续独立工作。

## 9. 阶段 5：验收与收敛

最终修改与依赖完成后，完整 lint .php/.inc/.phtml，并 scan 工作副本，产物另行扫描。构建成功须有实际退出码、预期产物及原生复查；每项未执行说明条件。内部检查状态和原始诊断保留于过程记录，不以整体负面标签替代具体发现。

## 10. 阶段 6：报告与交付

使用四部分报告交付已完成迁移、人工事项、验证/条件和证据。人工事项以最终文件/行号为准，二进制列路径及关联加载/配置位置，不虚构行号；已解决项移除。核对副本差异、修改清单与 patch，生成物/依赖安装另列。原始证据保持完整，默认报告简洁；无改动或无人工事项明确说明。

实际执行 `render-report --work-dir DIR --input PATH` 从核实后的交付 JSON 同源生成 migration-report.md。核对报告与数据指纹、证据链接一致后再完成阶段 6。Markdown 报告完整提示人工适配位置和行动，交付时明确给出路径，不另写第二套结论。

迁移检查入口为 prepare/scan/lint，按适用分支使用，另有 summarize；统一通过 `ai-migration php-arm-migration <子命令> ...` 调用。可见 TODO 和任务建立后的 task-status 记录必须维护，不能按“不适用命令”省略。参数见 --help，完整输出保留在文件，先摘要再按需查看。

默认 root 直接执行全流程并复用已验证工具，不强制切换普通账号。任务建立后用 `task-status --work-dir "$WORK_DIR"` 展示/更新进度；阶段由 Agent 显式选择。
