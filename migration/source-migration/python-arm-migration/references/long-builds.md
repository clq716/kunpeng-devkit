# 持久构建与低频会话更新

## 1. 使用范围

原生源码或其他长构建默认使用 build-job；短语法、环境与只读探针继续用原工具。Agent 仍负责路线、版本、命令和审批判断。助手只管理进程、日志和事实，不授予源码执行许可，不提供网络/文件隔离，不安装依赖或调整服务和优先级。

仅 Linux 可 start。先准备任务目录和真实构建预检记录，例如 reports/build-preflight.json，说明选定源码树、源码/依赖指纹、目标解释器/API/ABI、工具链、配置/参数、资源清单与隔离/授权依据。助手保存该文件快照和 SHA256，不声称自动计算或验证全部输入闭包。

构建开始后不要修改其输入。修改相关源码/参数前先核对当前轮是否结束，必要时使用独立副本和新轮次。构建脚本必须以前台方式等待自身子进程结束；不能自行 daemonize。隔离方案保持系统只读、网络受控，仅允许获准输出；监督状态和输入快照目录不向构建代码开放写权限。助手的进程组清理不代替隔离设施。

## 2. 构建规格与命令

在 reports/ 下保存 UTF-8 JSON 规格，最大 256 KiB，格式版本 1.0：

| 字段 | 要求 |
|---|---|
| job_id | 字母/数字开头，后续字母、数字、下划线或连字符，最长 64；新轮次新 id |
| argv | 已审阅命令的字符串参数数组；首项为已验证的可执行文件绝对路径，不执行隐式 shell 拼接 |
| cwd | 已存在的任务相对工作目录，如 build/component-1 |
| env | 本次需要的环境变量字典；默认只提供受限 PATH、C 语言环境和任务内 HOME/临时目录，不继承完整登录环境 |
| input_manifest | reports/ 内任务相对 JSON 文件，如 reports/build-preflight.json，最大 16 MiB |
| authorization | 真实已有授权/确认记录的引用或说明，非空不等于助手已经核实授权 |
| isolation | 实际已审阅隔离命令/设施及写入、网络范围说明；隔离前缀包含在 argv 中 |
| hard_timeout_seconds | 可省略或 null，即无构建硬超时；确需限制时填正整数秒 |

使用 shell 流程时，将已审阅脚本保存在任务内，argv 显式选择可信 shell 和脚本路径，不把未知字符串当代码。PATH、编译器选项、库搜索路径等依赖具体值须在 env 明确提供；HOME/TMPDIR/TEMP/TMP 如覆盖必须仍在任务内。不要把凭据写入规格或预检记录。

```bash
ai-migration python-arm-migration build-job start --work-dir "$WORK_DIR" --spec "$WORK_DIR/reports/build-spec.json" --skill-dir "$SKILL_DIR"
ai-migration python-arm-migration build-job status --work-dir "$WORK_DIR" --job-id "$job_id"
ai-migration python-arm-migration build-job wait --work-dir "$WORK_DIR" --job-id "$job_id" --timeout 300
```

`start` 的 `--skill-dir` 指向本 SKILL 根目录，用于把 SKILL.md frontmatter 的版本记入构建状态（status/wait 不需要）。

管理调用成功/错误返回 0/3。真实构建结果在 state、reason 和 command_exit_code，不因管理调用 0 声称构建成功。状态包括 starting/running/succeeded/failed/timed_out/interrupted/unknown；启动失败可能没有命令退出码，不补造。成功执行仍需预期产物、架构/ABI/依赖和适用检查。

wait 超时只返回 wait_expired，不发信号、不结束构建；宿主结束前台等待也不改变独立监督进程。只有明确规格的硬超时或监督进程收到终止信号才清理其可确认归属的命令进程组，不触碰其他进程。

## 3. 记录、恢复和资源事实

reports/build-jobs/<job_id>/ 保存规格、预检快照、status.json 和监督日志；logs/build-<job_id>.log 保存完整命令输出。状态原子更新，含 Skill 位置/版本、真实命令、时间、身份、输入指纹、资源和退出码。

查询遇到状态原子替换造成的短暂缺失或文件版本切换时，只对该读取做有界重试；持续缺失、不安全文件、损坏 JSON 或身份不符仍报错，不补造状态，也不放松构建规格和输入快照的校验。

上述时间/资源字段由工具自动维护，仅用于超时、进程身份、恢复及必要故障调查；不是迁移性能统计（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 1 条）。不要求 Agent 记录每条命令或每阶段的开始/结束、累计时长、等待占比或 token，用量与耗时不进入迁移过程记录和最终报告。

同一 id、相同规格/预检再次 start 仅查询已有轮次；相同执行依据已有未结束轮次时返回它，不重复启动。id 已属于其他输入则拒绝覆盖。已结束轮次仍是原输入的历史记录，不能据此验证已经变化的副本；需要新执行时新建轮次。

监督进程身份按 PID、Linux 启动标识和进程启动时刻核对；身份消失/不符时显示 unknown，保留原状态，不把它等同构建失败、结束或许可重启。先核对日志、实际进程和产物，再决定恢复方式。

工具每 60 秒采样，观察可取得的 CPU affinity、主机负载/内存、cgroup v2 配额/统计和命令进程组。部分 cgroup/进程信息不可读时保留 UNKNOWN；当前活进程的 CPU 增量只是下限，不能当成整个构建的总 CPU 时间。log_activity_observed/cpu_activity_observed 是观察提示；not_observed_or_unknown 不等于卡死或源码不兼容。资源等待需结合实际配额/节流、负载和进程事实调查，不按进程名称推断。

不默认终止其他进程、改服务、整机升级或 renice -20。确需调整本任务并发/优先级或错峰时，说明证据、影响及相应授权。并发依据实际 CPU 配额、内存及项目需求确定，不只看宿主逻辑核数。

## 4. 会话更新与日志

优先使用宿主可见进度与完成通知；CLI 不保证能主动唤醒任意宿主。无原生通知时，稳定长构建每 5 分钟提供一份合并状态，阶段变化、完成、失败立即说明，TODO 持续保留（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 4 条）。工具内部采样不逐条送入模型。

使用宿主异步会话等待同一 wait 调用；宿主提前返回时续用原会话，不重开 sleep/tail/ps 调查。遵守宿主的单次等待限制。摘要默认不超过 4 KiB，完整数据落盘；不要每轮重读相同尾部或整份日志。失败后用 summarize --report <日志> 提取关键错误，再针对缺口调查。

原有安装、源码审阅、最终语法/扫描及产物检查要求继续执行；该助手不自动完成 TODO 或生成迁移通过结论。
