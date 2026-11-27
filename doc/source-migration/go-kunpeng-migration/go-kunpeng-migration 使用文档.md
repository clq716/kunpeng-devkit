# `go-kunpeng-migration` 使用文档（v9.0）

把仓库下的 `migration/source-migration/go-kunpeng-migration` 整个目录复制到用户级或项目级 skills 目录即可使用（目录内已包含 `environment-prepare`、`dependency-analysis`、`source-migration-scan`、`sourcecode-build-verify`、`migration-summary` 5 个子 Skill）。

如果待迁移的 Go 项目还包含独立的 `.c`/`.cpp` 源码（非 Go 内嵌 CGO），需把同级的 `cpp-kunpeng-migration` 一并放到同一 skills 目录下。

## 1. 环境要求

| 项目 | 要求 |
| :--- | :--- |
| 服务器 | 鲲鹏 Linux（aarch64）服务器。支持 SVE 的机型（如实测向量长度为 256 位的服务器）会额外编译并实测 SVE 候选；不支持 SVE 的机型使用标量与 NEON |
| 工具链 | 资产验证覆盖 Go 1.16.15 到 1.27.4、GCC 10.3.1、Clang 12.0.1 至 21.1.8；内置 CPG 提取器需要 Go 1.23+ |
| 网络 | 能访问国内镜像（`goproxy.cn`、`mirrors.aliyun.com/golang/`、Kunpeng AI Migration Tool 直链），或提前备好离线包 |
| 磁盘 | 预留项目代码体积 5 倍以上空间，最低 1 GB |
| 权限 | 阶段 1 自动安装写 `/opt/kunpeng-migration/tools` 与系统包，需要 `sudo` 或可写目录；`--no-sudo` 可改为手动安装 |
| x86 机器 | 可选，用于在交付后拉取独立副本打上补丁跑 x86 回归 |

确认目标机是否支持 SVE：`grep -oE '\bsve2?\b' /proc/cpuinfo | sort -u`，有输出即支持。

## 2. 软件准备

阶段 1 先只读探测当前环境与 `/opt/kunpeng-migration/manifest.json`，再由 `scripts/tool_installer.py` 自动补齐缺失或版本不符的工具（Go 工具链、系统 Clang 与 `objdump`、C 编译器、AI Migration Tool、`git`、`file` 与构建系统工具），统一装到 `/opt/kunpeng-migration/tools/<工具>/` 并登记到该文件。工具每台机器安装一次，之后的迁移任务直接复用，不再重复构建或解压（`python3 scripts/tool_registry.py list` 可查看已登记项与失效路径）。自动装不上的项（Sonic Native 定制工具链、SVE VL、主机架构、磁盘、同级 C/C++ Skill 等）写入阶段 1 待确认项，在阶段 3 汇总提问后处理；安装结果与失败原因见 `reports/tool_install_report.json`。

必装软件：

| 软件 | 用途 | 检查命令 |
| :--- | :--- | :--- |
| Go（项目要求版本，且含 Go 1.23+ 用于内置 CPG） | 编译项目并构建分析提取器 | `go version` |
| Python 3.9+ | 运行 Skill 内置编排与门禁脚本（仅用标准库） | `python3 --version` |
| git | 初始化工作副本基线、包级检查点及导出补丁 | `git --version` |

按需软件：

| 软件 | 何时需要 | 说明 |
| :--- | :--- | :--- |
| Clang + objdump | 项目含 Plan 9 `.s` 汇编迁移 | 使用系统标准 `clang`（支持 `--target=aarch64-linux-gnu`）与 `objdump` / `llvm-objdump`，由 Skill 内置 `scripts/c2plan9.py` 编译并生成 Go 1.16+ Plan 9 `.s`，无需定制 LLVM |
| 定制 LLVM19 与 `asm2arm_tool`（仅 Sonic Native） | 项目含 Sonic Native JIT/SL Loader 专有配置 | 常规 Go Plan 9 迁移不依赖任何定制编译器或外部反编译器；仅当项目采用 Sonic Native 原路径时按需安装 |
| GCC / `aarch64-linux-gnu-gcc` | CGO 项目原生编译或 x86 交叉编译 | 鲲鹏原生编译使用系统 `gcc` 即可 |
| AI Migration Tool（`ai-migration`，aarch64 版） | 阶段 4 按 `ai_migration_required == true` 扫描 CGO、内联汇编或 C/C++ | 纯 Go 或纯 Plan 9 汇编项目无需安装，阶段 4 自动跳过 |
| `benchstat` | 可选，人工复核原始基准日志对比（流程内置 ABBA 统计检验不依赖它） | `go install golang.org/x/perf/cmd/benchstat@latest` |
| `make` / `bazel` / `blade` / `ripgrep` / `perf` / 鲲鹏 KSL | 按项目构建系统或调优需要选用 | Bazel 需配好 arm64 平台；Go 目标建议 Blade 3.0+ |
| `cpp-kunpeng-migration` Skill | 项目含独立 C/C++ 源码 | 需与本 Skill 安装在同一级目录下 |

## 3. 触发方式与交互时机

用自然语言提出迁移或排查诉求即可触发，推荐首条提示词：

```text
请用 go-kunpeng-migration 把 <项目绝对路径> 迁移到鲲鹏（arm64），同时保持 x86 可编译。
```

只执行单个环节时，可对应说明需求（如仅检查机器环境、仅评估依赖兼容性、仅适配源码、仅双架构回归排错或仅导出最终报告与补丁）。

用户主要在两个时机介入：
1. 启动时任务复用：若固定任务根目录下已存在同 `source_root` 的未完成任务，助手会先询问继续原任务还是新建任务。
2. 阶段 3 条件确认：阶段 1 自动补齐工具、阶段 2 只做静态分析，都不会提问。只有当待确认项清单或 `preflight.json` 出现阻断项（生成器路线选择、CGO 策略、非 arm64 主机、多模块歧义，或阶段 1 自动安装失败的工具）时，才在阶段 3 一次性阻塞提问，并逐项确认依赖切换。无待确认项时自动确认并直接进入阶段 4。

## 4. 6 阶段流程与三条路径

| 阶段 | 执行内容 | 主要产出 |
| :--- | :--- | :--- |
| 阶段 1 环境检测与准备 | 运行只读预检脚本采集 CPU ISA、Go/Clang/AI Migration Tool 工具链、构建系统与磁盘 | `preflight.json`、`environment_check_report.md`、`stage_1_pending_items.md` |
| 阶段 2 依赖分析与静态兼容性评估 | 复用预检结果产出逐模块静态结论、汇编与标签清单、待确认项与待切换清单 | `dependency_analysis_<项目名>.md`、`stage_2_pending_items.md`、`stage_2_switch_list.md` |
| 阶段 3 汇总待确认项与条件确认 | 合并两份待确认项一次问清，逐项确认后登记免检清单并在副本内切换依赖、校验与回滚，最后锁定路径 | `migration_state.json`、`user_decisions.md`、`kunpeng_confirmed.md` |
| 阶段 4 源码适配与按包优化 | 按条件运行 AI Migration Tool 扫描，修复 CGO、构建配置、`accel-tag` 与负向标签互斥使 arm64 基线编译通过；`perf-kernel` 路径静态排序后由单 Agent 按包串行跑 CPG、三库算子匹配与 `c2plan9.py`（自动挂载 `atoms/primitives/`，直出单档位 `*_arm64.s`），并运行 1 次 `pkg --stage quick` 完成快速校验 | `*_briefs.md`、`*_arm64.s`、`entry` 登记 |
| 阶段 5 全仓回归与验收 | 清理临时探针，执行 1 次全仓 `repo`（双架构编译/vet、全仓非竞态、`short -race` 与负向标签回归）与 1 次轻量 `quick-verify` ABBA，再跑 `state_manager.py gate` 放行 | `repo_gate_receipt.json`、`build/verify/abba/final/results.json`、`migration_state.json` |
| 阶段 6 报告、补丁与交付 | `state_manager.py render` 生成总结报告与算子报告，`migration_workspace.py patch` 导出补丁，闭合阶段 6 后按固定结构输出交付回复 | `migration_summary_report.md`、`plan9_operator_optimization_report.md`、`user_decisions.md`、`migration.patch` |

三条执行路径在阶段 3 锁定后严禁擅自切换：
- `perf-kernel`：含可迁移 `amd64` `.s` 汇编（或含生成器但用户选 `skill-builtin`），阶段 4 通过三库资产与 `c2plan9.py` 为所有可迁移 `.s` 产出并验证 `*_arm64.s`，不回退纯 Go。
- `generator`：含 `avo` 或 Sonic Native 生成器且用户选择走原生成器路线，生成器产物由 `avo` 或原路径生成，同仓其余手写 `.s` 统一走三库算子 + `c2plan9.py`。
- `lightweight`：纯 Go 项目或仅含静态 CPU 能力探测 `hw-probe`（无任何可迁移计算 `.s`），阶段 4 修完构建标签并完成基线构建后直接进入阶段 5，验收通过后进阶段 6。

## 5. 工作目录、产物与续跑

统一工作目录位于：`/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks/<源码目录名>-<YYYYMMDD-HHMMSS>`（同秒重名追加 `-2`、`-3`）。原始 `SOURCE_ROOT` 全程只读，所有修改均在工作副本 `$WORK_DIR/source` 中完成。

正常结束时的核心交付物位于 `$WORK_DIR/reports/`：
- `migration_summary_report.md`：重要提示与建议、各阶段执行时长、待验证与未实测项、修改文件清单、依赖切换与迁移过程摘要。
- `user_decisions.md`：阶段 3 的逐条用户决策（问题、选择与备注）。
- `plan9_operator_optimization_report.md`：各目标包、`*_arm64.s` 产出情况及同入口 ABBA 性能实测对比。
- `migration.patch`：基于初始基线的全量文本补丁，交付前会逐字节复核 `SOURCE_ROOT` 未被改动。

中断后需要续跑时，仍使用原 `WORK_DIR` 和 `taskId`，先执行 `migration_workspace.py check --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"` 核对原源码基线一致，再读取 `reports/migration_state.json` 恢复当前阶段与未完成目标；严禁删掉重来或跳过全仓校验输出不完整补丁。

## 6. 异常情况与处理约定

- 缺少源码路径或工作目录无写权限：立即反问用户补齐路径或确认可写目录，不盲目搜索服务器磁盘。
- 私有 Go 模块鉴权失败：严禁扫描服务器其他目录，直接向用户询问已下载的本地仓路径并在工作副本 `go.mod` 添加 `replace`。
- 目标机非鲲鹏 ARM64：先由用户确认是否继续做交叉编译，实机回归与性能项按实标记待验证，交叉编译通过不能替代真机测试。
- 编译排错不收敛：同一错误摘要连续修复 3 次仍未变化或累计尝试超过 20 次时停止自动修改，向用户报告现有日志与瓶颈并请求指导。
- 无基准包或性能不达标：缺基准时先用 `go_verify_gate.py render-bench` 生成微基准再做 ABBA 筛选；拷贝/扫描/归约类内核须实测 NEON（可行时含 SVE）后再决定是否采纳标量档，严禁放弃汇编回退纯 Go。
