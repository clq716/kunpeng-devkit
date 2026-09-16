# migration-target-execution 提示词

## 功能

用于根据正式 `migration-plan.json`，在鲲鹏 ARM64 目标环境完成系统迁移和最终验收。

## 提示词必须说明

- `migration-plan.json` 的实际路径。
- 在任何目标环境变更前，需要按 Skill 流程展示变更内容并取得用户确认。
- 只执行计划中存在的数据库、中间件、Java 应用和前端资源；空路由或无前端资源时直接跳过。
- 若应用存在 `frontend_resources[]`，Java 静态迁移生成候选制品后先执行正式前端部署并取得 `DEPLOYED` 报告，再开始 Java 目标启动/API/数据库联调验证；禁止手工解包后事后补跑部署脚本。
- 存在 Web 前端时，最终验收必须确认外部浏览器访问条件满足。

## 提示词样例

标准执行：

```text
请使用 migration-target-execution 执行系统迁移。
migration-plan.json 路径：/path/to/migration-plan.json
请先完成目标预检并展示目标变更清单，取得我的确认后再执行计划内的数据库、中间件、Java 应用和前端资源迁移，最后完成整体验收。
```

仅执行计划内实际存在的模块：

```text
请使用 migration-target-execution 按 /path/to/migration-plan.json 执行迁移。不存在的迁移模块直接跳过；如果计划没有 frontend_resources，不要执行前端部署。存在 Web 前端时，请在最终结论前确认对外浏览器访问可用。
```
