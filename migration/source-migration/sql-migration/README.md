# sql-migration Skill

`sql-migration` 用于将项目源码中的 SQL 从源数据库方言迁移到目标数据库方言。Skill 负责环境准备、DevKit SQL 分析/转换、残余 SQL 的 AI 辅助适配、目标库验证、规则沉淀以及 Patch/报告生成。

> 当前版本的迁移主流程已经封装在 DevKit 随包提供的 `ai-migration` 二进制中。Skill 目录不再分发旧版 Python 主控、阶段和工具实现；Agent 不应按旧目录结构直接调用这些文件。

## 核心能力

- 支持 Mapper XML、Java、C# 持久层代码和 `.sql` 文件中的 SQL 迁移。
- 根据数据库组合选择 DevKit 完整支持、DevKit 仅提取或 MySQL → Vastbase 等迁移路线。
- DevKit 优先处理可自动转换 SQL，残余 SQL 再进入 AI 语义适配。
- 可通过 `assets/db-connection.json` 开启目标库动态验证；未启用时使用静态分析结果。
- 所有源码改动通过 `source_code.patch` 交付，不直接修改原始源码树。
- 支持断点恢复和重复迁移。

## 实际目录结构

```text
sql-migration/
├── SKILL.md
├── README.md
├── prompt.md
├── assets/
│   └── db-connection.json
├── references/
│   ├── ai-sql-transformation.md
│   └── rule-template.md
└── scripts/
    ├── sql_migration.sh
    ├── download_devkit.sh
    └── download_jdk.sh
```

各文件职责：

- `scripts/sql_migration.sh`：唯一外部迁移入口，负责初始化工作目录、准备 DevKit/JDK，并调用 `ai-migration sql-migration migrate`。
- `scripts/download_devkit.sh`：由统一入口内部调用，用于定位或下载 DevKit，并将 `ai-migration` 路径写入工作目录。
- `scripts/download_jdk.sh`：由统一入口按需调用，仅在目标库动态验证需要 JDK 时准备运行环境。
- `references/ai-sql-transformation.md`：`WAITING_FOR_AI` 阶段的 AI 处理边界和收敛规则。
- `references/rule-template.md`：SQL 转换规则沉淀格式参考。
- `assets/db-connection.json`：源库/目标库动态验证配置。

## 输入参数

SQL 迁移对外使用以下业务参数：

| 参数 | 必填 | 说明 |
|---|---|---|
| `PROJECT_PATH` | 是 | 待迁移源码目录 |
| `SOURCE_DB` | 是 | 源数据库类型，必须由用户明确提供，禁止推断 |
| `TARGET_DB` | 是 | 目标数据库类型，必须由用户明确提供，禁止推断 |
| `WORK_DIR` | 否 | 工作目录；默认 `$PROJECT_PATH/.devkit-sql-migration/` |

## 统一入口

首次迁移和断点恢复均使用：

```bash
bash scripts/sql_migration.sh \
  --project-path "$PROJECT_PATH" \
  --source-db "$SOURCE_DB" \
  --target-db "$TARGET_DB" \
  [--work-dir "$WORK_DIR"]
```

入口脚本执行以下工作：

```text
校验 PROJECT_PATH / SOURCE_DB / TARGET_DB
→ 初始化 WORK_DIR
→ 定位或下载 DevKit
→ 从 reports/devkit_path.txt 获取 ai-migration
→ 按需准备 JDK
→ 调用 ai-migration sql-migration migrate
```

迁移主流程的实际调用形态为：

```bash
ai-migration sql-migration migrate \
  --project-path ... \
  --source-db ... \
  --target-db ... \
  --work-dir ... \
  --db-config ...
```

重复迁移时由主流程返回的 `reset_command` 执行 `ai-migration sql-migration migrate --reset`。Agent 不应自行拼装旧版 Python 入口。

## 动态验证配置

动态验证由 `assets/db-connection.json` 控制。`source_db_conn.flag` / `target_db_conn.flag` 为 `true` 时启用对应数据库验证；为 `false` 时不启用。

示例：

```json
{
  "source_db_conn": {
    "flag": false,
    "jdbc_url": "",
    "user": "",
    "password": "",
    "driver_jar_path": "",
    "driver_class_name": ""
  },
  "target_db_conn": {
    "flag": true,
    "jdbc_url": "jdbc:dm://192.168.1.100:5236",
    "user": "SYSDBA",
    "password": "your_password",
    "driver_jar_path": "/path/to/DmJdbcDriver.jar",
    "driver_class_name": "dm.jdbc.driver.DmDriver"
  }
}
```

当 `target_db_conn.flag=true` 时，统一入口会按需准备 JDK；否则跳过 JDK 准备。

## 工作流程

```text
PREPARE
→ ANALYZE
→ AI_TRANSFORMATION（按需）
→ FINALIZE
→ COMPLETE
```

- `PREPARE`：准备工作目录、源码副本和迁移环境，确定迁移路线。
- `ANALYZE`：执行 DevKit SQL 分析和自动转换；存在残余 SQL 时生成 `reports/ai-workset.json`。
- `AI_TRANSFORMATION`：仅在存在残余 SQL 时进入。Agent 必须按 `references/ai-sql-transformation.md` 处理 `ai-workset.json`，不得重新全量扫描源码树。
- `FINALIZE`：通过 `ai-migration sql-migration finalize` 收敛 AI 结果，完成验证、规则沉淀、Patch 和报告生成。
- `COMPLETE`：生成最终结果，并进入用户结果查看/重复迁移决策流程。

AI 阶段的收敛入口由 `ai-workset.json` 中的 `finalize.entry` 提供，Agent 应直接使用该命令前缀，不调用任何旧版 Python 文件。

## 工作目录

默认工作目录：

```text
$PROJECT_PATH/.devkit-sql-migration/
```

主要内容：

```text
<WORK_DIR>/
├── source-code/
│   ├── a/
│   └── b/
├── reports/
├── downloads/
├── logs/
├── sql-analysis/
└── devkit-sql-migration-cache/
```

其中 `reports/devkit_path.txt` 记录已准备 DevKit/`ai-migration` 的位置；启用目标库动态验证时，`reports/jdk_path.txt` 记录 JDK 环境位置。

## 关键输出

迁移完成后，核心结果位于 `$WORK_DIR/reports/`：

| 文件 | 说明 |
|---|---|
| `sql-migration-result.json` | 最终 SQL 迁移结果 |
| `source_code.patch` | 源码迁移 Patch |
| `migration_summary.csv` | SQL 迁移汇总 |
| `manual_review_report.json` | 需要人工处理的 SQL |
| `pending_confirm_sql.json` | 需要进一步确认的 SQL |
| `ai-workset.json` | 仅在需要 AI 处理残余 SQL 时生成的工作集 |

规则缓存位于：

```text
$WORK_DIR/devkit-sql-migration-cache/rulers_<SOURCE>_to_<TARGET>.md
```

## 状态与断点恢复

主流程可能返回：

- `SUCCESS`
- `COMPLETED_WITH_ACTIONS`
- `WAITING_FOR_AI`
- `WAITING_FOR_USER_DECISION`
- `BLOCKED`
- `FAILED`

首次执行和断点恢复都重新调用 `scripts/sql_migration.sh`。当状态为 `WAITING_FOR_AI` 时，Agent 按 `ai-workset.json` 和 AI 参考文档处理后，通过 `ai-migration sql-migration finalize` 收敛结果。完成后的重复迁移由主流程提供的 `reset_command` 触发，Agent 不自行添加 `--reset`。

## 使用约束

- `SOURCE_DB` 和 `TARGET_DB` 必须由用户明确提供，不能通过源码、依赖或 JDBC 配置推断。
- Agent 不直接调用 `download_devkit.sh`、`download_jdk.sh`；环境准备统一由 `sql_migration.sh` 管理。
- Agent 不调用 Skill 目录中不存在的旧版 Python 主控、阶段或工具文件。
- AI 只负责规定范围内的 SQL 语义适配，不直接生成最终 Patch、不直接维护规则库、不修改非 SQL 业务逻辑。

更完整的执行约束以 `SKILL.md` 为准；AI 阶段细则以 `references/ai-sql-transformation.md` 为准。
