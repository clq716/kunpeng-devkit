# sql-migration 提示词

## 功能

用于独立执行项目源码中的 SQL 方言迁移。

## 提示词必须说明

- 项目源码目录 `PROJECT_PATH`。
- 源数据库 `SOURCE_DB`。
- 目标数据库 `TARGET_DB`。
- `SOURCE_DB` 和 `TARGET_DB` 必须由用户明确提供，不能推断。
- `WORK_DIR` 可选；未指定时使用 Skill 默认工作目录。

## 提示词样例

标准迁移：

```text
请使用 sql-migration 执行 SQL 方言迁移。
PROJECT_PATH：/path/to/project
SOURCE_DB：MySQL
TARGET_DB：DM
请输出 SQL 迁移结果、源码 Patch 和需要人工确认的 SQL 清单。
```

指定工作目录：

```text
请使用 sql-migration 执行 SQL 方言迁移。
PROJECT_PATH：/path/to/project
WORK_DIR：/path/to/sql-migration-work
SOURCE_DB：Oracle
TARGET_DB：PostgreSQL
```
