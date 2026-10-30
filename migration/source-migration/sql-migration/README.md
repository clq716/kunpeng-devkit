# sql-migration

## 功能介绍

`sql-migration` 用于将项目源码中的 SQL 从源数据库方言迁移到目标数据库方言。

主要功能：

- 识别 Mapper XML、Java、C# 持久层代码和 `.sql` 文件中的 SQL。
- 根据用户明确提供的源数据库和目标数据库执行 SQL 方言迁移。
- 自动处理可转换 SQL，并对需要语义判断的残余 SQL进行辅助适配。
- 支持按需进行数据库连接验证。
- 输出源码变更 Patch、迁移结果和需要人工确认的 SQL 清单。
- 支持迁移任务恢复和重复迁移。

## 适用场景

适用于应用源码中的 SQL 需要从一种数据库产品迁移到另一种数据库产品的场景，不负责数据库业务数据本身的搬迁。

## 主要输入

- 待迁移项目源码目录。
- 源数据库类型。
- 目标数据库类型。
- 可选工作目录和数据库连接验证信息。

源数据库和目标数据库必须由用户明确提供，不能根据源码、依赖或 JDBC 配置自行推断。

## SQL 场景目录

- 固定共享包仓：`/opt/kunpeng-migration/source_migration/sql-migration/packages/`，用于复用 DevKit/JDK 下载包和展开目录。
- 全局 TOOLS 手工上传区：`/opt/kunpeng-migration/tools/`（用户自建；上传与 JSON `file_name` 同名的原始包；目录不存在时准备脚本安静跳过该层）。
- 默认任务目录：`/opt/kunpeng-migration/source_migration/sql-migration/tasks/<任务目录>/`，存放本次迁移的工作文件与报告。
- 依赖版本和下载地址维护在 `assets/migration-plan-tool.json`。准备脚本按"全局 TOOLS → 固定包仓 → JSON 下载地址"三级获取，下载落固定包仓；下载失败会提示全局 TOOLS 目录的上传路径。

## 主要输出

- `sql-migration-result.json`：SQL 迁移结果。
- `source_code.patch`：SQL 方言迁移产生的源码 Patch。
- SQL 迁移汇总及需要人工处理、确认的 SQL 清单。
