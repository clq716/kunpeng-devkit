# 输入分析与确认

- [阶段 1 输入分析](#阶段-1-输入分析)
- [阶段 2 分析展示及结果确认](#阶段-2-分析展示及结果确认)

## 阶段 1 输入分析

### 建立任务

建任务前按 `references/plan-fields.md` 的“运行环境与凭据”核对基础环境。将示例中的脚本路径替换为实际绝对路径。

```bash
FRESH_INSTALL_CLI="/实际安装目录/migration-fresh-install/scripts/fresh_install.py"
python3 "$FRESH_INSTALL_CLI" init
```

任务统一位于 `/opt/kunpeng-migration/system_migration/fresh_install` 下。向用户提供返回的 `task_id`，续办、补件和交付均用该 ID。将 `task_root` 记为 `$TASK_ROOT`，后续从 `$TASK_ROOT/work/` 调用入口。

| 任务路径 | 用途 |
| --- | --- |
| `$TASK_ROOT/inputs/` | 分批导入的材料副本 |
| `$TASK_ROOT/plans/` | 规格与正式计划 |
| `$TASK_ROOT/work/` | 解包、适配、构建、安装准备及任务运行记录 |
| `$TASK_ROOT/runs/<run_id>/` | 每轮计划、预检、事件、结果和交付快照 |

`$TASK_ROOT/work/control/` 保存任务、材料映射、范围确认、工具来源和探针记录。组件按类型使用 `$TASK_ROOT/work/database/`、`$TASK_ROOT/work/middleware/`、`$TASK_ROOT/work/applications/` 或 `$TASK_ROOT/work/frontend/`。预检、软件包、状态、报告和日志也位于 `$TASK_ROOT/work/`。

根目录可同时存放多个任务。目录名、`task_id` 和计划的 `plan_id` 一致，`$TASK_ROOT/work/control/task.json` 记录目录和默认文件路径。续办时优先使用原任务 ID。缺少 ID 时，根据会话已返回的 ID、明确的计划路径或目标摘要定位。仍有多个候选时请用户指出对应任务，不能仅凭最近修改时间选定。状态查询见 `references/recovery-and-delivery.md` 的“暂停后定位”。

记录材料中给出的组件部署路径。实际部署位置按 `references/plan-fields.md` 的“可选控制项”声明。

### 导入与分析材料

已有任一项部署文档、安装包、源码、配置或文字需求即可开始分析。没有部署信息时，请用户提供已有材料、路径或目标描述。

如有提交的文件或目录，将 `TASK_ID` 设为任务 ID，`SUBMITTED_PATH` 设为实际提交路径，导入任务内的材料副本。补件使用原任务 ID 和新批次。材料内部符号链接仅可指向同批导入的对象，失效或循环链接会使整批导入失败。

```bash
python3 "$FRESH_INSTALL_CLI" import-inputs --task-id "$TASK_ID" --path "$SUBMITTED_PATH"
```

将用户文字和实际导入路径合并交给一次 `analyze-inputs`。`REQUEST_TEXT` 为用户文字，`IMPORTED_PATH` 为导入后的材料路径，`BATCH_ID` 为本批次标识。按需重复 `--path`。仅有文字需求时省去 `--path`，并在事实中注明消息来源。

```bash
python3 "$FRESH_INSTALL_CLI" analyze-inputs --text "$REQUEST_TEXT" \
  --path "$IMPORTED_PATH" --out "$TASK_ROOT/work/control/$BATCH_ID-analysis.json"
```

需要展开源码时，将 `--unpack-to` 指向 `$TASK_ROOT/work/` 内的目录。需要单独提取文档时，将 `GUIDE_FILE` 设为导入后的文档路径。支持扩展名为 `.doc` 的 DOCX 文档。保留原始材料，复用同批提取结果。

```bash
python3 "$FRESH_INSTALL_CLI" read-guide --path "$GUIDE_FILE"
```

在本任务的材料副本和解包目录中定位引用。用户材料中的相对引用以该文档所在目录解析为实际绝对路径，同名材料按版本和内容区分。区分输入、安装位置、运行资源及后续产物，再拟定目标与范围，集中处理会阻塞计划的缺项或歧义。

分析摘要的 `inputs` 只引用 `$TASK_ROOT/inputs/` 内的导入材料。提取报告和临时探测结果可在 `facts[].source` 引用。仅有自然语言需求时，`inputs` 可以为空，事实注明实际消息来源。

空输入的 `analyze-inputs` 返回 `WAITING_USER` 及可直接呈现的 `user_prompt`。有输入时用提取结果汇总待用户审阅的分析。

## 阶段 2 分析展示及结果确认

### 分析结果与国产化建议

列出材料及出处、部署目标、目标环境、组件、依赖及缺项。分别记录参考栈和目标栈，核对鲲鹏平台、操作系统、版本、软件来源、授权、账户、端口、路径和业务验收要求。

逐组件查看客户文档和自然语言输入。已有国产化建议时使用客户给出的目标、版本或允许的候选，引用具体出处。存在冲突或适配阻塞时，展示问题并等待澄清。缺少客户建议时，依据实际依赖及目标环境提出可实施的国产化候选，让用户选择。每个候选写明目标、可获取的版本和来源、兼容性依据、主要改造点及验证方法。已满足客户要求的组件可以给出保留和必要适配的方案。

按需查阅 `references/planning.md` 的“组件准备与适配”，核对候选的适配工作和验证条件。版本、发行版构建、来源或授权无法核实时，记录具体阻塞并请用户补充。

替换组件时，识别直接和间接受影响的调用方，记录实际连接或调用依赖、可用的源码或制品、需要适配的接口和业务验收。按适用的组件引导核对重建和部署条件。

涉及数据库切换时，从部署文档、连接配置、驱动及业务 SQL 识别源数据库及其方言。按 `references/planning.md` 的“数据库兼容模式”处理目标版本支持的模式，可在 `changes` 中说明。目标不支持相应模式时跳过该项，继续原有路线分析。

### 保存并展示分析

将汇总写到本任务 `$TASK_ROOT/work/control/input-analysis.json`。保留真实出处和凭据引用，以便把确认后的内容带入计划。

| 字段 | 内容 |
| --- | --- |
| `goal` | 根据资料归纳的实际部署目标 |
| `inputs` | 数组，每项有 `id`、本任务内的导入路径 `path` 和 `role` |
| `facts` | 数组，每项有 `name`、`value` 和具体 `source` |
| `components` | 数组，每项有 `id`、`kind`、`reference_technology`、`depends_on`、`localization_source` 和 `options` |
| `pending_questions` | 待解决的具体阻塞问题。可确认时为空数组 |

`localization_source` 取 `customer` 或 `agent`。每个 `options` 条目填写 `id`、`target_technology`、`mode`（`install`、`retain` 或 `replace`）、`basis`、`changes` 和 `acceptance`。按材料及组件引导填写完整的 `target_version`，无独立版本的对象可省略。必要版本或候选尚未确定时，记录在 `pending_questions`，可暂不列出候选。全新引入的组件以 `none` 表示无参考技术。

组件类型使用 `database`、`middleware`、`java` 或 `frontend`。独立部署的 JDK、构建工具、缓存和代理等公共依赖可归到 `middleware`，由实际消费者的 `depends_on` 引用。建立分析时一次写明参考技术和目标技术，资料未要求改变技术的组件按实际保留或新装路线归类。把仅影响计划字段的技术归类直接整理到待展示摘要，集中让用户决定有业务影响的路线及条件。

技术字段使用统一的产品名称。版本填入 `target_version`，构建方式、配置和依赖差异写在 `changes` 或材料事实中。替换实际技术时使用 `replace`，并列出受影响的调用方与验收。用 `review-analysis` 在展示前核对这些字段，便于用户一次确认分析和路线。

将 `ANALYSIS_FILE` 设为输入分析文件的绝对路径。保存分析并取得 `review_id` 和本次 `summary`。

```bash
python3 "$FRESH_INSTALL_CLI" review-analysis --task-id "$TASK_ID" --analysis "$ANALYSIS_FILE"
```

向用户展示材料事实、目标、组件依赖、客户路线、可选建议、改造影响和验收方法。存在缺项时，展示当前分析并集中询问。

等待用户明确确认。客户只给出一条路线时，纳入整体确认。客户给出多项候选或由执行助手提出候选时，记录用户明确选择的选项。只有一项候选时，用户明确采纳即可。

将 `REVIEW_ID` 设为本次审阅 ID，将 `RESPONSE_FILE` 和 `RESPONSE_REF` 分别设为任务内的实际回复文件和回复引用。需要选择的组件附加 `--select "$COMPONENT_ID=$OPTION_ID"`，可重复指定。

```bash
python3 "$FRESH_INSTALL_CLI" confirm-analysis --task-id "$TASK_ID" --review-id "$REVIEW_ID" \
  --response-file "$RESPONSE_FILE" --response-ref "$RESPONSE_REF"
```

收到 `ANALYSIS_CONFIRMED` 后进入计划阶段。

分析内容或选项变化时重新展示，取得对应的新回复。重复提交同一份分析保留原审阅标识。恢复时在 `$TASK_ROOT/work/control/` 查看 `analysis-review.json` 和 `analysis-confirmation.json`。
