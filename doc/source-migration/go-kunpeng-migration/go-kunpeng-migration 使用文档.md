# `go-kunpeng-migration` 使用文档

直接下载 `migration/source-migration/go-kunpeng-migration` 单目录即可运行，静态分析器内置在 `scripts/plan9-analysis/`，规则资产位于 `assets/plan9-analysis/`。Skill 包含环境准备、依赖分析、源码适配、构建验证和迁移总结 5 个子 Skill。

若将 Skill 复制到用户级或项目级 skills 目录，须连同 `scripts/plan9-analysis/` 与 `assets/plan9-analysis/` 一并复制，保持二者与 Skill 目录的相对位置不变。以下示例从完整仓库根目录执行。

```bash
python3 -B migration/source-migration/go-kunpeng-migration/scripts/plan9-analysis/plan9_analyzer.py version
```

确认返回 `mode=L0-L3` 和 `schema_version=2`。分析器路径错误或版本不符时，应先修复 Skill 目录再启动迁移。

如果待迁移的 Go 项目还包含独立的 `.c`/`.cpp` 源码（非 Go 内嵌 CGO），需把同级的 `cpp-kunpeng-migration` 一并放到同一 skills 目录下。

## 1. 环境要求

| 项目 | 要求 |
| :--- | :--- |
| 服务器 | 鲲鹏 Linux（aarch64）服务器。支持 SVE 的机型（如实测向量长度为 256 位的服务器）会额外编译并实测 SVE 候选；不支持 SVE 的机型使用标量与 NEON |
| 工具链 | 资产验证覆盖 Go 1.16.15 到 1.27.4、GCC 10.3.1、Clang 12.0.1 至 21.1.8；内置 `scripts/plan9-analysis/plan9-cfg` 提取器需要 Go 1.23+ |
| 网络 | 能访问国内镜像（`goproxy.cn`、`mirrors.aliyun.com/golang/`、Kunpeng AI Migration Tool 直链），或提前备好离线包 |
| 磁盘 | 预留项目代码体积 5 倍以上空间，最低 1 GB |
| 权限 | 阶段 1 自动安装写 `/opt/kunpeng-migration/tools` 与系统包，需要 `sudo` 或可写目录；`--no-sudo` 可改为手动安装 |
| x86 机器 | 可选，用于在交付后拉取独立副本打上补丁跑 x86 回归 |

确认目标机是否支持 SVE：`grep -oE '\bsve2?\b' /proc/cpuinfo | sort -u`，有输出即支持。

## 2. 软件准备

阶段 1 先只读探测当前环境与 `/opt/kunpeng-migration/manifest.json`，再由 `scripts/tool_installer.py` 自动补齐缺失或版本不符的工具（Go 工具链、系统 Clang 与 `objdump`、C 编译器、AI Migration Tool、`git`、`file` 与构建系统工具），统一装到 `/opt/kunpeng-migration/tools/<工具>/` 并登记到该文件。工具每台机器安装一次，之后的迁移任务直接复用（`python3 scripts/tool_registry.py list` 可查看已登记项与失效路径）。

复检后会读取项目 Go（`PROJECT_GO`，即第一个满足 `go.mod` 中 `go` 行的 Go）在项目目录下的实际 `GOVERSION` 与 `CGO_ENABLED`，并按实际构建上下文 `ASM_CONTEXT`（`--go-version`、`--amd64-level`、`--cgo` 及适用时的 `--tags`）重扫一次预检。自动装不上的项（Sonic Native 定制工具链、SVE VL、主机架构、磁盘、同级 C/C++ Skill 等）写入 `stage_1_pending_items.md`，在阶段 3 汇总提问；安装结果与失败原因见 `reports/tool_install_report.json`。

必装软件：

| 软件 | 用途 | 检查命令 |
| :--- | :--- | :--- |
| Go（项目要求版本，另需 Go 1.23+ 构建 `scripts/plan9-analysis/plan9-cfg`） | 编译项目并构建分析提取器 | `go version` |
| Python 3.9+ | 运行 Skill 内置编排与校验脚本（仅用标准库） | `python3 --version` |
| git | 初始化工作副本基线、包级检查点及导出补丁 | `git --version` |

按需软件：

| 软件 | 何时需要 | 说明 |
| :--- | :--- | :--- |
| Clang + objdump | 项目含 Plan 9 `.s` 汇编迁移 | 使用系统标准 `clang`（支持 `--target=aarch64-linux-gnu`）与 `objdump` / `llvm-objdump`；普通 Plan 9 迁移由 `scripts/plan9-analysis/plan9_analyzer.py analyze --save-cpg`、`plan9_match.py`、`plan9_plan.py` 与 `c2plan9.py` 完成，生成 Go 1.16+ Plan 9 `.s`，不依赖定制编译器 |
| 定制 LLVM19 与 `asm2arm_tool`（仅 Sonic Native） | 项目含 Sonic Native JIT/SL Loader 专有配置 | 常规 Go Plan 9 迁移不依赖定制编译器或外部反编译器；仅当项目采用 Sonic Native 原路径时按需安装 |
| GCC / `aarch64-linux-gnu-gcc` | CGO 项目原生编译或 x86 交叉编译 | 鲲鹏原生编译使用系统 `gcc` 即可 |
| AI Migration Tool（`ai-migration`，aarch64 版） | 阶段 4 按 `ai_migration_required == true` 扫描 CGO、内联汇编或 C/C++ | 纯 Go 或纯 Plan 9 汇编项目自动跳过；阶段 3 如明确选择 `env_ai_migration=skip_ai_migration`，阶段 4 跳过扫描改为手工核对并记录影响 |
| `benchstat` | 可选，人工复核原始基准日志对比（内置 ABBA 统计检验不依赖它） | `go install golang.org/x/perf/cmd/benchstat@latest` |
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
2. 阶段 3 条件确认：阶段 1 自动补齐工具，阶段 2 只做静态分析（同时盘点 `*_test.go` 引用的 `testdata` 缺失与联网测试，支持用 `--testdata-dir` 重跑），两者均不向用户提问。只有待确认项清单或 `preflight.json` 的 `project.routing.confirmation_blockers` 非空（生成器路线选择、CGO 策略、非 arm64 主机、多模块歧义、缺失 `testdata` 或阶段 1 自动安装失败的工具）时，才在阶段 3 一次性阻塞提问，并逐项确认依赖切换。版本升级走 `state_manager.py switch --kind version`（同主版本且仅在目标架构路径新增实现时可自动升级并在基线构建验证，失败时回滚回到确认流程）。无待确认项且无阻断项时自动锁定路径并直接进入阶段 4。

## 4. 6 阶段流程与三条路径

| 阶段 | 执行内容 | 主要产出 |
| :--- | :--- | :--- |
| 阶段 1 环境检测与准备 | 探测 CPU ISA、工具链、构建系统与磁盘，由 `tool_installer.py` 按涉及路线自动补齐并登记，复检后读取 `PROJECT_GO` 及实际 `GOVERSION`/`CGO_ENABLED` 按 `ASM_CONTEXT` 重扫预检 | `preflight.json`、`tool_install_report.json`、`environment_check_report.md`、`stage_1_pending_items.md` |
| 阶段 2 依赖分析与静态兼容性评估 | 复用 `preflight.json` 静态盘点外部模块、CGO、vendor 二进制、Plan 9 汇编、构建标签、生成器、测试用例与 `testdata` 缺失（`dep_testdata_missing`/`dep_test_network`，支持 `--testdata-dir` 重跑），登记免检命中与待确认项 | `dependency_analysis_<项目名>.md`、`stage_2_pending_items.md`、`stage_2_switch_list.md`、`stage_2_analysis.json` |
| 阶段 3 汇总待确认项与条件确认 | 合并两份待确认项一次问清；决策改变路线时重跑 `tool_installer.py` 与预检（仅 `--stage-reports 1`）；逐项确认后通过 `state_manager.py switch` 完成依赖替换或版本升级（`--kind version`）、校验与回滚；调用 `state_manager.py confirm` 校验全部阻断项并锁定路径 | `migration_state.json`、`user_decisions.md`、`kunpeng_confirmed.md` |
| 阶段 4 源码适配与按包优化 | 按条件运行 AI Migration Tool 扫描（显式选 `env_ai_migration=skip_ai_migration` 时改为手工核对）；修复 CGO、构建配置、`accel-tag`（经 `state_manager.py accel-tag` 逐项登记 `done`/`skipped`）与负向标签互斥（复杂标签通过 Go 1.17+ `gofmt` 转换双兼容头）使 arm64 基线构建通过；`perf-kernel` 路径先 `prioritize` 静态排序（跨包筛查可选用 `scripts/plan9-analysis/plan9_analyzer.py analyze --summary-only`），用已确认的 `BUILD_GO` 运行一次 `scripts/plan9-analysis/plan9_analyzer.py prepare`，再由单 Agent 按包串行运行 `scripts/plan9-analysis/plan9_analyzer.py analyze --save-cpg` 和 `plan9_match.py`，按需用 `plan9_plan.py suggest` 起草建议，编写 `build/csrc/<包>/plan.json`，执行 `plan9_plan.py materialize`（含完整计划校验与 Clang AST 引用核对）和 `c2plan9.py --batch --build-record` 直出单档位 `*_arm64.s`，配合 `render-diff`/`render-float-diff`、1 次 `go_verify_gate.py pkg --stage quick --build-record ... --diff-manifest ...` 及必要的 `go_dual_build_diff.py`，最后用 `state_manager.py entry --source-symbol ... --build-record ... --gate-receipt ...` 登记（混合文件中的私有平台查询经核实后逐个以 `entry --route na` 登记） | `analysis/<tag>/`（源端图、摘要和缺口）、`matching/<tag>/`（迁移摘要、匹配、绑定和剩余计算）、`build/csrc/<包>/plan.json`、`*_arm64.s`、`reports/plan9/<包>/*.build.json`、`entry` 登记 |
| 阶段 5 全仓回归与验收 | 清理临时探针，执行 1 次全仓 `go_verify_gate.py repo`（双架构编译/vet、全仓非竞态、`-short -race`、负向标签回归与旧版 `compat_go` 构建；支持 `--compare-baseline-vet` 区分原有与新增 vet 诊断、`--race-subbuilds` 覆盖插件测试）与 1 次轻量 `plan9_verify_entries.py quick-verify` ABBA（支持 `--entry-tests`/`--entry-benchmarks`/`--baseline-tags` 及 `merge`），再跑 `state_manager.py gate` 放行 | `repo_gate_receipt.json`、`build/verify/abba/final/results.json`、`migration_state.json` |
| 阶段 6 报告、补丁与交付 | `state_manager.py render` 生成三份报告，`migration_workspace.py patch` 校验原码未变并导出补丁、`reports/csrc/` 与 `reports/csrc_manifest.json`（闭合前完成空目录隔离重建核对），闭合阶段 6 后执行 `render --allow-late-render` 刷新最终耗时并按固定结构输出交付回复 | `migration_summary_report.md`、`plan9_operator_optimization_report.md`、`user_decisions.md`、`migration.patch`、`csrc_manifest.json`（按需）、`binary_files.txt`（按需） |

差分驱动须由 `render-diff` 或 `render-float-diff` 通过 `--entry` 声明符号，每次调用候选入口前执行 `hitCount(t, hits, "<符号>")`，运行时指定独立的 `KP_DIFF_MANIFEST`，确保 `pkg --stage quick` 能校验每个 `--expect-symbol` 均有正整数命中。

阶段 4 按[逐包操作说明](../../../migration/source-migration/go-kunpeng-migration/source-migration-scan/references/plan9/plan9-operator-workflow.md)执行。`BUILD_GO` 取阶段 3 确认的 `asm_judgment_context.go_bin`，与项目的 `PROJECT_GO` 分开传入。源端分析保留 CPG，Skill 读取同一标签的证据并匹配 ARM64 三库。匹配失败或证据过期必须停下核对，禁止沿用旧结果。

三条执行路径在阶段 3 锁定后严禁擅自切换。
- `perf-kernel`：含可迁移 `amd64` `.s` 汇编（或含生成器但用户选 `skill-builtin`），阶段 4 通过 `plan9_match.py` 匹配三库资产，再用 `plan9_plan.py` 与 `c2plan9.py` 为所有可迁移 `.s` 产出并验证 `*_arm64.s`，严禁回退纯 Go。
- `generator`：含 `avo` 或 Sonic Native 生成器且用户选择沿用原生成器路线，生成器产物由 `avo` 或 `asm2arm_build.py` 生成，同仓其余手写 `.s` 统一由 `plan9_match.py` 匹配三库资产，再用 `plan9_plan.py` 与 `c2plan9.py` 生成。
- `lightweight`：仅适用于纯 Go 项目，或整文件均为无参无返回空探测且 ARM64 已有唯一同名空实现的 `hw-probe` 项目；混合文件不得整文件跳过，其中的计算入口必须实际交付。

## 5. 工作目录、产物与续跑

统一工作目录位于：`/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks/<源码目录名>-<YYYYMMDD-HHMMSS>`（同秒重名追加 `-2`、`-3`）。原始 `SOURCE_ROOT` 全程只读，所有修改均在保留原始目录名的工作副本 `$WORK_DIR/source/<源码目录名>` 中完成。

正常结束时的核心交付物位于 `$WORK_DIR/reports/`：
- `migration_summary_report.md`：重要提示与建议、各阶段执行时长、待验证与未实测项、修改文件清单、依赖切换与迁移过程摘要。
- `user_decisions.md`：阶段 3 的逐条用户决策（问题、选择与备注）。
- `plan9_operator_optimization_report.md`：各目标包、`*_arm64.s` 产出情况及同入口 ABBA 性能实测对比。
- `migration.patch`：基于初始基线的全量文本补丁，交付前逐字节复核 `SOURCE_ROOT` 未被改动。
- `plan9/<包>/*.build.json`：存在 `c2plan9` 入口时的逐入口生成记录（含签名、编译参数、源与头文件及计划摘要）。
- `csrc/` 与 `csrc_manifest.json`：存在 `c2plan9` 入口时导出的 C 源归档与再生清单（含文件摘要、批次与隔离重建命令）。
- `binary_files.txt`：存在未纳入文本补丁的二进制变动时自动记录。

中断后需要续跑时，仍使用原 `WORK_DIR` 和 `taskId`，先执行 `migration_workspace.py check --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"` 核对原源码基线一致，再读取 `reports/migration_state.json` 恢复当前阶段与未完成目标；严禁删掉重来或跳过全仓校验输出不完整补丁。

## 6. 异常情况与处理约定

- 缺少源码路径或工作目录无写权限：立即反问用户补齐路径或确认可写目录，不盲目搜索服务器磁盘。
- 私有 Go 模块鉴权失败：严禁扫描服务器其他目录，直接向用户询问已下载的本地仓路径，再按 `state_manager.py switch` 流程切换，不要直接改 `go.mod`。
- 目标机非鲲鹏 ARM64：先由用户确认是否继续做交叉编译，实机回归与性能项按实标记待验证，交叉编译通过不能替代真机测试。
- 计划校验与受控生成失败：`plan9_plan.py materialize` 失败或出现 `pending` 项时，必须按入口与区域补证后重新物化，严禁跳过校验另写未登记整核；最终交付严禁使用 `--allow-partial`（该选项仅在设置 `KUNPENG_MIGRATION_ALLOW_PARTIAL=1` 时生效，且会写入 `partial_bypass` 阻断阶段 6 闭合）。
- 编译排错不收敛：以 `migration_state.json` 的 `fixes` 记录为准，同一错误摘要累计 3 次或总条数超过 20 时停止自动重试，向用户报告现有日志与瓶颈并请求指导。
- 无基准包或性能不达标：缺基准时先用 `go_verify_gate.py render-bench` 生成微基准再做 ABBA；小于 128B 的小输入退化超过 3% 时须补长度阈值分派或登记豁免原因；拷贝/扫描/归约类内核须实测 NEON（可行时含 SVE）后再决定是否采纳标量档，严禁放弃汇编回退纯 Go。
