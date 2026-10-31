# java-arm-migration

## 功能介绍

`java-arm-migration` 用于将本地有源码 Java 项目迁移到鲲鹏 ARM64 平台。迁移过程在隔离工作副本中进行，不修改原始项目目录。

主要功能：

- 扫描 Java 源码、依赖和构建配置中的 ARM64 兼容性问题。
- 对需要修改的源码和依赖进行迁移适配。
- 根据用户明确选择决定是否执行 SQL 方言迁移。
- 需要 SQL 迁移时与独立 `sql-migration` Skill 协同完成数据库方言适配。
- 在 ARM64 环境完成项目构建、制品扫描和最终架构验证。
- 输出迁移结果、源码变更 Patch 和构建制品。

## 适用场景

适用于能够提供完整 Java 项目源码，需要从 x86 环境迁移或适配到鲲鹏 ARM64 的项目。

## 主要输入

- Java 项目源码目录。
- 是否需要 SQL 迁移。
- 需要 SQL 迁移时，明确提供源数据库和目标数据库类型。

## 主要输出

- Java ARM64 迁移结果。
- 源码兼容性和最终源码变更 Patch。
- SQL 迁移结果（适用时）。
- ARM64 构建制品和验证结果。

## 工作目录与工具包

默认使用 root，在 `/opt/kunpeng-migration/source_migration/java-arm-migration` 下按需创建目录。
项目的源码副本、`workspace.json`、状态、日志、报告和工具缓存放在 `work/<时间戳>-<路径指纹>`，
同一源码路径重复运行可恢复原任务，输入源码目录保持不变。

Java 工具缓存继续按项目隔离，路径为：

```text
work/<时间戳>-<路径指纹>/tools/devKit-ai-migration-tool/
├── download/
├── payload/
└── acquisition.json
```

工具声明继续位于 `assets/migration-tools.json`（含 `file_name` 与 `download_url`；`local_path` 字段已废弃移除）。
取包三级顺序：全局 TOOLS 手工上传区 `/opt/kunpeng-migration/tools/`（用户自建并上传与 JSON
`file_name` 同名的原始包，目录不存在时自动跳过；有包时优先使用 TOOLS 中的包，脚本对 TOOLS
只读）→ 当前项目缓存复用 → 按 `download_url` 下载；下载、解压、入口查找和缓存复用继续沿用原有逻辑。
Java 不创建跨项目共享的 `packages` 包仓，也不扫描其他迁移场景目录。
旧 `~/.java-arm-migration/work/` 的历史工作区保留在原位置，不自动恢复、搬迁或删除；
如需继续旧任务，应先单独完成工作区迁移。

Java 交给 SQL Skill 的 `WORK_DIR` 必须作为 SQL 命令的显式 `--work-dir` 参数；
SQL finalize 和 Java 恢复控制器继续在同一任务路径交接结果。
