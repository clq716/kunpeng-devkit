---
name: python-arm-migration
description: 将 x86 的 Python 项目迁移到 Kunpeng ARM64 Linux，使用 DevKit 和静态分析，适配 Python 2.7/3 的依赖，进行源码修改和构建验证。用于 Python ARM 迁移和迁移问题排查。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Python → 鲲鹏 ARM64 迁移

## 1. 用途与执行要求

**先展示六阶段 TODO，再执行环境准备。** 宿主有 TODO 工具就实际调用；没有或未显示时立即输出六行 Markdown。阶段切换、等待、修复、恢复及时更新；无原生通知时稳定长构建每 5 分钟更新，完成/失败即时提醒，详见[进度与 root 执行](references/task-progress.md)。

Agent 负责六阶段编排、调用关系分析、依赖选择、修改和验证，交付迁移副本、证据及需人工适配的准确位置。本阶段完成源码与依赖适配，以及适用的语法、安装、打包和原生构建验证；应用启动、业务及性能测试按后续任务开展。

工具 Python 为 3.11+，安装 requirements-tooling.txt；目标是同机的 64 位 CPython 2.7 或 3.6+，由 --target-python 独立指定。使用 `MIGRATION_TOOL_PYTHON=/absolute/tool-venv/bin/python` 选择工具解释器。旧版 ABI、隔离参数、venv/pip 分支见[目标解释器](references/target-interpreters.md)，仅在涉及对应目标时读取。

## 2. 全局规则（各阶段通用）

以下规则贯穿全部阶段，各参考文档只做一句话提示并引回本节，不再重复完整阐述。

1. **不统计性能、耗时、token 和费用**：不新增 performance.json 或统计章节，不读取会话数据库做用量分析；过程记录与报告聚焦迁移改动、验证结果、人工事项位置和证据。工具自动维护的时间戳、超时及恢复状态仅用于执行控制，不要求 Agent 另行计时或整理统计。
2. **单一最终报告**：只用 `render-report --work-dir DIR --input PATH` 从核实后的 `delivery-summary.json` 同源生成 `output/final-report.md`，不另写第二套结论；`progress.md` 为过程记录。报告内容与交付数据指纹、证据链接一致后再完成阶段 6。
3. **不因原生类型直接转人工**：`.so`/C 扩展等原生组件先调查匹配的 ARM64 上游发行物或获准源码重建，由 Agent 实际完成并验证；调查后确需专项适配或供应商材料时，按[交付说明](references/reporting.md)给出准确位置和调查依据。
4. **长构建低频会话更新**：稳定时无原生通知每 5 分钟提供一份合并状态，阶段变化、完成、失败即时说明；不循环重开 sleep/tail/ps，遵守宿主单次等待限制并续用同一会话，详见 [build-job 助手](references/long-builds.md)。
5. **不可接受的取巧方式**：不通过删除失败文件、删代码、改二进制头、任意换库、放宽版本/锁、跳过或关闭检查、重试同一错误或改验收口径/状态码求通过；实际失败须修复后重检，原始诊断、退出码和内部检查状态不改为通过。
6. **状态码与覆盖状态的边界**：`COMPLETE` 是扫描覆盖状态，不代表库兼容或迁移通过；命令退出码 0/2/3 表示动作成功/检查不完整或未通过/执行错误，命令成功不代表项目全部完成；`MATCH` 仅说明已检查格式与 ARM64 小端位宽匹配，`abi_status` 仍 NOT_VERIFIED。

## 3. 执行边界

- 原项目只读，只修改独立工作副本。依赖安装及项目/第三方源码构建默认由 root 使用任务内独立目录；venv 不能替代代码及网络隔离。
- 保留版本、marker、extras 和 lock。优先原约束内 ARM64 wheel，再审阅同版本可信 sdist；获准后由 Agent 实际构建、检查、安装。改变固定版本、锁或未知原生语义需具体依据与新增确认；不以取巧方式求通过（见 §2 第 5 条）。
- 缺工具、DevKit、解释器、库、头文件或依赖时，按[组件获取与安装](references/component-installation.md)查清方案，沿用授权或集中确认后实际执行并验证；不要只交给用户安装。只暂停受影响动作，继续独立工作。

## 4. 工作目录约定

任务根默认 `/opt/kunpeng-migration/source-migration/python-arm-migration/tasks`，用户指定位置优先。TASK_ID 为 `<源码目录名>-<YYYYMMDD-HHMMSS>`，重名追加数字；原项目 SOURCE_ROOT、任务 WORK_DIR 和副本 PROJECT_ROOT 不能互相覆盖。初始化命令与复制见[阶段 1](references/workflow.md#2-阶段-1确认输入)。

- `source/<源码目录名>/`：副本；`reports/`：完整检查证据；`output/`：final-report.md、patch 和交付产物。
- `downloads/`：获准制品；`build/`：运行/构建环境、隔离目录、临时文件和缓存；`logs/`：各轮命令日志。
- 以实际执行账号检查 Skill/源码可读、解释器可执行、任务根/临时目录可写。工具路径不可遍历时部署到获准可读位置并核对哈希，不直接放宽原目录权限。
- copy-project 保存 `<副本目录名>.manifest.json`。原目录后续可能不可读时传 `--baseline-dir "$WORK_DIR/build/source-baseline"`。比较先确认可读取，错误不能解释为全部新增。
- 只维护简短 progress.md：实际加载的 Skill 绝对路径/版本、任务/目标路径、依赖入口、授权、问题和修改决定、当前/下一步、证据链接。恢复同一任务时沿用身份与副本，恢复 TMPDIR/TEMP/TMP 至 build/tmp；不重复成功安装。

## 5. 六个阶段与文档路由

只读当前阶段所需内容，不默认通读全部 references、README 或历史报告；复杂计划/原生调查才另成文档。

| 阶段 | 实际动作与继续依据 | 按需读取 |
|---|---|---|
| 1. 确认输入 | 明确范围、版本和入口，初始化任务并 copy-project | [workflow 阶段 1](references/workflow.md#2-阶段-1确认输入) |
| 2. 检查项目与环境 | env-scan、DevKit 26.2.RC1 的 src-mig -s python、read-devkit-report、inspect；解释覆盖与缺口 | [扫描操作](references/scan-checklist.md) |
| 3. 准备依赖 | 按实际声明/锁准备完整图，检查 wheel；需要时审阅并构建 sdist，核对系统库 | [依赖分支](references/dependencies.md) |
| 4. 迁移副本 | 逐项调查，在现有副本作有依据的修改、保存 patch；无需修改也有效 | [修改与构建](references/build-and-safety.md) |
| 5. 构建验证 | 全量 compile、实际依赖安装和 pip check、适用打包及原生产物复查 | 同上 |
| 6. 交付 | 说明已完成迁移、人工事项位置、实际验证和条件；生成 Markdown 报告 | [交付说明](references/reporting.md) |

长构建使用共用 [build-job 助手](references/long-builds.md)管理进程、日志和恢复；Agent 提供已审阅且获准的命令，不用短探针超时终止长构建。构建前批量核对源码候选的架构/API/构建工具与预期资源，避免构建后才发现可提前定位的问题。

| 场景 | 文档 |
|---|---|
| 阶段 1～6 的命令与交接 | [六阶段执行主线](references/workflow.md) |
| 扫描、DevKit 与报告归一化 | [扫描操作](references/scan-checklist.md) |
| 依赖入口与 wheel 准备 | [依赖分支](references/dependencies.md) |
| 修改、构建关卡与结论 | [修改与构建](references/build-and-safety.md) |
| 交付说明与位置 | [交付说明](references/reporting.md) |
| 原生文件/未知兼容性（仅当存在原生文件时加载） | [原生复核](references/native-review.md) |
| 异常调查或输入变化 | [诊断与重验](references/diagnostics.md) |
| 缺组件/外部工具 | [组件获取与安装](references/component-installation.md)、[工具清单](assets/migration-tools.json) |
| 目标解释器/旧版 pip/venv（仅涉及对应目标时加载） | [目标解释器](references/target-interpreters.md) |
| 报告读取与批量取证 | [摘要查询](references/report-views.md) |
| 长构建、等待和进程恢复 | [build-job 助手](references/long-builds.md) |
| 可见 TODO 与任务恢复 | [进度与 root 执行](references/task-progress.md) |

## 6. 工具使用约定

迁移工具为预构建的 `ai-migration`，调用 `ai-migration python-arm-migration <command> ...`；目标 Python 用 --target-python 独立选择。inspect/env-scan/export-deps/inspect-wheels/inspect-sdists/copy-project/compile/read-devkit-report 按适用分支执行，不要求用齐检查命令；已有 requirements 或动态元数据不必强行 export-deps。可见 TODO 和任务建立后的 task-status 记录必须维护，不能按“不适用命令”省略。

过程报告用 `summarize --report PATH` 先查概况，再筛选/分页取上下文，见[摘要查询](references/report-views.md)。完整 JSON、标签和原生明细不默认打印。

交付阶段实际执行 `render-report --work-dir DIR --input PATH` 从核实后的交付 JSON 生成 final-report.md，核对文件、数据指纹和证据链接后再完成阶段 6；生成失败不能声称报告已交付（见 §2 第 2 条）。报告优先提示人工适配位置和行动，交付时明确给出路径。

迁移命令 --output-dir 必须为父目录已存在的新目录，且与输入分离；DevKit 的 -o 先创建。退出码与覆盖状态边界见 §2 第 6 条。DevKit 获取按[扫描操作](references/scan-checklist.md)读取[工具清单](assets/migration-tools.json)，保留版本、来源、目标 OS 和真实原始报告。

默认 root 直接执行全流程并复用已验证工具，不强制切换普通账号。任务建立后用 `task-status --work-dir "$WORK_DIR"` 展示/更新进度；阶段由 Agent 显式选择。