---
name: go-kunpeng-migration
description: 当用户需要把 Go 项目从 x86 迁到鲲鹏或其他 Linux ARM64、修复 aarch64 编译与构建标签问题、或为 x86 汇编和 CGO 补齐并优化 ARM64 实现时使用本 Skill（只说迁到 ARM 或提升 ARM64 性能也触发）。不适用于纯 C/C++、Java、SQL、Docker 镜像迁移与非 Linux/arm64 平台。
license: MulanPSL-2.0
compatibility: 需要 Linux/arm64（鲲鹏）目标环境（或具备 Go 交叉编译能力）、Go、Python 3.9+ 与 git；涉及 Plan 9 汇编生成需支持 `--go-frame` 的定制 LLVM19 与 `asm2arm_tool`（SVE 候选需明确目标机 VL），涉及 CGO 需 GCC 与 DevKit CLI；存在可迁移 `.s` 时还需 JDK 17+ 与 Ghidra、天秤 `tiancheng` 供反编译与向量化建议，缺失时阶段 3 询问并可确认跳过。
metadata:
  author: Kunpeng DevKit
---

# Go 项目鲲鹏（ARM64）迁移与优化 Skill（v8.7）

## 基本原则

1. 双架构兼容与补丁隔离：通过 `//go:build` + `// +build`（兼容 Go 1.16+）或构建配置隔离修改，不破坏 `amd64`；严禁混入无关 Go 语法糖重构（如 `min()`/`for range N`）。
2. 原始源码只读，补丁交付：全程不得修改 `SOURCE_ROOT`，在 `WORK_DIR/source` 工作副本内修改验证，收尾导出 `$WORK_DIR/reports/migration.patch`（见 [migration-workspace.md](references/migration-workspace.md)）。
3. 强制 ARM64 汇编改造，禁止 Go 源码回退：除 `hw-probe` 外，存在可迁移 `amd64` `.s` 必须产出并验证 `*_arm64.s`，严禁降级为 `lightweight`，或将可迁移 `.s` 标为 `pure-go-fallback`、`pure-go-verified`、`na`。
4. 前置阶段只读：阶段 1、2 只做只读探测与静态分析，严禁试编译、运行探针、安装工具或改动工作副本；待确认项汇总到阶段 3 一次问清，确认后再切换依赖。
5. 分层验证（先快筛再全量）：阶段 4 单包先跑 `pkg --stage fast` 与 `screen` ABBA，未胜出时读 `feedback` 在预算内调优；同包目标全部胜出后合跑 1 次 `pkg --stage full` 与 `final` ABBA。严禁对负向标签叠加 `-race`。
6. 统一 `asm2arm` 汇编生成：`> 60` 行、含循环或 SIMD 的内核必须经 freestanding C + `scripts/asm2arm_build.py`（调用支持 `--go-frame` 的定制 LLVM19 与 `asm2arm_tool --mode SL`）生成 `WORD $0x...` Plan 9 `.s`；编译 SVE 候选必须先探测或确认目标机 SVE 向量长度 (VL) 并传入 `--vl=<bytes>`，严禁手改机器码或栈元数据。
7. 按包串行与交付检查：阶段 4 由单 Agent 在 `$PROJECT_ROOT` 内按包串行推进（`next-batch --max-parallel 1`），严禁派发子 Agent 并行修改；严禁生成 `CONTINUATION_NOTES.md` 或使用 `--allow-partial`。
8. 按需加载、保持通用、不在 Skill 内嵌自测：参考文档按触发条件读取，禁止启动时批量预读。

## 工作目录约定

开始任何操作前先确定统一工作目录，任务根目录固定为 `/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks`。

每次新建迁移均在该目录下创建独立 `taskId` 子目录，全程仅在任务目录内修改，原始源码目录只读。缺少写权限时按 [exception-handling.md](references/exception-handling.md) 反问确认可写目录。

```bash
SKILL_DIR=<本 Skill 根目录绝对路径>
SOURCE_ROOT=<原始项目绝对路径>
TASKS_ROOT=/opt/kunpeng-migration/source_migration/go-kunpeng-migration/tasks
TASK_ID="$(basename $SOURCE_ROOT)-$(date +%Y%m%d-%H%M%S)"   # 同名目录已存在时追加 -2、-3
WORK_DIR="$TASKS_ROOT/$TASK_ID"
PROJECT_ROOT="$WORK_DIR/source"
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" init --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/state_manager.py" init --work-dir "$WORK_DIR" --source-root "$SOURCE_ROOT" --task-id "$TASK_ID"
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
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event end
```

产物：`reports/preflight.json`、`reports/environment_check_report.md`、`reports/stage_1_pending_items.md`。
预检输出环境 ISA、工具链（含同级 `compat_go`）、`build_tags`、静态分类与基准清单；本阶段严禁试编译、安装工具或修改系统工具。若返回 `no_go_sources` 阻断，按 [exception-handling.md](references/exception-handling.md) 中止确认。
预检同时读取机器级登记表 `/opt/kunpeng-migration/manifest.json`，已登记的工具由所有任务复用；报缺失时在阶段 3 获得授权后安装一次并登记（做法见 [tool-registry.md](environment-prepare/references/tool-registry.md)），随后重跑预检刷新 `preflight.json` 与 `PROJECT_GO`。

`PROJECT_GO` 是工程主 Go，取预检发现的第一个 Go，后续各阶段的 `--go` 参数都用它：

```bash
PROJECT_GO="$(python3 -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["host"]["tools"]["go_installations"][0]["path"])' "$WORK_DIR/reports/preflight.json")"
```

### 阶段 2：依赖分析与静态兼容性评估（详见 [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event start
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --from-json "$WORK_DIR/reports/preflight.json" \
  --stage-reports 2 --confirmed "$WORK_DIR/kunpeng_confirmed.md" \
  --dep-analysis "$WORK_DIR/reports/stage_2_analysis.json" \
  [--testdata-dir <用户提供的 testdata 目录>]
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event end
```

产物：`reports/dependency_analysis_<项目名>.md`、`reports/stage_2_pending_items.md`、`reports/stage_2_switch_list.md`。
本阶段同时盘点测试用例：`*_test.go` 引用的 testdata 缺失时生成 `dep_testdata_missing`，联网用例生成 `dep_test_network`；用户给出数据位置时用 `--testdata-dir` 重跑，只重算 `project.tests` 并写回 `preflight.json`。
`--from-json` 复用阶段 1 结果，不重复扫描。
`--dep-analysis` 缺省时逐模块结论记为「未知待验证」，由本阶段补齐 `stage_2_analysis.json` 后重渲染。
命中 `kunpeng_confirmed.md` 的依赖只进待切换清单，不生成待确认项。
缺 `kunpeng_confirmed.md` 时先从 `dependency-analysis/assets/kunpeng_confirmed_template.md` 复制。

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
3. 工具安装、机器级登记与刷新预检（阶段 1 报 `Go`/`go_cpg`/`gcc`/`asm2arm` 等必需工具缺失且获授权时）：按 [tool-registry.md](environment-prepare/references/tool-registry.md) 安装到 `/opt/kunpeng-migration/` 并登记（定制 LLVM19 与 `asm2arm_tool` 执行 `asm2arm_build.py setup --prefix /opt/kunpeng-migration`，来源见 [internal-tools-install.md](environment-prepare/references/internal-tools-install.md)；JDK 与 Ghidra 见 [ghidra-jdk-install.md](environment-prepare/references/ghidra-jdk-install.md)），完成后重跑预检刷新 `preflight.json` 与 `PROJECT_GO`：
   ```bash
   python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
     --output "$WORK_DIR/reports/preflight.json" \
     --stage-reports 1 --summary
   ```
   严禁用 `--stage-reports all`：它会覆盖阶段 2 的 `stage_2_switch_list.md`、`dependency_analysis_<项目名>.md` 与模型追加的待确认项。
4. 依赖切换（存在 `stage_2_switch_list.md` 命中项时）：先读 [kunpeng-confirmed-write.md](dependency-analysis/references/kunpeng-confirmed-write.md)，再逐项执行：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --action plan --dep <依赖名> --kind replace|branch|url|path|remove|skip --target <ARM 分支/路径> --files <受影响文件>
   # 逐项向用户确认后，在工作副本内执行切换命令
   python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --action record --dep <依赖名> --result applied|failed [--rollback] --note "<结果说明>"
   python3 -B "$SKILL_DIR/scripts/state_manager.py" switch --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --action verify --dep <依赖名>
   ```
   `--action plan` 先备份受影响文件；`--action verify` 校验受影响文件、目标路径、`go.mod` 引用与预编译产物架构（按 `--kind` 区分，细则见上述文档），失败写 `reports/switch_failures.txt` 并可用 `--action rollback` 恢复。未取得用户逐项确认不得执行任何切换命令。
5. 锁定路径并结束阶段 3：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" confirm \
     --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" \
     [--decision generator_route=avo|skill-builtin|sonic-native]
   python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 3 --event end
   ```
   `confirm` 会将已登记的 `env_sve_vl` 决策同步写入 `preflight.json`，并同时兼容 `dep_generator_route`/`generator_route` 与 `dep_cgo_strategy`/`cgo_strategy`；无待确认项且无 `confirmation_blockers` 时直接 `confirm` 自动锁定。`confirmation_blockers` 里每一项都必须有决策，必需工具在 `preflight.json` 里仍未就绪且未登记显式跳过选项时 `confirm` 返回退出码 2 并列出缺失项，此时先安装登记并重跑预检（`--stage-reports 1`）。阶段 3 经用户确认的路线优先于目标仓库 `AGENTS.md` 的默认约定，阶段 4 及后续阶段严禁未经确认私自切换路径。

| 路径 | 适用项目与用户确认 | 后续阶段 |
| :--- | :--- | :--- |
| `perf-kernel` | 含手写 `.s`，或含生成器但用户选 `generator_route=skill-builtin` | 阶段 4（基线构建、热点排序与按包经 `asm2arm_build.py --mode SL` 产出 `*_arm64.s`，严禁改跑 `avo`）→ 阶段 5 → 阶段 6 |
| `generator` | 含 `avo` / Sonic Native 且用户选 `generator_route=avo|sonic-native` | 阶段 4（`avo` 或 `asm2arm_build.py` 生成器产物按原路线生成，同仓手写 `.s` 走 `asm2arm_build.py --mode SL`）→ 阶段 5 → 阶段 6 |
| `lightweight` | 纯 Go 或仅含 `hw-probe`（无任何可迁移计算 `.s`） | 阶段 4 修构建标签并完成基线构建 → 阶段 5 → 阶段 6 |

### 阶段 4：源码适配与按包优化（详见 [source-migration-scan/SKILL.md](source-migration-scan/SKILL.md) 与 [plan9-operator-workflow.md](source-migration-scan/references/plan9/plan9-operator-workflow.md)）

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 4 --event start
```

1. 基线构建：仅当 `routing.devkit_required == true` 时运行 DevKit；修复 CGO、构建配置、`missing_arm64_accel_files` 与负向标签互斥并让 ARM64 基线构建通过（`lightweight` 路径完成后直接跳至第 4 步闭合阶段 4）。
2. 热点排序（`perf-kernel` 路径，仅排序不剪枝回退纯 Go；可迁移 `.s < 4` 或单包时自动按静态行数排序并跳过耗时 bench 采样）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" profile \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
     --preflight "$WORK_DIR/reports/preflight.json" --go "$PROJECT_GO" \
     --out "$WORK_DIR/reports/profile_coverage.json"
   python3 -B "$SKILL_DIR/scripts/state_manager.py" prioritize \
     --work-dir "$WORK_DIR" --profile-report "$WORK_DIR/reports/profile_coverage.json"
   ```
3. 按包串行迁移与分层验证：全程由单 Agent 在工作副本内按包串行推进，严禁派发子 Agent 并行修改。
   先运行 1 次 `plan9-cfg/prepare.py`，再循环 `state_manager.py next-batch --max-parallel 1` 认领 `package_batches[0]`（无基准包先跑 `render-bench`）：
   - 摘要与资产匹配：运行 `plan9-cfg/run.py` 与 `brief.py`，只读 `*_briefs.md`（不整份读取大 `.s` 或 `cpg.json`）。按 `matched_templates` 选用 `$SKILL_DIR/assets/plan9-arm64/` 资产与 `playbooks/`，并按 `C Seed Route` 获取初版 C 到 `$WORK_DIR/build/csrc/`（标准核/上游 C 复用、`go2c.py` 或 `amd64_ghidra_decompile.py` + 模型修复，见 [c-source-generation.md](source-migration-scan/references/plan9/c-source-generation.md)；拷贝清零用 `mem_ops.h`）。`prepare.py` 与 `go2c.py` 在未传 `--build-go`/`--go` 时自动选用登记表 `go_cpg` 或 `preflight.json` 里满足版本要求的 Go，也可显式传路径。工具可用时再用 `tiancheng_vectorize.py --check-compile` 获取向量化候选并基于候选继续优化（见 [tiancheng-vectorization.md](source-migration-scan/references/plan9/tiancheng-vectorization.md)）；涉及宿主偏移先跑 `go_layout_probe.py inspect`。
   - C 级预检与候选生成：有标量参考 C 时先跑 `asm2arm_build.py c-selftest` 过 C-vs-C 差分与保护页检查，再经 `asm2arm_build.py build --mode SL`（传 `--preflight "$WORK_DIR/reports/preflight.json"` 自动注入 `--vl`，内置 C AST 与外调/栈深门禁）生成 `*_arm64.s`；`fast_path=true` 仅编译声明档位，禁止编译同指纹变体；核对 `stack_usage` 与 `-Rpass` 诊断告警。
   - 快筛与晋级验证：跑 `go_verify_gate.py pkg --stage fast` 后用 `plan9_verify_entries.py scaffold` 与 `run --mode screen --test-cache ...`（50ms/6 负载）快筛，落选读 `feedback` 调优；拷贝、扫描、归约主体必须生成并实测 NEON（可行时含 SVE），仅实测劣于标量才交付标量档。
   - 1v1 确认与登记：同包 `.s` 全部胜出后清理临时测试，合跑 1 次 `pkg --stage full`（后续目标传 `--reuse-receipt`）与 `run --mode final --from-screen ... --test-cache ...`，
     按入口 `entry` 落盘并在 `$PROJECT_ROOT` 提交包级 git 检查点；全部包完成后 `merge` 汇总到 `build/verify/abba/<mode>/results.json`（单包也执行）。
4. 阶段 4 的工作全部完成后闭合该阶段：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 4 --event end
   ```

### 产物落点（自动评测依赖，路径与文件名不得改动）

评测器按固定位置读取以下产物，任何一项缺失或改名都会被判为迁移失败或丢失性能数据：

1. 完整门禁回执必须使用脚本默认输出 `build/verify/pkg_<包名>_gate.json`：`go_verify_gate.py pkg --stage full` 不传 `--out`，也不要把回执复制到其他文件名；`--stage fast` 快筛回执须用 `--out` 写到其他路径，避免覆盖默认输出。
2. `reports/repo_gate_receipt.json` 与 `reports/migration_state.json` 必须存在，前者的 `passed` 与后者的 `gate.passed` 为 true。
3. ABBA 结果按包写到 `build/verify/abba/<mode>/<pkg_slug>/results.json`，阶段 4 结束前统一 `merge` 到 `build/verify/abba/<mode>/results.json`（`screen` 与 `final` 各一份，`variants.arm64.geomean_ratio` 为数字）。
4. 与官方 arm64 的对比结论写入 `reports/eval_report.json`（`performance.vs_official.<benchmark>.geomean_mine_over_official`，几何平均）：official 数字必须来自对官方 arm64 实现的实测，取不到就不写该文件并在交付回复说明，严禁编造。

### 阶段 5：全仓回归与验收（详见 [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md)）

1. 删除残留临时诊断测试（`*_probe_test.go`、`*_debug_*_test.go`、`*_tier_bench_test.go`），再运行 `go_verify_gate.py repo`：
   ```bash
   python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" repo \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
     --preflight "$WORK_DIR/reports/preflight.json" --go "$PROJECT_GO"
   ```
2. 执行 `state_manager.py gate` 放行：校验所有目标、CGO 残留、待确认项与依赖切换、repo 回执、`.abi0` 与双标签、`SOURCE_ROOT` 未改。
   通过时把验收结果写入 `migration_state.json` 的 `gate`，并把阶段 5 结束、阶段 6 开始写入 `phases`；`gate` 不生成交付报告。

### 阶段 6：报告、补丁与交付（详见 [migration-summary/SKILL.md](migration-summary/SKILL.md)）

1. 生成交付报告（可重复执行，幂等）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" render \
     --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     [--followup "<必须执行项>"] [--attention "<建议关注项>"]
   ```
   产出 `reports/migration_summary_report.md`、`reports/user_decisions.md` 与 `reports/plan9_operator_optimization_report.md`。
2. 导出补丁（严禁 `--allow-partial`）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/migration_workspace.py" patch --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
   ```
3. 闭合阶段 6 并刷新报告（缺报告或补丁时该命令报错）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 6 --event end
   python3 -B "$SKILL_DIR/scripts/state_manager.py" render --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT"
   ```
4. 按 `migration-summary/SKILL.md` 的固定结构向用户输出交付回复（状态与耗时、产物路径、修改统计、必须执行、建议关注、本次迁移产出）。

## 按需参考加载表（禁止启动时预读，仅在触发条件成立时读取）

| 触发场景 | 仅此时读取对应文档 |
| :--- | :--- |
| 缺源码路径、非鲲鹏主机、或脚本报错/返回空结果 | [exception-handling.md](references/exception-handling.md) |
| 判断 CGO/依赖/工具链兼容或修改 `kunpeng_confirmed.md` | [environment-prepare/SKILL.md](environment-prepare/SKILL.md)、[dependency-analysis/SKILL.md](dependency-analysis/SKILL.md) |
| 阶段 3 执行依赖切换、登记免检清单或回滚 | [kunpeng-confirmed-write.md](dependency-analysis/references/kunpeng-confirmed-write.md) |
| 弱网或离线环境准备 Go 工具链、模块缓存或 DevKit | [offline-dependencies.md](environment-prepare/references/offline-dependencies.md) |
| 新机器准备工具、预检报工具缺失，或要确认工具的安装位置 | [tool-registry.md](environment-prepare/references/tool-registry.md) |
| 下载安装任何工具前确认版本、真实资产名、架构与校验和 | [download-verification.md](environment-prepare/references/download-verification.md) |
| 预检报 `env_ghidra`，或要安装登记 JDK 与 Ghidra（含 aarch64 仿真） | [ghidra-jdk-install.md](environment-prepare/references/ghidra-jdk-install.md) |
| 预检报 `env_tiancheng` / `env_asm2arm_toolchain`，或要安装天秤与定制 LLVM19 | [internal-tools-install.md](environment-prepare/references/internal-tools-install.md) |
| 用 `asm2arm_build.py --mode SL` 产出并把 `*_arm64.s`、`*_subr_arm64.go` 接入 Go 包 | [sl-go-binding.md](source-migration-scan/references/plan9/sl-go-binding.md) |
| 项目含独立 `.c`/`.cpp` 源码（非 Go 内嵌 CGO）需委托适配 | [cpp-delegation.md](source-migration-scan/references/cpp-delegation.md) |
| `preflight.json` 含 `generators.avo` 非空、`sonic_native == true` 或路径为 `generator` | [avo-generation.md](source-migration-scan/references/avo-generation.md)、[native-loader-migration.md](source-migration-scan/references/native-loader-migration.md) |
| 多档位 Go 宿主的 `.s` 归组、HWCAP 探测与 ARM64 阶梯设计 | [isa-tier-dispatch.md](source-migration-scan/references/plan9/isa-tier-dispatch.md)、[go-runtime-abi.md](source-migration-scan/references/plan9/go-runtime-abi.md) |
| 汇编包含 `SYSCALL`/`SVC` 或直接 Linux 系统调用封装 | [linux-syscall-abi.md](source-migration-scan/references/plan9/linux-syscall-abi.md) |
| 编写复杂状态机、排查向量化诊断、栈深或调优 SVE | [arm64-performance-patterns.md](source-migration-scan/references/plan9/arm64-performance-patterns.md)、[sve-idioms.md](source-migration-scan/references/plan9/sve-idioms.md)、`playbooks/*.md` |
| 获取非标准核初版 C（上游 C 嗅探、`go2c` 判定或 Ghidra 反编译） | [c-source-generation.md](source-migration-scan/references/plan9/c-source-generation.md) |
| 走 Ghidra 路线，需要定位 ELF 链接、伪 C 生成、修复或超时失败 | [ghidra-decompile-pipeline.md](source-migration-scan/references/plan9/ghidra-decompile-pipeline.md) |
| C 种子已落盘，需用天秤取得 NEON/SVE 向量化候选或基于候选继续优化 | [tiancheng-vectorization.md](source-migration-scan/references/plan9/tiancheng-vectorization.md) |
| 查询特定 amd64→arm64 指令等价写法 | 直接运行 `scripts/isa_lookup.py` 查询 CSV（禁止手翻大表） |
| 遇到编译、链接、`-race` 或 Go 1.16 `asm` 报错 | [build-error-quickfix.md](sourcecode-build-verify/references/build-error-quickfix.md) |

> 跨助手提问约定：交互式提问落到对应助手阻塞工具（如 `AskUserQuestion` / `question` / `ask_question`），不得用纯文本替代交互确认。
