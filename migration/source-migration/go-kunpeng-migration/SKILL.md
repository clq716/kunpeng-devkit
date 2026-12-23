---
name: go-kunpeng-migration
description: 当用户需要把 Go 项目从 x86 迁到鲲鹏或其他 Linux ARM64、修复 aarch64 编译与构建标签问题、或为 x86 汇编和 CGO 补齐并优化 ARM64 实现时使用本 Skill（只说迁到 ARM 或提升 ARM64 性能也触发）。不适用于纯 C/C++、Java、SQL、Docker 镜像迁移与非 Linux/arm64 平台。
license: MulanPSL-2.0
compatibility: 需要 Linux/arm64（鲲鹏）目标环境（或具备 Go 交叉编译能力）、Go、标准 Clang + objdump（供 `c2plan9.py` 编译转化 Plan 9 汇编）、Python 3.9+ 与 git；涉及 CGO 需 GCC 与 AI Migration Tool（`ai-migration`）；仅当项目使用 Sonic Native 专有链时才需定制 LLVM19 与 `asm2arm_tool`。
metadata:
  author: Kunpeng DevKit
---

# Go 项目鲲鹏（ARM64）迁移与优化 Skill

## 基本原则

1. 双架构兼容与补丁隔离：通过 `//go:build` + `// +build`（兼容 Go 1.16+）或构建配置隔离修改，不破坏 `amd64`；严禁混入无关 Go 语法糖重构（如 `min()`/`for range N`）。
2. 原始源码只读，补丁交付：全程不得修改 `SOURCE_ROOT`，在 `WORK_DIR/source/<源码目录名>` 工作副本内修改验证，收尾导出 `$WORK_DIR/reports/migration.patch`（见 [migration-workspace.md](references/migration-workspace.md)）。
3. 强制 ARM64 汇编改造，禁止 Go 源码回退：除 `hw-probe` 外，存在可迁移 `amd64` `.s` 必须产出并验证 `*_arm64.s`，严禁降级为 `lightweight`，或将可迁移 `.s` 标为 `pure-go-fallback`、`pure-go-verified`、`na`。唯一的例外是按性能理由交付纯 Go：交付策略选 `perf-first`、ARM64 候选在每个实测长度上都退化的 ABBA 回执、人工签收三把锁齐备，经 `state_manager.py entry --route perf-justified-pure-go` 登记，缺一把都不得交付。Sonic Native 作用域文件不在此列，其 arm64 产物按 [native-loader-migration.md](source-migration-scan/references/native-loader-migration.md) 由 `asm2arm_tool` 从 C 源码生成。
4. 阶段 1 自动补齐工具、阶段 2 只读：阶段 1 探测后由 `tool_installer.py` 自动安装缺失或版本不符的工具并登记到机器级登记表；阶段 2 只做静态分析，严禁试编译、运行探针、下载依赖或改动工作副本；需用户决策的项汇总到阶段 3 一次问清，确认后再切换依赖。
5. 单层快速验证：阶段 4 按算子库推荐直出单档位 `*_arm64.s`，每包完成修改后仅运行 1 次 `pkg --stage quick`（编译与 `.abi0` 符号校验）；差分预言机对同一入口默认最多 3 次失败尝试，候选文件变了才计一次，用完返回退出码 3 并停机转人工；阶段 5 运行 1 次全仓 `repo` 与轻量 `quick-verify` ABBA 验收，退化时调优后带 `--retune-of` 重测 1 次。严禁对负向标签叠加 `-race`。
6. 阶段 4 先用独立工具 `plan9-analyzer` 提取源端证据，再用 `scripts/plan9_match.py` 调用本 Skill 的 `scripts/asset_registry.py` 匹配 `assets/plan9-arm64/` 三库。名称、ISA 与指令特征只用于召回，只有适用性为 `full` 的直出层内核可直接编译，摘要 `References` 行里的参考层只作阅读材料；其余入口由标准 Clang 配合 `scripts/c2plan9.py` 把经 `scripts/plan9_plan.py materialize` 校验的 C 编译为 Go 1.16+ Plan 9 `WORD $0x...`。
   `c2plan9.py` 自动挂载 `atoms/primitives/`；SVE 直接用 `-march armv8-a+sve` 的 VLA 写法。仅 Sonic Native 专有链使用 `asm2arm_tool`。严禁手改机器码或栈元数据，严禁跳过计划校验另写未登记的整核。
7. 按包串行与交付检查：阶段 4 由单 Agent 在 `$PROJECT_ROOT` 内按包串行推进（`next-batch --max-parallel 1`），严禁派发子 Agent 并行修改；严禁生成 `CONTINUATION_NOTES.md` 或使用 `--allow-partial`。`--allow-partial` 只在设置 `KUNPENG_MIGRATION_ALLOW_PARTIAL=1` 时生效，用过之后阶段 6 闭合会被拒绝。
8. 按需加载、保持通用、不在 Skill 内嵌自测：参考文档按触发条件读取，禁止启动时批量预读。

## 工作目录约定

使用完整仓库的 `tools/plan9-analyzer`，或先将 `PLAN9_ANALYZER_HOME` 导出为本地工具目录的绝对路径。缺少工具时必须先补齐本地目录，阶段 1 不自动下载它。

开始任何操作前先确定统一工作目录，任务根目录固定为 `/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks`。

每次新建迁移均在该目录下创建独立 `taskId` 子目录，全程仅在任务目录内修改，原始源码目录只读。缺少写权限时按 [exception-handling.md](references/exception-handling.md) 反问确认可写目录。

```bash
SKILL_DIR=<本 Skill 根目录绝对路径>
PLAN9_ANALYZER="$(cd "$SKILL_DIR/scripts" && python3 -B -c 'from script_common import plan9_analyzer_root; print(plan9_analyzer_root())')" || exit 1
SOURCE_ROOT=<原始项目绝对路径>
TASKS_ROOT=/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks
TASK_ID="$(basename $SOURCE_ROOT)-$(date +%Y%m%d-%H%M%S)"   # 同名目录已存在时追加 -2、-3
WORK_DIR="$TASKS_ROOT/$TASK_ID"
PROJECT_ROOT="$WORK_DIR/source/$(basename "$SOURCE_ROOT")"   # 副本保留源码目录名，PROJECT_ROOT 即真实项目名
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" init --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/state_manager.py" init --work-dir "$WORK_DIR" --source-root "$SOURCE_ROOT" --task-id "$TASK_ID"
mkdir -p "$WORK_DIR"/{downloads,build,logs,scan}   # init 只建 reports，其余目录需手工创建
```

> `taskId` 规则：`<源码目录名>-<YYYYMMDD-HHMMSS>`；同一秒重名时追加 `-2`、`-3` 避免冲突，保证每次迁移目录独立。`taskId` 同时写入 `reports/migration_state.json`，中断恢复时以它定位 `WORK_DIR`。

**任务复用（启动检查）**：执行 `init` 前先扫描 `$TASKS_ROOT/*/reports/migration_state.json`。若存在 `source_root` 相同且阶段 1–6 未结束（无 `end`）的任务，先询问用户继续原 `taskId`（沿用 `WORK_DIR` 并跳过 `init`）还是新建任务。

`migration_workspace.py init` 遇到已存在的工作副本会拒绝并提示 Resume，严禁删除或重建旧工作副本。

> 异常处理与反问：若用户输入缺少源码路径、目标机非鲲鹏 ARM64 或脚本报错/返回空结果，先按 [exception-handling.md](references/exception-handling.md) 反问或降级，禁止盲目猜测。

## 整体流程（6 阶段 + 三条路径）

### 阶段 1：环境检测与准备（详见 [environment-prepare/SKILL.md](environment-prepare/SKILL.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event start
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" \
  --stage-reports 1 --summary
python3 -B "$SKILL_DIR/scripts/tool_installer.py" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" \
  --stage-reports 1 --summary
```

复检后取首个可用 Go 作为 `PROJECT_GO`。在项目目录读实际版本和 CGO，按实际配置调整 `ASM_CONTEXT` 的 `--tags`、`--amd64-level` 与 `--cgo`。无法确定时保留待确认项。后续 `--go` 使用项目 Go。

```bash
PROJECT_GO="$(python3 -B -c 'import json,sys; g=json.load(open(sys.argv[1]))["host"]["tools"]["go_installations"]; print(g[0]["path"] if g else "")' "$WORK_DIR/reports/preflight.json")"
if [ -n "$PROJECT_GO" ]; then
  VERSION="$(cd "$PROJECT_ROOT" && "$PROJECT_GO" env GOVERSION)" || exit 1
  CGO="$(cd "$PROJECT_ROOT" && "$PROJECT_GO" env CGO_ENABLED)" || exit 1
  ASM_CONTEXT=(--go-version "$VERSION" --amd64-level 1)
  case "$CGO" in 1) ASM_CONTEXT+=(--cgo) ;; 0) ;; *) exit 1 ;; esac
  python3 -B "$SKILL_DIR/scripts/preflight_scan.py" --project-root "$PROJECT_ROOT" \
    --work-dir "$WORK_DIR" --output "$WORK_DIR/reports/preflight.json" \
    --stage-reports 1 --summary "${ASM_CONTEXT[@]}" || exit 1
fi
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event end
```

产物：`reports/preflight.json`、`reports/tool_install_report.json`、`reports/environment_check_report.md`、`reports/stage_1_pending_items.md`。
预检输出环境 ISA、工具链（含同级 `compat_go`）、`build_tags`、静态分类与基准清单；本阶段严禁试编译、运行项目探针或改动工作副本。若返回 `no_go_sources` 阻断，按 [exception-handling.md](references/exception-handling.md) 中止确认。
`tool_installer.py` 按预检结论与 `project.routing.involved_routes` 自动补齐本次涉及路线缺失的工具：Go 工具链、系统 Clang 与 `objdump`、C 编译器、AI Migration Tool、`git`、`file` 与构建系统工具。

安装位置统一为 `/opt/kunpeng-migration/tools/<工具>/`，并登记到 `/opt/kunpeng-migration/manifest.json`，一台机器一次、所有任务复用。

装不上的项（Sonic Native 定制工具链、SVE VL、主机架构、磁盘、同级 C/C++ Skill、构建系统歧义）写入 `stage_1_pending_items.md`，阶段 3 统一提问。自动安装范围、开关与手动兜底见 [environment-prepare/SKILL.md](environment-prepare/SKILL.md)。

### 阶段 2：依赖分析与静态兼容性评估（详见 [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event start
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --from-json "$WORK_DIR/reports/preflight.json" \
  --stage-reports 2 --confirmed "$WORK_DIR/kunpeng_confirmed.md" \
  --dep-analysis "$WORK_DIR/reports/stage_2_analysis.json" \
  [--testdata-dir <已核实的 testdata 查找目录>]
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event end
```

产物：`reports/dependency_analysis_<项目名>.md`、`reports/stage_2_pending_items.md`、`reports/stage_2_switch_list.md`。
本阶段同时盘点测试用例：`*_test.go` 引用的 testdata 缺失时生成 `dep_testdata_missing`，联网用例生成 `dep_test_network`；按[依赖分析](dependency-analysis/SKILL.md)核实用户指定位置或测试实际读取的工具链路径后，用 `--testdata-dir` 重跑，只重算 `project.tests` 并写回 `preflight.json`。
`--from-json` 复用阶段 1 结果，不重复扫描。
`--dep-analysis` 缺省时逐模块结论记为「未知待验证」，由本阶段补齐 `stage_2_analysis.json` 后重渲染。
命中 `kunpeng_confirmed.md` 的依赖只进待切换清单，不生成待确认项。
缺 `kunpeng_confirmed.md` 时先从 [kunpeng_confirmed_template.md](dependency-analysis/assets/kunpeng_confirmed_template.md) 复制。

### 阶段 3：汇总待确认项与条件确认

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 3 --event start
```

1. 合并 `stage_1_pending_items.md` 与 `stage_2_pending_items.md`，逐条读取 `- id:`、`question`、`options`。模型可在两份文件中追加同格式 YAML 块补充语义判断（如私有模块是否支持 arm64）。
2. 只要存在待确认项或 `preflight.json` 的 `project.routing.confirmation_blockers` 非空，用阻塞提问工具一次问清（单次最多 4 个 question，超出分批）；严禁提供纯 Go 回退选项。逐条登记选择：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" decision \
     --work-dir "$WORK_DIR" --id env_host_arch --choice switch_host \
     --question "<原问题>" --note "<降级或补充说明>"
   ```
3. 补齐阶段 1 装不上的工具并刷新预检（阶段 1 自动安装失败、决策改变路线后新增的工具、或需用户决策的环境项）：
   - 决策改变路线时先重跑 `tool_installer.py --work-dir "$WORK_DIR"`（可用 `--routes` 指定路线），再重跑预检。
   - 自动安装覆盖不到的项按 [tool-registry.md](environment-prepare/references/tool-registry.md) 手动安装并登记。普通 `.s` 只需标准 Clang + `objdump`；仅 Sonic Native 专有链才按 [native-loader-migration.md](source-migration-scan/references/native-loader-migration.md) 装定制 LLVM19 与 `asm2arm_tool`。
   - 先用阶段 1 的命令刷新预检与 `PROJECT_GO`，再按实际 `ASM_CONTEXT` 重扫。更换版本或构建条件后必须重新确认并重新提取。
   严禁用 `--stage-reports all`：它会覆盖阶段 2 的 `stage_2_switch_list.md`、`dependency_analysis_<项目名>.md` 与模型追加的待确认项。
4. 依赖切换（存在 `stage_2_switch_list.md` 命中项时）：先读 [kunpeng-confirmed-write.md](dependency-analysis/references/kunpeng-confirmed-write.md)，再逐项执行：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --action plan --dep <依赖名> --kind replace|branch|url|path|version|remove|skip --target <ARM 分支/路径/版本> --files <受影响文件>
   # 逐项向用户确认后，在工作副本内执行切换命令
   python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --action record --dep <依赖名> --result applied|failed [--rollback] --note "<结果说明>"
   python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --action verify --dep <依赖名>
   ```
   `--action plan` 先备份受影响文件；`--action verify` 校验受影响文件、目标路径、`go.mod` 引用与预编译产物架构（按 `--kind` 区分，细则见上述文档），失败写 `reports/switch_failures.txt` 并可用 `--action rollback` 恢复。未取得用户逐项确认不得执行任何切换命令。
   版本升级（阶段 2 记录了目标架构候选版本的依赖）：`--kind version --target <版本> --files go.mod go.sum`，在工作副本内改 `require` 并执行 `go mod tidy`，再 `--action record` 与 `--action verify`；`--action verify` 校验 `go.mod` 的 `require` 与 `go.sum` 条目是否都指向该版本。
   默认逐项向用户确认后执行。仅当新版本与锁定版本同主版本、且只在目标架构路径新增实现（源架构路径的构建标签与导出符号未变）时可自动升级，并在阶段 4 基线构建中验证、在交付说明中告知；基线构建失败或任一条件不满足时用 `--action rollback` 回滚并回到确认流程。
5. 锁定路径并结束阶段 3：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" confirm \
     --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" \
     [--decision generator_route=avo|skill-builtin|sonic-native]
   python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 3 --event end
   ```
   `confirm` 把已登记的 `env_sve_vl` 决策同步写入 `preflight.json`，并兼容 `dep_generator_route`/`generator_route` 与 `dep_cgo_strategy`/`cgo_strategy` 两组别名；无待确认项且无 `confirmation_blockers` 时直接 `confirm` 自动锁定。

   `confirmation_blockers` 每一项都必须有决策。必需工具在 `preflight.json` 里仍未就绪且未登记显式跳过选项时，`confirm` 返回退出码 2 并列出缺失项，此时先补装登记并重跑预检（`--stage-reports 1`）。

   阶段 3 经用户确认的路线优先于目标仓库 `AGENTS.md` 的默认约定，阶段 4 及后续阶段严禁未经确认私自切换路径。

| 路径 | 适用项目与用户确认 | 后续阶段 |
| :--- | :--- | :--- |
| `perf-kernel` | 含手写 `.s`，或含生成器但用户选 `generator_route=skill-builtin` | 阶段 4（基线构建、静态优先级排序与按包经三库算子 + `c2plan9.py` 直出单档位 `*_arm64.s`，严禁改跑 `avo`）→ 阶段 5 → 阶段 6 |
| `generator` | 含 `avo` / Sonic Native 且用户选 `generator_route=avo|sonic-native` | 阶段 4（`avo` 或 `asm2arm_build.py` 生成器产物按原路线生成，同仓其余手写 `.s` 走三库算子 + `c2plan9.py`）→ 阶段 5 → 阶段 6 |
| `lightweight` | 纯 Go 或仅含 `hw-probe`（无任何可迁移计算 `.s`） | 阶段 4 修构建标签并完成基线构建 → 阶段 5 → 阶段 6 |

### 阶段 4：源码适配与按包优化（详见 [source-migration-scan/SKILL.md](source-migration-scan/SKILL.md) 与 [plan9-operator-workflow.md](source-migration-scan/references/plan9/plan9-operator-workflow.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 4 --event start
```

1. 基线构建：预检 `routing.ai_migration_required == true` 时必须执行 AI Migration Tool 扫描，阶段 3 已明确记录 `env_ai_migration=skip_ai_migration` 时按子 Skill 手工核查；修复 CGO、构建配置、`missing_arm64_accel_files` 与负向标签互斥并让 ARM64 基线构建通过（`lightweight` 路径完成后直接跳至第 4 步闭合阶段 4）。
2. 静态优先级排序（`perf-kernel` 路径，默认免跑耗时基准采样，直接按 SIMD 标签与行数排序）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" prioritize --work-dir "$WORK_DIR"
   ```
3. 按包串行迁移与单包快速校验（串行方式与验证次数见基本原则 5、7）：
   先按[操作说明](source-migration-scan/references/plan9/plan9-operator-workflow.md)用阶段 3 已确认的 `asm_judgment_context.go_bin`（`BUILD_GO`，Go >= 1.23）运行 1 次 `plan9_analyzer.py prepare`，再循环 `state_manager.py next-batch --max-parallel 1` 认领 `package_batches[0]`（若包内缺少微基准，按需跑 `go_verify_gate.py render-bench` 补充）：
   - 每包先运行 `plan9_analyzer.py analyze --save-cpg`，再运行 `plan9_match.py`。先读 `matching/<tag>/migration-briefs.md`，按函数核对绑定、剩余区域与 `analysis/<tag>/` 下的缺口。只有 `full` 直出层内核可直接编译，`partial` 只绑定有证据的区域，`insufficient` 必须补证，`incompatible` 不得使用；`References` 行的参考层照它的 C 源或手册改写通道 B/C 的 C，不得当整核直接编译。
     纯 Go 参考以摘要的 `Go References` 与 `Caller` 为准；涉及宿主结构偏移先跑 `go_layout_probe.py inspect`。反汇编参考仅用于非 Sonic Native 文件，Sonic Native 目标的 C 源码严禁参考 amd64 汇编。
     两个浮点切片逐元素运算先查[双输入读写顺序](source-migration-scan/references/plan9/plan9-fp-pair.md)，标量加、乘先查[站点与广播约束](source-migration-scan/references/plan9/plan9-fp-map.md)。逐位一致的浮点变换先核对[跨架构舍入与尾部](assets/plan9-arm64/optimizations/playbooks/numeric-vector-search.md)第 3 节。滚动哈希匹配须按[流式续调与差分](assets/plan9-arm64/optimizations/playbooks/lz77-hash-matcher.md)验证部分接收和刷新。
     缩放范数、矩阵运算或反向步进先查[跨步边界与逐位参考](source-migration-scan/references/plan9/plan9-float-stride.md)。
     定宽读写或返回匹配掩码时，按[调用方与数据布局](source-migration-scan/references/plan9/plan9-fixed-width-calls.md)核对步长、尾组和实际分派。窄整数或双返回须核对 [ABI0 写宽和布局](source-migration-scan/references/plan9/go-runtime-abi.md)第 7 节。
   - 有可直调资产时可先用 [`plan9_plan.py suggest`](source-migration-scan/references/plan9/plan9-suggest.md) 起草条目，逐项检查并补齐未认领来源。
   - 实现计划与受控生成：在 `$WORK_DIR/build/csrc/<包>/plan.json` 写明每个 ARM64 入口认领的源函数、各区域的实现来源与证据指令，常规生成直接运行 `plan9_plan.py materialize --project-root "$PROJECT_ROOT"`（单次执行内先完成与 `validate` 相同的完整校验），成功后才用 `c2plan9.py --batch <批次清单> --build-record reports/plan9/<包>/<输出名>.build.json` 生成单档位 `*_arm64.s` 与 Go 包装层。短标量叶函数也要按批次生成。跨函数直接跳转查[转发条件](source-migration-scan/references/plan9/plan9-external-jumps.md)。返回符号地址查[取址条件](source-migration-scan/references/plan9/plan9-symbol-address.md)。
     `materialize` 失败或仍有 `pending` 时必须停止。按入口与区域修正后重新物化，禁止沿用旧清单或绕过校验另写整核。只诊断计划时可用 `plan9_plan.py validate`。
   - 单包快速校验与登记：对本包运行 1 次 `go_verify_gate.py pkg --stage quick --asm-file ... --expect-symbol ... --build-record <生成记录>`，校验 `arm64`/`amd64` 编译、`-short` 单测、双构建标签与 `.abi0` 符号。
     差分先用 `go_oracle.py verify`：按入口签名与一致性分级生成差分矩阵，经三档预言机对拍，失败时收缩出带 `failure_class` 的最小反例。签名含结构体、接口等矩阵生成不了的槽位时，改用 `go_verify_gate.py render-diff --entry <符号>` 手写差分驱动，允许 ULP 容差的浮点输出用 `render-float-diff`，量化结果须精确比较。手写驱动可重复声明入口，每次调用候选入口前须执行 `hitCount(t, hits, "<符号>")`；每个驱动都是独立文件，设置不同的 `--test-name` 后可同包使用。
     `pkg` 传入 `--diff-manifest <清单> --diff-mode <stream|fixed-size|float-ulp>` 时，每个 `--expect-symbol` 必须对应唯一条目且实际命中为正整数。禁止跳过用例、提前返回或只声明不计数。旧清单兼容范围见下方工作流。
     语义与质量差分用 `go_dual_build_diff.py`：候选构建与 `-tags noasmtest` 基线构建的退出码都必须为 0，质量指标不得超出 `--max-regression-pct`，只有仍要求逐字节一致的入口才加 `--require-identical`；细则见 [plan9-operator-workflow.md](source-migration-scan/references/plan9/plan9-operator-workflow.md) 第 3 节。
     随即运行 `state_manager.py entry --route c2plan9 --c2plan9-generated --operator-id <候选 id 或 none> --source-symbol <源符号> --build-record <生成记录> --gate-receipt <单包回执> [--oracle-mode <档> --verification-status <状态> [--oracle-receipt <差分回执>]]（通道 C 入口必带） --abi0-verified --dual-tags-ok --fix-note <无修复记录时必填> --status done ...` 登记（缺溯源字段时 `entry` 直接报错；所有源符号须有已完成的交付或下述已核实的查询记录），并在 `$PROJECT_ROOT` 提交包级 git 检查点。
   - 整文件空探测和混合文件按 [plan9-source-disposition.md](source-migration-scan/references/plan9/plan9-source-disposition.md) 分开核对。混合文件逐个用 `entry --route na` 核实查询。证据不足不得豁免，计算入口必须实际交付。
4. 阶段 4 的工作全部完成后闭合该阶段：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 4 --event end
   ```

### 产物落点

1. `reports/repo_gate_receipt.json` 与 `reports/migration_state.json` 必须存在，前者的 `passed` 与后者的 `gate.passed` 为 true。
2. ABBA 性能实测汇总到 `build/verify/abba/final/results.json`（含各迁移入口候选 `entries[].variants.<id>.geomean_ratio`）。
3. 与官方 arm64 的对比结论写入 `reports/eval_report.json`（`performance.vs_official.<benchmark>.geomean_mine_over_official`，几何平均）：official 数字必须来自对官方 arm64 实现的实测，取不到就不写该文件并在交付回复说明，严禁编造。该文件由人工实测填写、没有脚本生成，但存在时 gate 会校验：`method.protocol` 必须写明 `-benchtime` 与 `-count`、`method.official_tree` 必须给出官方实现路径、主值必须包含对照行（`geomean_mine_over_official_fastgo_rows_only` 只能作为补充列，且主值负载数不得少于它）；缺失该文件只给警告。

### 阶段 5：全仓回归、轻量 ABBA 与验收（详见 [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md)）

1. 删除残留临时诊断测试（`*_probe_test.go`、`*_debug_*_test.go`、`*_tier_bench_test.go`），运行 1 次全仓 `go_verify_gate.py repo`：
   ```bash
   python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" repo \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
     --preflight "$WORK_DIR/reports/preflight.json" --go "$PROJECT_GO"
   ```
2. 对已改造核心入口统一跑 1 次轻量 ABBA 验收（生成 `build/verify/abba/final/results.json`；若发现显著退化则读 `feedback` 调优后带 `--retune-of <上一轮 results.json>` 重测 1 次，重测后候选仍每个实测长度都退化时，`gate` 把退化降为报告里的披露项，或按性能理由走三把锁的 `perf-justified-pure-go`）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/plan9_verify_entries.py" quick-verify \
     --tree "$PROJECT_ROOT" --go "$PROJECT_GO" \
     --candidate <pkg>:<Symbol>:<id>:<tier>:<arm64_file> \
     --output "$WORK_DIR/build/verify/abba/final"
   ```
   多包/多批可分目录产出后用 `plan9_verify_entries.py merge` 汇总到 `$WORK_DIR/build/verify/abba/final/results.json`。
3. 执行 `state_manager.py gate` 放行：校验所有目标（含生成器溯源、`operator_id`、修复记录或 `--fix-note`，按源符号登记的入口还要有与当前 `*_arm64.s` 和 C 源一致的生成记录）、CGO 残留、待确认项与依赖切换、repo 回执、`build/verify/abba/final/results.json`、`.abi0` 与双标签、c2plan9 入口的 C 源（`build/csrc` 有 C 源或 `reports/csrc_manifest.json` 非空）、`reports/eval_report.json`（存在时）、`SOURCE_ROOT` 未改。混合文件的真实交付与已重验查询必须互斥且覆盖全部源符号，只对真实交付逐入口核验 ABBA 实测。gate 放行后复评必须显式传 `--rerun`，复评记录写入 `gate.reruns`。
   通过时把验收结果写入 `migration_state.json` 的 `gate`，并把阶段 5 结束、阶段 6 开始写入 `phases`；`gate` 不生成交付报告。

### 阶段 6：报告、补丁与交付（详见 [migration-summary/SKILL.md](migration-summary/SKILL.md)）

1. 生成交付报告（可重复执行，幂等；必须在阶段 6 闭合前执行，闭合后补渲染需显式传 `--allow-late-render` 并记入 `delivery.late_render`）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" render \
     --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     [--followup "<必须执行项>"] [--attention "<建议关注项>"]
   ```
   产出 `reports/migration_summary_report.md`、`reports/user_decisions.md` 与 `reports/plan9_operator_optimization_report.md`。
2. 导出补丁（约束见基本原则 7）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
   ```
3. 闭合阶段 6 并刷新报告（缺报告或补丁时该命令报错；导出过 C 源归档的任务还会核对清单引用的输入、包含目录与依赖是否齐全且摘要一致）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 6 --event end
   python3 -B "$SKILL_DIR/scripts/state_manager.py" render --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" --allow-late-render
   ```
4. 按 `migration-summary/SKILL.md` 的固定结构向用户输出交付回复（状态与耗时、产物路径、修改统计、必须执行、建议关注、本次迁移产出）。

## 按需参考加载表（禁止启动时预读，仅在触发条件成立时读取）

| 触发场景 | 仅此时读取对应文档 |
| :--- | :--- |
| 缺源码路径、非鲲鹏主机、或脚本报错/返回空结果 | [exception-handling.md](references/exception-handling.md) |
| 判断 CGO/依赖/工具链兼容或修改 `kunpeng_confirmed.md` | [environment-prepare/SKILL.md](environment-prepare/SKILL.md)、[dependency-analysis/SKILL.md](dependency-analysis/SKILL.md) |
| 阶段 3 执行依赖切换、登记免检清单或回滚 | [kunpeng-confirmed-write.md](dependency-analysis/references/kunpeng-confirmed-write.md) |
| 弱网或离线环境准备 Go 工具链、模块缓存或 AI Migration Tool | [offline-dependencies.md](environment-prepare/references/offline-dependencies.md)、[build-tools-reference.md](environment-prepare/references/build-tools-reference.md) |
| 阶段 1 自动安装失败、`tool_install_report.json` 有失败项，或要确认工具的安装位置 | [tool-registry.md](environment-prepare/references/tool-registry.md) |
| 阶段 1 自动安装失败或预检仍报 `ai_migration` 缺失，需手动补装 | [ai-migration-download.md](environment-prepare/references/ai-migration-download.md) |
| 手动下载安装工具前确认版本、真实资产名、架构与校验和，或要增改下载源 | [download-verification.md](environment-prepare/references/download-verification.md)、[tool-sources.json](environment-prepare/assets/tool-sources.json) |
| 骨架候选提供唯一 `entry_point`，需要验证整个入口并生成适配 C | [单站点直调](source-migration-scan/references/plan9/plan9-direct-entry.md) |
| 了解三库资产结构（`atoms/`、`operators/`、`optimizations/`）、候选适用性与资产的适用条件字段 | [operator-libraries.md](source-migration-scan/references/plan9/operator-libraries.md) |
| 要判断参考层资产能否直接用、原语该受控注入还是直接 `#include`，或要维护与晋升资产 | [plan9-asset-tiers.md](source-migration-scan/references/plan9/plan9-asset-tiers.md) |
| 判断入口走通道 A/B/C、同族 Go 参考能否当预言机，或通道 C 的标量对拍与 `needs-human-signoff` 签收 | [plan9-channels.md](source-migration-scan/references/plan9/plan9-channels.md)、[plan9-scalar.md](source-migration-scan/references/plan9/plan9-scalar.md) |
| 字节计数、字节相等或重复填充要做整核匹配 | [plan9-byte-count-fill.md](source-migration-scan/references/plan9/plan9-byte-count-fill.md) |
| 逐位浮点结果出现 NaN 位差，要在源端重放运算次序 | [plan9-fp-replay.md](source-migration-scan/references/plan9/plan9-fp-replay.md) |
| 入口不能由内核整核替换、多个源符号要归并成一个入口，或要写 `plan.json`、读生成记录、按源符号登记 | [plan9-plan-records.md](source-migration-scan/references/plan9/plan9-plan-records.md) |
| 阶段 4 的计划校验、受控生成、按源符号登记或差分清单报错，或需要确认某个入口是否仍需迁移 | [plan9-failure-handling.md](source-migration-scan/references/plan9/plan9-failure-handling.md) |
| 差分失败要归因分流、调优后重测、长度阈值分派，或按性能理由交付纯 Go | [差分预言机与交付策略](source-migration-scan/references/plan9/plan9-diff-oracle.md) |
| 项目含独立 `.c`/`.cpp` 源码（非 Go 内嵌 CGO）需委托适配 | [cpp-delegation.md](source-migration-scan/references/cpp-delegation.md) |
| `preflight.json` 含 `generators.avo` 非空、`sonic_native == true` 或路径为 `generator` | [avo-generation.md](source-migration-scan/references/avo-generation.md)、[native-loader-migration.md](source-migration-scan/references/native-loader-migration.md) |
| 多档位 Go 宿主的 `.s` 归组、HWCAP 探测与 ARM64 阶梯设计 | [isa-tier-dispatch.md](source-migration-scan/references/plan9/isa-tier-dispatch.md)、[go-runtime-abi.md](source-migration-scan/references/plan9/go-runtime-abi.md) |
| 汇编包含 `SYSCALL`/`SVC` 或直接 Linux 系统调用封装 | [linux-syscall-abi.md](source-migration-scan/references/plan9/linux-syscall-abi.md) |
| 编写复杂状态机、排查向量化诊断、栈深，或编写、排查、调优 SVE 内核 | [arm64-performance-patterns.md](source-migration-scan/references/plan9/arm64-performance-patterns.md)、[sve-idioms.md](source-migration-scan/references/plan9/sve-idioms.md)、`assets/plan9-arm64/optimizations/playbooks/*.md` |
| 理解 Go 1.16+ Plan 9 `WORD` 编码规则与 `c2plan9.py` 细节 | [go116-word-encoding.md](source-migration-scan/references/plan9/go116-word-encoding.md) |
| 查询特定 amd64→arm64 指令等价写法 | 直接运行 `scripts/isa_lookup.py` 查询 `atoms/isa-mapping.csv`（禁止手翻大表） |
| 遇到编译、链接、`-race` 或 Go 1.16 `asm` 报错 | [build-error-quickfix.md](sourcecode-build-verify/references/build-error-quickfix.md) |
| 速查表未命中的编译、链接或运行报错 | [generic-kunpeng-migration-index.md](sourcecode-build-verify/references/migration-cases/generic-kunpeng-migration-index.md)、[version-compatibility-index.md](sourcecode-build-verify/references/migration-cases/version-compatibility-index.md)、[project-specific-index.md](sourcecode-build-verify/references/migration-cases/project-specific-index.md) |
| 沉淀新算子或补齐历史缺失实现时认领缺口 | [BACKLOG.md](assets/plan9-arm64/optimizations/BACKLOG.md) |

> 跨助手提问约定：交互式提问落到对应助手阻塞工具（如 `AskUserQuestion` / `question` / `ask_question`），不得用纯文本替代交互确认。
