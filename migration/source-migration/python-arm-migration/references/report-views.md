# 报告摘要与批量取证

完整 JSON 和日志是证据，默认不全文打印。先查概况，再按当前问题取证；不为减少输出截断完整证据。

```bash
ai-migration python-arm-migration summarize --report "$WORK_DIR/reports/scan-after.json"
ai-migration python-arm-migration summarize --report "$WORK_DIR/reports/scan-after.json" \
  --kind FFI_CALL --project-root "$PROJECT_ROOT" --context-lines 3 --limit 20 --offset 0
```

- Python 可将 report 换为 scan-report.json、target-environment.json、wheel-report.json 或 compile-report.json；kind 使用原问题码。PHP 使用 signal，如 FFI_CALL。
- 默认最多 20 项、16 KiB；limit 为 1..100。返回 next_offset 时按该值续查，null 表示本次筛选已展示完。kind_counts 只展示最多 30 类，完整事项仍可分页；数量为 0 不代表全部检查通过，应结合覆盖和状态（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 6 条）。
- 传 project-root 时批量取当前文件的上下文，默认前后各 3 行；超长行只缩短展示。越界路径/链接不读取，二进制/归档成员不编造行号。源码指纹变化时提示重新扫描。
- 环境仅展示标签数量，wheel 展示问题和数量；完整原生明细保留在原报告。日志可直接传 .log/.txt，返回错误/告警行；需要进一步上下文时只读取相关区段，不重复整份堆栈。
- 先按类型、包、文件与相同调用模式分组，同类可共享调查依据，但保留每个位置。注释、字符串、测试或 vendor 只能辅助判断，不自动判为无风险。
- PHP 的 review_key 包含文件内容、信号位置、环境和 Composer 输入依据。只有键与调用/配置上下文均未变化的复核才可沿用；环境未观察、动态调用或相关外部输入变化时重新调查。最终完整扫描、语法及产物检查仍执行。

## 依赖与构建摘要

summarize 支持 pip install --report 的 install 列表、sdist-report.json 和构建日志。pip 报告本身不能区分 dry-run/实际安装，需对照命令日志，不把候选解析写成已安装；sdist 静态字段未知时仍需调查。

sdist --source-hints 的概要含线索/文件数和覆盖缺口，按 SOURCE_IMPORT_REFERENCE/SOURCE_ARCHITECTURE_REFERENCE/SOURCE_BUILD_TOOL_REFERENCE/SOURCE_RESOURCE_REFERENCE 筛选可取得成员行号及短摘录。build-job 自身提供最多 4 KiB 合并状态；不要同时反复 tail/ps。其完整状态文件可用 summarize 读取 state 和真实 command_exit_code，管理调用成功不能替代构建或产物验证。summarize 的输入参数固定为 --report，不与 render-report --input 混用。

日志默认错误优先、合并相同诊断展示，保留次数与行号和必要上下文；positions_display_truncated 只限制展示，完整原日志不丢弃。0 errors 不作为失败证据；同一条堆栈不反复全文打印。已有摘要未覆盖所需字段时可限字段提取，不重复读取同一信息。

最终报告依据有效问题记录和证据汇总，过程文件仅保留决定、状态和链接，不重新叙述完整调查。不采集、汇总或估算任务性能、阶段耗时、token 消耗和费用（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 1 条）。
