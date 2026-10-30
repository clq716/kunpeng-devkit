# 鲲鹏迁移采集与规划报告

## 1. 采集概览

| 项目 | 结果 |
|---|---|
| 采集编号 | {{collection_id}} |
| 采集状态 | {{collection_status}} |
| 采集方式 | {{collection_mode}} |
| 源端主机 | {{source_host}} |
| 源端系统与架构 | {{source_os_arch}} |
| 发现覆盖范围与事实来源 | {{discovery_coverage}} |
| 补采轮数、上限与停止原因 | {{supplement_rounds_and_stop_reason}} |
| unknown / unsupported 保留情况 | {{unknown_and_unsupported_summary}} |

## 2. 部署架构

{{deployment_architecture_summary}}

详细关系位于 `details/devkit-source-scan-details.tar.gz!/architecture-summary.json`。

持久发现状态位于 `details/devkit-source-scan-details.tar.gz!/scan-results/discovery/`；以下候选与结论从当前 candidates、analysis、overview、证据和真实用户答复生成。无证据关系不作确认。

## 3. 已确认迁移范围

| 分类 | 组件 | 源版本 | 源端位置 | 选择依据 |
|---|---|---|---|---|
{{selected_migration_contents}}

发现候选、排除项、缺口、真实确认、build_budget 与状态指纹由 `discovery.py render --run-dir <RUN_DIR>` 写入自动区域；Agent 不手工复制全量状态或填写指纹。render 保留本报告原七节，后续同步/build 改变状态时先处理识别与确认，再重新 render/validate。

## 4. 应用迁移方式

{{application_route_summary}}

真实 JAR/WAR 证据与采集路径：{{application_package_evidence}}。仅进程、目录或启动命令不能代替真实应用制品；缺失制品的候选不生成可执行应用迁移条目。

SQL 迁移策略：{{sql_migration_summary}}

## 5. 已确认迁移路线

| 组件 | 源产品与版本 | 目标产品与版本 | 路线依据 | 目标包状态 |
|---|---|---|---|---|
{{confirmed_route}}

## 6. 已采集制品

| 归属组件 | 制品 | 源端路径 | 采集包内路径 |
|---|---|---|---|
{{collected_artifacts}}

可交付制品使用 `details/artifacts/` 等允许路径；内部限量取证 metadata 不是交付制品。清理源端前须完成计划契约、引用路径、制品存在性与 size/SHA-256 校验，失败保留源端证据。

## 7. 目标侧待处理事项

| 类型 | 关联组件 | 说明 |
|---|---|---|
{{target_actions}}

下游唯一业务输入：`migration-plan.json`。目标环境检查、安装包准备和许可证上传由目标侧 `migration-precheck` 更新到该文件。
