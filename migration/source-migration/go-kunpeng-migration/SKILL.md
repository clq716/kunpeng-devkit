---
name: go-kunpeng-migration
description: Go 项目 x86→鲲鹏（aarch64）源码迁移与向量优化主控 Skill（v7.6）。支持 go mod、Bazel、Make、Blade 等构建系统，涵盖脚本预检与自动选路（存在 amd64 Plan 9 汇编即强制 ARM64 改造、严禁 Go 源码回退）、CGO 与依赖适配、Plan 9 汇编轻量 CPG 摘要、Standard Kernels / Playbooks / 自定义 C 内核转译、Clang c2plan9（默认 auto 档位与体积溢出诊断）、防 OOM 恢复与双报告校验。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Go 项目 Kunpeng（ARM64）迁移与优化主控 Skill（v7.6）

## 基本原则

1. 双架构兼容与补丁隔离：
   - 所有修改通过 `//go:build` + `// +build`（兼容 Go 1.16+）或构建配置隔离，不破坏原有 `amd64` 能力。
   - 严禁混入无关纯 Go 语法糖重构（如 `min()`/`for range N`）。
2. 原始源码只读，补丁交付：
   - 全程不得修改 `SOURCE_ROOT`，所有修改与验证在 `WORK_DIR/source` 独立副本中进行。
   - 收尾校验原始源码一致后导出 `$WORK_DIR/reports/migration.patch`（见 [migration-workspace.md](references/migration-workspace.md)）。
3. 强制 ARM64 汇编改造，禁止 Go 源码回退：
   - `preflight_scan.py` 仅将纯 x86 硬件探测（`hw-probe`，含 `CPUID`/`XGETBV`/`RDTSC`）静态标 `na`。
   - 凡存在可迁移 `amd64` Plan 9 `.s` 文件，必须产出并验证 `*_arm64.s`，严禁降级为 `lightweight`、`simd-only` 或 `pure-go-fallback` / `na`。
   - 优先匹配 `standard-kernels/`、`playbooks/` 与 `building-blocks/`，未命中时走自定义 C 内核转译，最终由 `scripts/go_verify_gate.py` 与 `scripts/plan9_verify_entries.py` 动态验证。
4. 分层验证（先快筛再全量）：
   - Phase 4 单包候选先走 `go_verify_gate.py pkg --stage fast`（~15s）+ `screen` ABBA（~30s）。
   - 若宽 SIMD/SVE 首轮未胜出，则切换紧凑零帧标量或单调用 ARM64 `.s` 调优（不退回纯 Go）；确认胜出后执行 `pkg --stage full` + 加锁 `final` ABBA。
   - 严禁对负向标签叠加 `-race`。
5. Clang `c2plan9` 转译与体积检查：
   - `> 60` 行、含循环或 SIMD 的内核必须通过 freestanding C + `scripts/c2plan9.py`（默认 `--opt-level auto`，支持重复 `c_func` 拦截、`CODE_BLOAT`/`REG_SPILL` 自动诊断）生成 `WORD $0x...` Plan 9 `.s`。
   - 严禁手改 `c2plan9` 生成的零帧 `NOSPLIT, $0-N` 头为 `$128-N`。
6. 包级并行与交付检查：Phase 4 由 `state_manager.py next-batch` + `migration_workspace.py wt-add/wt-merge` 按包并行派发干净上下文子 Agent（`bench.lock` 串行测速）；严禁生成 `CONTINUATION_NOTES.md`。
7. 按需加载、保持通用、不在 Skill 内嵌自测：Skill 不含特定项目硬编码或自测用例；参考文档按需读取（见文末导航表），禁止启动时批量预读。

## 工作目录约定

```bash
SOURCE_ROOT=<原始项目绝对路径>
WORKSPACE_ROOT=<IDE工作区根目录绝对路径>
WORK_DIR="$(dirname "$WORKSPACE_ROOT")/$(basename "$WORKSPACE_ROOT")-arm-migration"
PROJECT_ROOT="$WORK_DIR/source"
```

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" init --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/state_manager.py" init --work-dir "$WORK_DIR" --source-root "$SOURCE_ROOT"
```

## 整体流程（5 阶段 + 三条路径）

### Phase 1：脚本预检（无子 Agent）

```bash
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" --summary
```

预检 3～5 秒内输出环境 ISA、工具链（含通用同级 `compat_go` 探测）、`build_tags`、静态 `hw-probe` / `compute-kernel` 分类及包级基准清单（本阶段严禁试编译或修改系统二进制）。

### Phase 2：条件确认与路径锁定

检查 `preflight.json` 的 `project.routing`：
- `requires_user_confirmation == false`（存在 Plan 9 `.s` 且工具完备）时直接执行下方命令自动锁定，不向用户提问。
- 仅 `confirmation_blockers` 非空（缺工具 / CGO / `generator` 选择）时提问，且严禁提供放弃汇编改用 `lightweight` 或纯 Go 的选项。

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" confirm \
  --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json"
```

| 轨道 | 适用项目 | 后续路径 |
| :--- | :--- | :--- |
| `perf-kernel` | 存在任意可迁移 `amd64` Plan 9 `.s`（默认路径） | 完整执行 Phase 3 → Phase 4（全部产出 `*_arm64.s`）→ Phase 5 |
| `generator` | 含真实 arm64 生成能力的 `avo` 或 Sonic Native | 先走生成器重生成 → 其余 `.s` 进 Phase 4 |
| `lightweight` | 纯 Go 或仅含 `hw-probe`（无任何计算 `.s`） | 跳过向量管线 → Phase 3 修标签 → Phase 5 |

### Phase 3：基线构建与热点排序（详见 [source-migration-scan/SKILL.md](source-migration-scan/SKILL.md)）

1. 仅当 `routing.devkit_required == true` 时运行 DevKit；修复 CGO、构建配置、`missing_arm64_accel_files`（检查必含 `arm64`）与负向标签互斥并让 ARM64 基线构建通过。
2. `perf-kernel` 轨执行采样与优先级排队（仅排序，不剪枝回退纯 Go）：
   ```bash
   python3 -B "$SKILL_DIR/scripts/go_verify_gate.py" profile \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
     --preflight "$WORK_DIR/reports/preflight.json" --go "$PROJECT_GO" \
     --out "$WORK_DIR/reports/profile_coverage.json"
   python3 -B "$SKILL_DIR/scripts/state_manager.py" prioritize \
     --work-dir "$WORK_DIR" --profile-report "$WORK_DIR/reports/profile_coverage.json"
   ```
   所有可迁移 `.s` 均保持 `pending`，按 `cpu_pct` 从高到低进入 Phase 4 并行队列。

### Phase 4：并行 Worktree 与快筛验证（详见 [plan9-operator-workflow.md](references/plan9-operator-workflow.md)）

主控循环执行 `state_manager.py next-batch --max-parallel 3` + `migration_workspace.py wt-add` 按包派发 Worker（无基准包用 `go_verify_gate.py render-bench` 补标准微基准），完成后 `wt-merge` 合入：

1. CPG 与布局探测：`plan9-cfg/prepare.py` + `run.py` + `brief.py`（关注 `distinct_primary_families`、冗余 `_bmi2` 归组、`GC SAFETY ALERT`）；涉及宿主偏移先跑 `go_layout_probe.py inspect`。
2. `c2plan9` 转译与体积检查：`fast_path=true` 只编译声明档位（短尾叶子原语优先 `standard-kernels` 单调用入口）；自定义内核采用 `--opt-level auto` 编译并防止 `--batch` 重复编译同 `c_func`。
3. 快速正确性检查与 ABBA 调优：
   - 运行 `go_verify_gate.py pkg --stage fast`（含差分/保护页、`nm .abi0`）→ `plan9_verify_entries.py run --mode screen`。
   - 若宽 SIMD 候选未胜出或触发 `CODE_BLOAT`/`REG_SPILL`，按预算调优或切换紧凑零帧标量 ARM64 `.s`（不放弃汇编回退纯 Go）。
4. 胜出者完整检查与加锁确认：
   - 对确认保留内核执行 `go_verify_gate.py pkg --stage full` + `plan9_verify_entries.py run --mode final --rounds-adaptive --lock-file "$WORK_DIR/build/bench.lock"`。
   - 若 `<128B` 小输入退化，补长度 `cutoff` 复测并传 `--cutoff-applied`，最后执行 `state_manager.py entry --gate-receipt ...` 登记完成。

### Phase 5：全仓回归与交付（详见 [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md) 与 [migration-summary/SKILL.md](migration-summary/SKILL.md)）

1. 执行 `migration_workspace.py wt-clean` 后运行 `go_verify_gate.py repo --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json" --go "$PROJECT_GO"`。
   - 全量 `Mem//6`、`-short` `Mem//3`，`-short -race` 采用完整 `--timeout-sec` + OOM `-p 1` 自动恢复，产出 `reports/repo_gate_receipt.json`。
2. 执行 `state_manager.py gate`（校验 `repo_gate_receipt.json`、拆分 Phase 4/5 计时并生成双报告），再执行 `migration_workspace.py patch`（严禁 `--allow-partial`）。

## 按需参考加载表（禁止启动时预读，仅在触发条件成立时读取）

| 触发场景 | 仅此时读取对应文档 |
| :--- | :--- |
| 判断 CGO/依赖/工具链兼容或修改 `kunpeng_confirmed.md` | [environment-prepare/SKILL.md](environment-prepare/SKILL.md)、[dependency-analysis/SKILL.md](dependency-analysis/SKILL.md) |
| 弱网或离线环境准备 Go 工具链、模块缓存或 DevKit | [offline-dependencies.md](references/offline-dependencies.md) |
| 项目含独立 `.c`/`.cpp` 源码（非 Go 内嵌 CGO）需委托适配 | [cpp-delegation.md](source-migration-scan/references/cpp-delegation.md) |
| `avo` 或 Sonic Native 生成器轨（`track == generator`） | [avo-generation.md](source-migration-scan/references/avo-generation.md)、[native-loader-migration.md](source-migration-scan/references/native-loader-migration.md) |
| 多档位 Go 宿主的 `.s` 归组、HWCAP 探测与 ARM64 阶梯设计 | [isa-tier-dispatch.md](source-migration-scan/references/plan9/isa-tier-dispatch.md)、[go-runtime-abi.md](references/go-runtime-abi.md) |
| 汇编包含 `SYSCALL`/`SVC` 或直接 Linux 系统调用封装 | [linux-syscall-abi.md](source-migration-scan/references/plan9/linux-syscall-abi.md) |
| 编写 `c2plan9` 复杂状态机、处理 `CODE_BLOAT`/`REG_SPILL` 或调优 SVE | [arm64-performance-patterns.md](source-migration-scan/references/plan9/arm64-performance-patterns.md)、[sve-idioms.md](source-migration-scan/references/plan9/sve-idioms.md)、`playbooks/*.md` |
| 查询特定 amd64→arm64 指令等价写法 | 直接运行 `scripts/isa_lookup.py` 查询 CSV（禁止手翻大表） |
| 遇到编译、链接、`-race` 或 Go 1.16 `asm` 报错 | [build-error-quickfix.md](sourcecode-build-verify/references/build-error-quickfix.md) |

> 跨助手提问约定：交互式提问落到对应助手阻塞工具（如 `AskUserQuestion` / `question` / `ask_question`），不得用纯文本替代交互确认。
