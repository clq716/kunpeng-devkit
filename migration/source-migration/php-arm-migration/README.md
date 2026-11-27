# PHP 鲲鹏 ARM64 源码迁移

## 1. 运行条件

1. 在目标 Linux aarch64 主机部署本目录，并安装预构建的 `ai-migration` 工具与目标 PHP CLI；Composer 项目需 Composer 2.x 和锁定依赖。
2. 缺少基础工具、PHP 扩展、库或依赖包时，Agent 按[组件获取与安装](references/component-installation.md)说明版本、来源、命令和影响，向用户确认后实际下载、安装、验证并继续。已有授权直接沿用；系统安装按确认范围使用提权，已批准的包管理器获取/安装可联网，项目 hooks 与源码构建按已审阅方案隔离网络并限制写入范围。
3. 任务根目录为 `/opt/kunpeng-migration/source-migration/php-arm-migration/tasks`；缺少写权限时，按确认方案准备目录或使用用户允许的可写位置。

## 2. 使用入口

1. Agent 从 [SKILL.md](SKILL.md) 执行六阶段迁移，按[工作目录约定](SKILL.md#3-工作目录约定)确定任务及源码副本路径。
2. 迁移工具为 `prepare`、`scan`、`lint`，另有只读 `summarize`。先展示可见 TODO，任务建立后用 `task-status` 维护阶段与恢复信息，见[进度与 root 执行](references/task-progress.md)。参数和示例见[准备与工具](references/preparation-and-tools.md)；也可执行 `ai-migration php-arm-migration --help` 查看命令。
3. 每个任务独立保存源码副本、分析、日志和备份；最终报告、迁移 patch 及构建产物位于任务目录的 `output/`。交付时使用 `render-report` 同源生成 Markdown 报告，不另写第二套结论（见 [全局规则](SKILL.md#2-全局规则各阶段通用)），先提示用户需处理的适配位置与行动，见[交付说明](references/reporting.md)。
4. 原生长构建使用 [build-job](references/long-builds.md) 和已审阅的隔离命令，保存真实退出码。稳定时无原生通知每 5 分钟更新会话状态，阶段变化、失败和完成即时说明。

## 3. 资源

| 路径 | 用途 |
|---|---|
| SKILL.md | 工作目录、阶段流程与完成条件 |
| references/ | 准备、分析修改、依赖构建、验收和恢复 |
| assets/migration-tools.json | 工具名称、版本基线、包文件名和下载地址 |
| assets/migration-report.md | 交付报告内容要求 |
| assets/migration-report-template.md | 交付报告骨架（占位符模板） |
| assets/delivery-summary.schema.json | 交付数据 delivery-summary.json 的字段结构 |

> 迁移脚本已并入 `ai-migration` 工具包，作为 `source-migration` 下的 `php-arm-migration` 子命令提供。本目录不再包含运行时脚本，调用方式见各文档中的 `ai-migration php-arm-migration ...` 示例。
