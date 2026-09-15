# java-arm-migration 提示词

## 功能

用于将有源码 Java 项目迁移到鲲鹏 ARM64，并完成源码适配、构建、制品扫描和架构验证。

## 提示词必须说明

- Java 项目源码目录。
- SQL 迁移是“需要”还是“不需要”，不能由 Skill 自行推断。
- 需要 SQL 迁移时必须明确源数据库和目标数据库。
- 遇到需要用户选择或外部 Skill 处理的状态时，按返回的 `action_required` 继续执行。

## 提示词样例

需要 SQL 迁移：

```text
请使用 java-arm-migration 迁移本地 Java 项目：/path/to/project
SQL 迁移：需要
源数据库：MySQL
目标数据库：DM
请完成 ARM64 源码兼容适配、SQL 迁移协同、构建、制品扫描和最终架构验证。
```

不需要 SQL 迁移：

```text
请使用 java-arm-migration 迁移本地 Java 项目：/path/to/project
SQL 迁移：不需要
请完成 ARM64 源码兼容适配、构建、制品扫描和最终架构验证。
```
