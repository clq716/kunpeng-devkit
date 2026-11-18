# 六阶段执行主线

## 1. 使用方式与任务约定

1. 按本文顺序执行六个阶段。阶段分支读取对应参考文档，处理后回到当前阶段；按需读取报告和相关日志。
2. 先按 [SKILL.md 的工作目录约定](../SKILL.md#4-工作目录约定) 确定 `TASKS_ROOT / SOURCE_ROOT / TASK_ID / WORK_DIR / PROJECT_ROOT / target_python`，在阶段 1 确认原始路径后初始化六类子目录。以下命令从技能根目录运行；所有项目检查使用 `PROJECT_ROOT` 副本。
3. Agent 在 `$WORK_DIR/progress.md` 先记录实际加载的 Skill 绝对路径、版本及入口能力，再记录 `task_id / source_root / work_dir / project_root`、目标解释器、依赖入口/extras、来源、排除范围，以及决定、命令、退出码和证据路径；六阶段状态以 reports/task-status.json 为准，不再维护第二套阶段表。切换 Shell 或会话后，按该文件恢复路径变量和当前步骤，并将 `TMPDIR / TEMP / TMP` 重新指向 `$WORK_DIR/build/tmp`。
4. 固定工具写入各自的新输出目录，只准备父目录，不能先 mkdir 输出叶目录；过程材料放 `reports/`、最终交付放 `output/`、wheel 放 `downloads/`、venv/pyc 放 `build/`、日志放 `logs/`。env-scan 等每次使用未存在的轮次路径；DevKit -o 才按工具要求先创建。重跑不覆盖旧结果，原项目始终只读。
5. 任一阶段缺少解释器、工具、系统组件或依赖制品时，先读[组件获取与安装](component-installation.md)。Agent 提出具体方案，沿用已有授权或集中确认后实际安装、验证并续作；不是一遇到缺失就结束并交给用户安装。

## 2. 阶段 1：确认输入

先确认任务根存在且可写，再初始化变量和任务目录；下例路径需替换为实际输入。新任务不可覆盖既有目录，继续已有任务则恢复 progress.md，不执行初始化。

```bash
set -uo pipefail
TASKS_ROOT=/opt/kunpeng-migration/source-migration/python-arm-migration/tasks
SOURCE_ROOT=/data/python-project
target_python=/usr/bin/python3
test -d "$TASKS_ROOT" || exit 1
test -w "$TASKS_ROOT" || exit 1
test -d "$SOURCE_ROOT" || exit 1
TASK_BASE="$(basename -- "$SOURCE_ROOT")-$(date +%Y%m%d-%H%M%S)"
TASK_ID="$TASK_BASE"
task_suffix=2
while [ -e "$TASKS_ROOT/$TASK_ID" ] || [ -L "$TASKS_ROOT/$TASK_ID" ]; do
  TASK_ID="${TASK_BASE}-${task_suffix}"
  task_suffix=$((task_suffix + 1))
done
WORK_DIR="$TASKS_ROOT/$TASK_ID"
PROJECT_ROOT="$WORK_DIR/source/$(basename -- "$SOURCE_ROOT")"
mkdir -m 700 -- "$WORK_DIR" || exit 1
mkdir -p -- "$WORK_DIR"/{source,reports,output,downloads,build,logs} || exit 1
mkdir -m 700 -- "$WORK_DIR/build/tmp" || exit 1
export TMPDIR="$WORK_DIR/build/tmp"
export TEMP="$TMPDIR"
export TMP="$TMPDIR"
```

1. **输入**：用户给定项目与目标环境；已有依赖材料和迁移约束。
2. 确认本次根项目/子项目对应的 `SOURCE_ROOT`，先检查任务根、工具 Python 及工具依赖。引导条件不足时按[组件获取与安装](component-installation.md#2-引导与安装位置)准备并执行必要方案；任务根可用后按工作目录约定初始化新任务，记录 taskId、路径与已获准的安装，再准备好工具环境，在任何项目扫描前复制源码：

```bash
ai-migration python-arm-migration copy-project --project "$SOURCE_ROOT" \
  --output-dir "$PROJECT_ROOT"
```

3. 确认副本复制完整，记录范围和排除项。随后确认目标解释器、需要启用的 extras、实际依赖入口与 lock 的权威性。入口还不明确时可先对副本执行阶段 2 的只读扫描，再回到本步；不混合 examples、测试或无关子项目的依赖。
4. 确认现有 wheel 的来源，或可使用的索引与文件域名，以及 DevKit RC1 工具包或已有安装。项目配置或日志中出现的地址不构成授权。已有明确授权继续使用；缺工具或缺来源授权时，查明包/版本、来源、位置和实际命令，集中确认具体安装方案，确认后由 Agent 执行；只把确需用户提供的访问条件/材料交给用户。
5. **产物**：标准任务目录、源码副本和初始 `progress.md`。**继续条件**：副本有效，输入范围与授权明确。复制失败时保留半成品并记录阻断，不将其作为后续检查输入；没有找到依赖文件不代表零依赖。

## 3. 阶段 2：检查项目与环境

1. **输入**：已确认的项目根、目标解释器；输入未明确时只做能独立完成的静态调查。
2. 确认所选目标解释器可执行；不存在、版本冲突或缺少必要环境组件时，按[组件获取与安装](component-installation.md)准备匹配版本并验证，禁止无关系统默认版本切换。随后采集目标环境，记录退出码与报告位置：

```bash
ai-migration python-arm-migration env-scan --project "$PROJECT_ROOT" \
  --target-python "$target_python" --output-dir "$WORK_DIR/reports/environment"
```

3. 读取 `target-environment.json` 的 `blockers / effective_uid / os_release / python`。按问题区分可安装组件与主机/账号/输入条件；可补齐的组件按安装流程解决并复查，真实权限或主机条件不能满足时记录原因。具备真实 ARM 执行环境后，Agent 根据发行版和版本确认 DevKit 的 `target_os` 参数，不以 Linux 内核版本代替 OS 字典选择。
4. 按 [扫描操作](scan-checklist.md) 完成“RC1 工具准备 → DevKit Python 扫描 → 报告归一化 → 内置补充扫描 → Agent 交叉复核”。工具入口、实际版本、目标 OS、命令、退出码、扫描范围和报告路径写入 `progress.md`。已完成且输入未变的补充扫描可沿用现有报告。
5. **产物**：环境报告、DevKit 原始报告/file_list、`devkit-report.json`、内置 `scan-report.json` 及复核记录。`COMPLETE` 为扫描覆盖状态，不代表库兼容或迁移通过（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 6 条）。工具缺失、执行/解析失败或覆盖不完整时记录缺口，继续独立检查；无小写 `.py` 文件时，DevKit 记 NOT_APPLICABLE。依赖安装与构建仍要求真实 aarch64 Linux；其他主机仅交付预检结果。

## 4. 阶段 3：准备与确认依赖

1. **输入**：确认的依赖入口/extras/lock、实际目标环境、获准来源或 wheelhouse。
2. 阅读 [dependencies.md](dependencies.md)。Python 包依赖按“确认输入与所用 API → 获取候选元数据/解析约束 → 补齐必要源码候选 → 检查 wheel → 安装/最小探针”处理；DevKit 原生库线索按该文档第 7 节独立复核，不作为 pip 依赖输入。
3. 按[目标解释器](target-interpreters.md)创建兼容目标的任务 venv，使用同一环境的 pip 下载/解析/安装，保留命令、退出码和相关报告。缺 pip/venv、来源未授权、wheelhouse 不完整时进入安装确认流程；确认后由 Agent 下载、检查、解析并继续实际安装和 pip check。Agent 核对 marker、版本范围、传递依赖和来源。
4. **产物**：依赖选择记录、导出文件、wheel/pip 报告或零依赖依据，以及过程记录中的原生调查依据。**继续条件**：安装须有完整获准 wheel 图；原生库按实际位置、架构、用途与构建必要性判断，字典等级不直接授予兼容结论或修改许可。可取得的缺失材料先按安装方案获取；用户拒绝、实际权限不足、无兼容制品或获取/验证失败时记录具体缺口，继续独立计划和语法检查。

## 5. 阶段 4：制定并执行迁移修改

1. **输入**：扫描发现、依赖结论和用户既有约束；先读 [build-and-safety.md](build-and-safety.md#1-迁移修改)。
2. Agent 在 progress.md 的问题表写计划（复杂时另写 migration-plan.md）：逐项记录问题/位置、事实、影响、建议修改或保留原因、验证方法。区分有依据的配置修改与尚未确认的 ABI、SIMD、原生功能问题。
   原生组件先核对符合约束的 ARM64 制品或已获准的项目自身构建方式；能处理的由 Agent 完成并验证，不因 `.so` 或 C 扩展类型直接转人工（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 3 条）。仍需专项适配的对象按[交付说明](reporting.md)记录准确位置、调查范围和用户行动。
3. 沿用阶段 1 已创建并经过检查的 `PROJECT_ROOT`，核对其路径与 `progress.md` 一致。进入修改阶段时不重新复制，不覆盖已有进度；输入变化先按断点续作规则处理。
4. 在副本中实施已有授权且依据充分的最小修改，保存实际 diff 到 `$WORK_DIR/output/migration.patch` 并记录原因。副本不含 `.git` 时，按实际变更文件与可读取的原项目或已保存基线比较生成 patch；读取失败先处理条件，不能视作新增，排除复制排除项、下载和生成产物；没有必要修改时记录“无补丁”。需要额外范围/授权的动作先完成可独立执行的工作，记录剩余问题。
5. ctypes 加载点、相关路径或加载配置变化时，按扫描指南用新轮次目录复扫并复核，随后进入构建；其他变更按实际影响选择重跑范围。**产物**：更新后的副本、计划、patch 和适用的复扫结果。未知原生风险保持未解决，不强行生成补丁。

## 6. 阶段 5：构建验证

1. **输入**：工作副本、相同目标解释器、已确认的依赖输入和 wheel。
2. 按 [五个关卡](build-and-safety.md#2-五个构建关卡) 逐项记录。语法检查只编译、不导入项目：

```bash
ai-migration python-arm-migration compile --project "$PROJECT_ROOT" \
  --target-python "$target_python" --output-dir "$WORK_DIR/build/source-compile"
```

3. 依赖图完整时执行离线安装与 `pip check`；原生文件复查与适用打包按参考文档执行。缺运行/构建 wheel、编译工具或头文件时，完成安装确认和实际准备后回到该关卡；不能把已经获准且可执行的安装留作待办。某项仍不具备条件时，不跳过其他独立关卡。
4. 命令失败时保留退出码与日志，按 [diagnostics.md](diagnostics.md) 调查；不以取巧方式求通过（见 [全局规则](../SKILL.md#2-全局规则各阶段通用) 第 5 条）。
5. **产物**：编译报告、pip/构建日志、适用时 wheel 和副本复查报告；五个关卡各自的实际结果。

## 7. 阶段 6：交付

1. 按[交付说明](reporting.md)和[报告模板](../assets/final-report.md)整理 `$WORK_DIR/reports/delivery-summary.json`，调用 render-report 生成 output/final-report.md；不另写第二套结论。文件位置以最终 `PROJECT_ROOT` 为准，证据路径相对 `WORK_DIR`；无改动或无人工事项时明确说明。
2. 根据[结论规则](build-and-safety.md#3-最终结论)在 `progress.md` 内部保留真实检查与任务状态，用于续作。最终报告和用户沟通用具体处理结果和问题位置组织，不以整体构建状态概括项目，也不把未处理/未核验内容写成全部完成。
3. 交付前重新核对每个人工事项的文件、行号、引用内容与最终副本一致；二进制列路径/归档成员及关联加载/构建位置，无源码行号时不编造。记录已调查的替代来源、未采用原因、受影响模块、所需材料和后续验证；环境/权限/材料不足单列条件。
4. 实际调用 render-report 后核对 Markdown 文件、数据指纹及证据链接，再完成阶段 6；不能只写正文或命令清单而跳过生成。更新 `progress.md`，向用户明确给出 Markdown 路径，同时交付副本、patch、修改清单和关键证据。已解决事项移出人工清单；检查未执行的实际条件和未验证的导入/运行/业务/性能/部署范围如实保留。

## 8. 断点续作与输入变化

1. **输入未变且仅中断**：继续明确指定的 `TASK_ID`，读取 `$WORK_DIR/progress.md`、已有报告和实际文件，核对 `source_root / work_dir / project_root`、目标解释器与当前现场，续作第一个未完成动作。保留原 taskId 和副本；不完整输出保留，重跑时使用新的阶段输出目录和轮次日志。
   长构建先读取原 job-id 的 build-job status，并按[后台恢复规则](long-builds.md#3-记录恢复和资源事实)处理；前台会话中断不等于构建已停止。starting/running 且身份有效时续用 wait，不终止、不重复启动，也不修改其相关输入；已完成时核对真实退出码、输入及产物。unknown 先调查实际进程/日志，不自动新开同一构建；确需修复重建时确认原轮次已结束，再采用新轮次。
2. **输入发生变化**：由 Agent 判断影响，按 [重跑范围](diagnostics.md#3-输入变化后的重跑范围) 重新执行。旧报告可以帮助调查，但不能代表新输入结果。
3. **变化不明或目录混杂**：保留当前现场，建立新任务，从阶段 1 重新确认输入。
4. **工具出错**：保存错误、退出码和已有产物，记录受影响动作。可采用等价且符合执行边界的操作并说明替代方式；其他独立检查继续执行。
5. **安装中断或补齐条件**：先核对相关进程、包管理器锁、已安装版本、venv、下载文件及日志，再按[安装恢复](component-installation.md#5-验证与恢复)继续；不删除系统包管理器锁，不重复执行仍在运行的安装，不因重连而重新请求仍适用的确认。
