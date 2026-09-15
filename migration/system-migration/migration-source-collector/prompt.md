# migration-source-collector 提示词

## 功能

用于采集 x86 Linux 源系统，确认迁移范围和路线，并生成 `migration-plan.json` 与最终采集包。

## 提示词必须说明

- 采集方式：本机或远程主机。
- 远程采集时提供主机地址和 SSH 用户；密码不要直接写入提示词。
- 迁移范围、目标路线、安装包来源和 Java 应用 SQL 适配策略需要按流程由用户确认。

## 提示词样例

本机采集：

```text
请使用 migration-source-collector 采集当前 x86 Linux 主机，识别数据库、中间件、JDK/JRE、Java 应用及相关前端资源，并生成 migration-plan.json 和最终采集包。迁移范围、目标路线、安装包来源和 SQL 适配策略请按流程让我确认。
```

远程采集：

```text
请使用 migration-source-collector 通过 SSH 采集源主机 192.168.1.10。
SSH 用户：root
请完成系统成分采集并生成 migration-plan.json 和最终采集包；涉及迁移范围、目标路线、安装包来源和 SQL 适配策略时请逐项让我确认。
```
