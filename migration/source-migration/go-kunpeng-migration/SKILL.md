---
name: go-kunpeng-migration
description: Go 项目 x86→鲲鹏（aarch64）源码迁移与向量优化主控 Skill（v7）。支持 go mod、Bazel、Make、Blade 等构建系统，涵盖确定性预检与三轨分流、CGO 与依赖适配、Plan 9 汇编轻量 CPG 摘要、Standard Kernels / Playbooks / 开放世界合成、Clang c2plan9（兼容 Go 1.16+ WORD 与 SVE/NEON）、自动动态验证及端到端性能择优交付。
license: MulanPSL-2.0
metadata:
  author: Kunpeng DevKit
---

# Go 项目 Kunpeng（ARM64）迁移与优化主控 Skill（v7）

## 核心原则

1. **双架构兼容**：所有修改通过 `//go:build` + `// +build`（兼容 Go 1.16+）或构建配置隔离，绝不破坏原有 `amd64` 能力。
2. **原始源码只读，补丁交付**：全程不得修改 `SOURCE_ROOT`。在 `WORK_DIR/source` 独立副本中修改与验证，收尾校验原始源码后导出 `$WORK_DIR/reports/migration.patch`（参见 [migration-workspace.md](references/migration-workspace.md)）。
3. **开放世界迁移 + 资产加速 + 动态裁决**：
   - `standard-kernels` / `playbooks` / `building-blocks` 是**高置信加速器与调优蓝图**，不再设“未覆盖即跳过”的封闭禁令。
   - 唯一准入裁决者是 **ARM64 正交分层验证门禁**（`scripts/go_verify_gate.py`：双架构 build/vet + 独立 Oracle 差分 + 尾保护页 + SVE P0-2 并发压测 + `-short -race` + 两阶段 ABBA `benchstat`）。
4. **绿基线、Profile 剪枝与正交分层**：先打通 ARM64 纯 Go 绿基线并跑端到端 CPU profile，由 `state_manager.py prioritize --auto-prune-cold` 自动将 **CPU 占比 < 阈值（默认 `5%`）且已有纯 Go 回退**的冷入口直接结案为 `pure-go-verified`；只对真实热点和无纯 Go 兜底的必迁入口投入汇编优化。**严禁**对负向标签叠加 `-race`，**严禁**在单内核阶段冒泡跑父包全量 `-race`。
5. **Clang-only `c2plan9` 强制主力通道（兼容 Go 1.16+）**：NEON / SVE / CRC32 / Crypto 以及所有 `> 60` 行或含循环/状态机的内核**必须**优先复用 `standard-kernels/` 或以 freestanding C Intrinsics 编写，经 `scripts/c2plan9.py`（Clang `-ffixed-x28 -ffixed-x18 -ffixed-x30 -fno-jump-tables -mno-outline-atomics`，支持 `--batch` 与 `--opt-level O3/O2/Os`）转译为带 `WORD $0x...` 与 Go 1.16+ 双标签的 Plan 9 `.s`，机械拦截 `BL`、重定位与保留寄存器；仅 `≤ 60` 行极短标量/系统指令内核可直写精简 Plan 9。
6. **Code over Prompt、包级并行与无人值守硬闸门**：全流程状态由 `scripts/state_manager.py` 维护。Phase 2 用户确认一次后展开队列；Phase 3 自动剪枝冷热点；Phase 4 主控通过 `next-batch` + `migration_workspace.py wt-add/wt-merge` 按 **Go 包**并行派发独立干净上下文 Worker 子 Agent（`bench.lock` 串行测速，分级时间预算防空转），**严禁中途停工输出 `CONTINUATION_NOTES.md`**；未通过 `go_verify_gate.py repo` 与 `state_manager.py gate` 硬闸门禁止交付 `migration.patch`。
7. **内容通用 & Skill 不含自测**：Skill 内不含具体项目路径或自测用例，领域经验以项目无关的标准内核与 Playbook 形式沉淀。

---

## 工作目录约定

```bash
SOURCE_ROOT=<原始项目绝对路径>
WORKSPACE_ROOT=<IDE工作区根目录绝对路径>
WORK_DIR="$(dirname "$WORKSPACE_ROOT")/$(basename "$WORKSPACE_ROOT")-arm-migration"
PROJECT_ROOT="$WORK_DIR/source"
```

初始化隔离副本与统一状态文件（所有非源码目录由 `scripts/migration_workspace.py` 的 `EXCLUDED_DIRS` 强制排除）：

```bash
python3 -B "$SKILL_DIR/scripts/migration_workspace.py" init \
  --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/state_manager.py" init \
  --work-dir "$WORK_DIR" --source-root "$SOURCE_ROOT"
```

---

## 整体流程（5 阶段 + 三轨分流）

> **Phase 1（秒级确定性预检）** → **Phase 2（一次确认 & 三轨分流）** → **Phase 3（绿基线 & 端到端 Profile）** → **Phase 4（逐热点小闭环迁移与优化）** → **Phase 5（双架构回归 & 一键交付）**

---

### Phase 1：秒级确定性预检（脚本主导，零子 Agent）

执行单一只读预检脚本，3～5 秒内完成原环境检测与依赖/源码扫描（**本阶段严禁自动安装工具、修改系统二进制或试编译项目**）：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event start
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" \
  --summary
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event end
```

详细环境补充与 `kunpeng_confirmed.md` 免检清单核对见 [environment-prepare/SKILL.md](environment-prepare/SKILL.md) 与 [dependency-analysis/SKILL.md](dependency-analysis/SKILL.md)。

---

### Phase 2：一次确认与三轨分流（强阻塞门禁）

读取 `$WORK_DIR/reports/preflight.json`，汇总全部需用户决策的项（缺失工具是否安装、CGO SIMD 策略、私有依赖/vendor 架构冲突、免检清单分支切换确认、`avo` 生成路线选择、以及热点剪枝阈值 `hot_threshold` 默认 `5.0%` 与包级并行度 默认 `3`），**必须调用交互式提问工具**一次性向用户确认（至少含 `confirm_proceed`），不得用纯文本问句代替。

确认后立即用 `state_manager.py confirm` 一次性写入轨道、全部决策并展开强制队列 `required_targets` 与 `accel_tag_targets`（统一记入 `migration_state.json`）：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" confirm \
  --work-dir "$WORK_DIR" \
  --preflight "$WORK_DIR/reports/preflight.json" \
  --track <lightweight|generator|perf-kernel> \
  --hot-threshold 5.0 \
  --decision scope=<all|simd-only>
```

| 轨道（`preflight.json` 建议） | 适用项目 | 后续路径 |
| :--- | :--- | :--- |
| **`lightweight`**（轻量轨） | 纯 Go、仅缺 build tags、或少量短标量/运行时汇编（如 `goid`/hook） | 跳过 DevKit 与向量化管线 → 直接 Phase 3 修标签/标量移植 → Phase 5 验收（~10 分钟收工） |
| **`generator`**（生成器轨） | 含真实 arm64 生成能力的 `avo` 源或 Sonic Native 生成链 | 按 [avo-generation.md](source-migration-scan/references/avo-generation.md) 或 [native-loader-migration.md](source-migration-scan/references/native-loader-migration.md) 生成并集成（检查上游 arm64 性能参数）→ 其余手写 `.s` 视热度进 Phase 4 |
| **`perf-kernel`**（高性能内核轨） | 含手写 SSE/AVX/CRC/Crypto 或大体积 Plan 9 汇编 | 完整执行 Phase 3（绿基线 + Profile 排序）→ Phase 4（主控+单内核子 Agent 闭环）→ Phase 5 |

---

### Phase 3：绿基线 + 端到端 Profile + 热点排队

详细步骤见 [source-migration-scan/SKILL.md](source-migration-scan/SKILL.md)：

1. **条件触发 DevKit 扫描**：仅当 `preflight.json` 中 `routing.devkit_required == true`（存在 CGO / 独立 C/C++ 代码）时执行 DevKit `-s go,c,c++,asm` 扫描；纯 Go + Plan 9 项目直接跳过 DevKit（DevKit 对 Plan 9 零覆盖）。
2. **构建与标签适配（含纯 Go 加速标签）**：
   - 修复 CGO intrinsics/内联汇编与 `go.mod`/Bazel/Make/Blade 的 arm64 构建配置；
   - **修复 `missing_arm64_accel_files`**：为 `preflight.json` 检出的纯 Go 小端/非安全加速开关文件（如 `internal/le/unsafe_enabled.go`）补入 `arm64`，并调用 `state_manager.py accel-tag --status done` 销账；
   - 核对并修复 `!arm64`、`!amd64` 排除式标签与 `noasmtest` 负向标签互斥（新增实现文件须带双标签 `//go:build arm64 && !noasmtest` + `// +build arm64,!noasmtest`，兜底文件升级为 `(!amd64 && !arm64) || noasmtest`）；
   - 对无纯 Go 兜底的刚需短标量入口（如 `goid`/icache 维护）先完成兼容移植。
3. **验证 ARM64 绿基线 & 热点排队 + 冷路径自动剪枝**：
   - 在目标机跑通 `go build ./...`、`go vet ./...` 与基础快速回归；
   - **仅 `perf-kernel` 轨**：执行端到端 benchmark + `go test -cpuprofile="$WORK_DIR/reports/baseline_cpu.out"`，随后**必须**调用 `state_manager.py prioritize --auto-prune-cold` 写入各入口 CPU 占比、降序排列热点并自动将 `< hot_threshold`（默认 `5%`）且具备纯 Go 回退的冷入口结案为 `pure-go-verified`（无纯 Go 回退的刚需入口绝不剪枝）。

---

### Phase 4：无人值守并行闭环（包级 Worktree 分治 + 正交单包门禁）

严格按 [plan9-operator-workflow.md](references/plan9-operator-workflow.md) 执行，**禁止跨多包混改，禁止单会话硬扛超大规模汇编**：

- **包级并行 Worktree 调度**：主控循环执行 `state_manager.py next-batch --max-parallel 3` 领取至多 3 个**不同 Go 包**的当前最热目标，通过 `migration_workspace.py wt-add` 为每个 Worker 分配独立 worktree（`$WORK_DIR/wt/<worker>`）并派发干净上下文子 Agent；Worker 闭环完成后由主控通过 `migration_workspace.py wt-merge` 合入 `PROJECT_ROOT` 并刷新批次，直到全部清零。
- **分级时间与调优预算**（超时或达标即收敛，禁止无止境“性能炼丹”）：L1 标准内核直通 `≤ 10 分钟`，L2 普通内核 `≤ 20 分钟`，L3 超大复杂状态机 `≤ 40 分钟`（性能调优最多 `2 轮`）。

单个热点闭环标准动作：
1. **轻量 CPG 体检与偏移探测**：离线构建/复用缓存 `plan9-cfg` 跑 `run.py` + `brief.py`（命中标准内核时 **`fast_path=true` 锁死 `index.json` 声明档位**，禁止自行发明额外无效档位；自动跳过 `redundant-x86-tier` 变体）。涉及宿主偏移时用 `scripts/go_layout_probe.py inspect` 实时探测。
2. **强制向量/C2Plan9 主通道**：
   - `fast_path=true`（命中 `standard-kernels/`）→ **仅编译实测**声明的 C 文件；
   - 复杂状态机/开放世界且 `> 60` 行 → 参考 `playbooks/` + `-I building-blocks/` 编写 freestanding C Intrinsics，经 **`scripts/c2plan9.py`**（多变体用 `--batch`；超大代码膨胀可切 `--opt-level O2/Os`）转译；仅 `≤ 60` 行极短标量/系统指令可直写精简 Plan 9。
   - 若 CPG 检出 `gc_pointer_writes`，强制将指针字段写回留在 Go 宿主层。
3. **正交单包动态门禁（严禁跨包冒泡与负向 `-race`）**：
   - 独立 Oracle 差分 + `go_verify_gate.py render-guard` 尾部保护页测试 +（仅 SVE 候选）P0-2 并发压测；
   - **必须**调用 `scripts/go_verify_gate.py pkg --pkg <pkg_rel> --preflight "$WORK_DIR/reports/preflight.json" --asm-file <path> --out "$WORK_DIR/build/verify/<id>_gate.json"` 在**当前最小目标包**内一次性完成双架构 `build/vet`、`.abi0` `go tool nm` 校验、非 `-race` 功能测试、`go test -short -race` 与负向标签 `-short` 检查；
   - **4 条测试硬禁令**：① 禁止在 Phase 4 冒泡跑父包或 `./...` 全量 `-race`；② 禁止对 `noasm`/`noasmtest`/`nounsafe`/`purego` 负向标签叠加 `-race`；③ 禁止自发追加耗时 `go test -fuzz`、`-asan` 或 `nohup` 等待脚本；④ 确认保持纯 Go 回滚删文件后，禁止再重跑 `-race`。
4. **两阶段 ABBA 择优（带互斥锁）& 小输入当场闭环**：
   - 多档候选先用 `scripts/plan9_verify_entries.py run --mode screen --rounds-adaptive`（3 轮/150ms）快筛；最终胜出候选执行 `--mode final --rounds-adaptive --lock-file "$WORK_DIR/build/bench.lock"`（6 轮/300ms/180s 预算，同包或同树 `-tags <neg_tag>` 对比，多 Worker 自动排队独占 CPU）；
   - `< 128B` 若退化 `> 3%`，当场在 Go 分派或 C 入口加长度 `cutoff` 复测消除（传 `--cutoff-applied`）；确认保持纯 Go 的目标直接清理临时改动并销账；
   - 每次闭环后执行 `state_manager.py entry --target-id <id> --asm-file <path> --project-root "$PROJECT_ROOT" --gate-receipt "$WORK_DIR/build/verify/<id>_gate.json"` 销账。

---

### Phase 5：单次全仓正交回归、硬闸门验收与一键交付

编译排错详见 [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md)，报告与补丁导出详见 [migration-summary/SKILL.md](migration-summary/SKILL.md)：

1. **清理工作树 & 单次全仓正交回归**：先确认 `migration_workspace.py wt-clean`，再运行 **1 次** `scripts/go_verify_gate.py repo --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json"`（全仓双架构 `build/vet` + 默认配置全量非 `-race` `go test ./...` + 默认配置 `go test -short -race ./...` + 负向标签 `go test -short` + 可选 `--compat-go` Go 1.16 校验），产出 `repo_gate_receipt.json`。
2. **强制完结硬闸门**：执行 `state_manager.py gate --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" --source-root "$SOURCE_ROOT"`，核验全部目标清零（无 `pending`/`in_progress`）、`repo_gate_receipt.json` 绿灯、`.abi0` & 双标签通过、无 `CONTINUATION_NOTES.md` 且 `SOURCE_ROOT` 未改。
3. **报告与自动基线补丁**：调用 `state_manager.py render` 生成 `migration_summary_report.md`，调用 `plan9_verify_entries.py report` 合并各内核结果生成非空 `plan9_operator_optimization_report.md`，再调用 `migration_workspace.py patch` 导出 `$WORK_DIR/reports/migration.patch`。

---

## 子 Skill 与核心脚本导航

| 模块 | 路径 | 职责 |
| :--- | :--- | :--- |
| 预检脚本 | `scripts/preflight_scan.py` | Phase 1 秒级只读环境/项目画像、纯 Go 加速标签检测与三轨分流 |
| 状态账本与硬闸门 | `scripts/state_manager.py` | `confirm` 建账、`prioritize --auto-prune-cold` 剪枝排热点、`next-batch` 派工、`gate` 拦截与报告渲染 |
| 隔离与基线补丁 | `scripts/migration_workspace.py` | 副本初始化（`init`）、并行工作树（`wt-add/wt-merge/wt-clean`）、只读校验与联动闸门自动导出补丁 |
| C→Plan9 转译器 | `scripts/c2plan9.py` | Clang-only C Intrinsics → Go 1.16+ Plan 9 `.s`（支持 `--batch` 与 `--opt-level`） |
| 通用偏移探针 | `scripts/go_layout_probe.py` | `reflect.TypeOf` 实时探测任意 Go struct 偏移与 `[GC_PTR]` 指针标记 |
| CPG 体检摘要 | `scripts/plan9-cfg/{prepare,run,brief}.py` | 离线缓存编译提取器、标准内核快路径锁档与 `_bmi2` 同族变体归组 |
| ISA 语料速查 | `scripts/isa_lookup.py` | 按需查询 393 条 Plan 9 `amd64→arm64` 语义映射 CSV |
| 正交验证与基准器 | `scripts/go_verify_gate.py`, `scripts/plan9_verify_entries.py` | 单包/全仓正交门禁、保护页渲染与加锁两阶段 ABBA 自适应择优 |
| 阶段子 Skill | `environment-prepare/`, `dependency-analysis/`, `source-migration-scan/`, `sourcecode-build-verify/`, `migration-summary/` | 各阶段细则、错误速查表与参考文档 |

---

## 跨助手工具映射约定

正文中的「向用户提问」必须落到具体编程助手的结构化阻塞提问工具（如 Claude Code `AskUserQuestion`、OpenCode `question`、Antigravity `ask_question`），不得用纯文本回复代替确认闸门。
