# 异常处理与兜底约定（Fail-Safe，按需读取）

> 当用户输入缺少关键信息、运行主机非鲲鹏 ARM64，或脚本/工具报错及返回空结果时读取。禁止在卡壳时猜测或编造结论。

## 1. 输入不完整或有歧义时的反问清单

通过助手阻塞提问工具一次问清后再继续：

| 异常情形 | 必须反问的问题 | 禁止动作 |
|---|---|---|
| 未提供 `SOURCE_ROOT` 或路径不存在 | 请提供待迁移 Go 项目的有效绝对路径。 | 禁止猜测路径或扫描无关目录 |
| 根目录无 `go.mod`/`go.work` 且含多个业务子模块 | 请确认本次迁移针对哪个子模块或全部模块。 | 禁止擅自只迁其中一个模块 |
| 运行主机为 `x86_64` 而非鲲鹏 `aarch64` | 本机无法跑 ARM64 实测与 DevKit，请确认是仅做静态适配与交叉编译，还是切换到鲲鹏主机执行。 | 禁止把交叉编译结果宣称为运行通过 |
| 私有模块拉取报鉴权失败 | 请提供该私有仓库在本地的已下载路径，用于添加 `replace`。 | 严禁搜索服务器其他目录 |

## 2. 工具失败或空返回时的降级与中止规则

| 触发条件 | 确定性动作 | 恢复或出口 |
|---|---|---|
| `preflight_scan.py` 报错或返回 `no_go_sources` | 立即中止并提示确认是否为 Go 仓库，不进入 Phase 2。 | 核实路径或改用对应语言 Skill |
| `go_verify_gate.py profile` 返回空基准或 0% 采样 | 严禁跳过汇编改造；按 `.s` 文件行数降序排队。 | Phase 4 内用 `render-bench` 补标准微基准 |
| `plan9-cfg/prepare.py` 在弱网/离线环境失败 | 禁止静默降级；转读 [offline-dependencies.md](offline-dependencies.md)。 | 指向主机已有 `Go >= 1.23` 或 tarball 并传 `--build-go` |
| `c2plan9.py` 缺 Clang、报签名错位或外部 `BL` 调用 | 缺 Clang 时在 Phase 2 询问安装授权；签名错位按提示对齐 Go/C 位宽；外部 `BL` 须移回 Go 宿主层（同文件 `static` 慢路径辅助函数已默认自动支持，合并栈深须 `<= 512B`）。 | 对齐签名或消除外部调用后重跑 `c2plan9.py` |
| `plan9_verify_entries.py` 噪声大或 `<128B` 退化 `> 3%` | 切 `--rounds-adaptive` 加锁复测；非单调用短核补长度 `cutoff` 并传 `--cutoff-applied`。 | 不得退回纯 Go |
| `migration_workspace.py wt-merge` 冲突 | 保持现场中止合并，定位冲突文件手动解决。 | 解决后重跑 `pkg --stage fast/full` |
| 含独立 C/C++ 但未安装 `cpp-kunpeng-migration` | 将该项记为阻塞项并停止 C/C++ 适配，见 [cpp-delegation.md](../source-migration-scan/references/cpp-delegation.md)。 | 安装同级 Skill 后重跑 Phase 4 |
| 同一错误连续 3 次修复无进展或总尝试超 20 次 | 停止自动重试，汇总报错日志与已试措施请求用户介入。 | 不得跳过失败直接导出补丁 |
