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
   - 唯一准入裁决者是 **ARM64 动态验证门禁**（双架构 build/vet + 独立 Oracle 差分 + 尾保护页防越界读 + SVE P0-2 并发压测 + 全量 `-race` 测试 + 多尺寸/端到端 `benchstat`）。
4. **绿基线与端到端 Profile 先行**：先打通 ARM64 纯 Go 绿基线并跑端到端 CPU profile，只对真实热点（占比 ≥ 5%）和无纯 Go 兜底的必迁入口投入汇编/向量优化，避免冷路径无效改造。
5. **Clang-only `c2plan9` 强制主力通道（兼容 Go 1.16+）**：NEON / SVE / CRC32 / Crypto 以及所有 `> 60` 行或含循环/状态机的内核**必须**优先复用 `standard-kernels/` 或以 freestanding C Intrinsics 编写，经 `scripts/c2plan9.py`（Clang `-ffixed-x28 -ffixed-x18 -ffixed-x30 -fno-jump-tables -mno-outline-atomics`，支持 `--batch` 多变体合并为单个 `.s`）转译为带 `WORD $0x...` 与 Go 1.16+ 双标签的 Plan 9 `.s`，机械拦截 `BL`、重定位与保留寄存器；仅 `≤ 60` 行极短标量/系统指令内核可直写精简 Plan 9。
6. **Code over Prompt 与无人值守完结门禁**：确定性探测、结构偏移探测、安全门禁与报告汇总均由 `scripts/` 脚本执行；全流程状态统一记录于 `$WORK_DIR/reports/migration_state.json`（`scripts/state_manager.py`）。Phase 2 用户确认一次后展开 `required_targets` 强制队列；多内核/大内核由主控派发**单内核独立干净上下文子 Agent**按热度降序逐个闭环，**严禁中途停工输出 `CONTINUATION_NOTES.md` 等续作笔记**；未通过 `state_manager.py gate` 硬闸门禁止交付 `migration.patch`。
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

读取 `$WORK_DIR/reports/preflight.json`，汇总全部需用户决策的项（缺失工具是否安装、CGO SIMD 策略、私有依赖/vendor 架构冲突、免检清单分支切换确认、以及 `avo` 生成路线选择），**必须调用交互式提问工具**一次性向用户确认（至少含 `confirm_proceed`），不得用纯文本问句代替。

确认后立即用 `state_manager.py confirm` 一次性写入轨道、全部决策并展开强制队列 `required_targets` 与 `accel_tag_targets`（统一记入 `migration_state.json`，不再手写零散文本日志）：

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" confirm \
  --work-dir "$WORK_DIR" \
  --preflight "$WORK_DIR/reports/preflight.json" \
  --track <lightweight|generator|perf-kernel> \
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
3. **验证 ARM64 绿基线 & 按热度排好强队列**：
   - 在目标机跑通 `go build ./...`、`go vet ./...`、`go test ./...`（含 `-tags noasmtest`）；
   - **仅 `perf-kernel` 轨**：执行端到端 benchmark + `go test -cpuprofile="$WORK_DIR/reports/baseline_cpu.out"`，随后**必须**调用 `state_manager.py prioritize` 写入各入口 CPU 占比并降序重排 `required_targets`（最热入口排第一，杜绝先挑小文件逃避大热点）：
     - 有纯 Go 回退且确认无需迁移的冷入口，必须显式调 `state_manager.py entry --target-status pure-go-verified` 或 `--target-status na --exempt-reason ...` 结案（不得留 `pending`）。

---

### Phase 4：无人值守闭环（主控调度 + 单内核子 Agent 分治）

严格按 [plan9-operator-workflow.md](references/plan9-operator-workflow.md) 执行，**禁止跨多入口混改，禁止单会话硬扛超大规模汇编**：

- **子 Agent 分治调度规则**：当 `required_targets` 待迁移内核 `>= 2` 个或单文件 `> 300` 行时，主控 Agent 只负责调度，通过 `state_manager.py next-target` 逐个取出热度最高（`cpu_pct` 最大）的 `pending` 目标，**每次派发一个全新干净上下文的 Worker 子 Agent** 专攻该单入口（超大规模多家族 `.s` 如 > 2000 行可按函数族进一步拆分子任务）；主控验收结果后再派发下一个，直到 `remaining == 0`。

单个热点闭环标准动作：
1. **轻量 CPG 体检与偏移探测**：离线构建 `plan9-cfg` 跑 `run.py` + `brief.py`（自动聚类并标记可跳过的 `_bmi2`/`_avx512` x86 重复变体，定位纯 Go 参考，检测 `gc_pointer_writes` 安全告警）。涉及宿主结构体偏移时用 `scripts/go_layout_probe.py inspect` 实时探测，严禁硬编码偏移。
2. **强制向量/C2Plan9 主通道**：
   - `brief.md` 命中 `assets/plan9-arm64/standard-kernels/` → **必须**实例化并实测对应 C Intrinsics；
   - 复杂状态机/未命中且 `> 60` 行 → 优先参考 `playbooks/` + `-I building-blocks/` 编写 freestanding C Intrinsics，经 **`scripts/c2plan9.py`**（多变体入口用 `--batch` 合并为单个 `.s`）生成 `scalar` / `neon` / `sve` 候选并输出 Go 1.16+ 双标签；仅 `≤ 60` 行极短标量/系统指令可直写 Plan 9。
   - 若 CPG 检出 `gc_pointer_writes`，强制将指针字段写回留在 Go 宿主层。
3. **5 关动态验证门禁**（全部通过才允许测速，失败反馈自动修复 ≤ 5 轮，否则淘汰该档）：
   - ① `arm64` + `amd64` + `-tags noasmtest` 构建、`go vet`（`asmdecl`）与 `go tool nm` `.abi0` 符号验证；
   - ② 独立 Oracle 差分对拍（复用 `assets/plan9-arm64/tests/`：`cases.json` + `writable_calls/states`）；
   - ③ `guard_page_test.go.tmpl` 尾保护页防 SIMD 越界读；
   - ④ 仅 SVE 候选：P0-2 并发抢占压测（8 goroutine × 3000 轮 + GC）；
   - ⑤ 目标包全量 `go test -race`。
4. **多尺寸 + 端到端择优 & 小输入退化当场闭环**：
   - 使用 `scripts/plan9_verify_entries.py --rounds-adaptive` 在目标机同进程测多尺寸梯度（`16B`～`256KB`）+ 端到端基准；
   - **当场消弭小输入回归**：若 `< 128B` 出现 > 3% 退化（ABI0 调用开销倒挂），**必须在当轮即刻**加入运行时长度阈值 `cutoff` 直接调用分派并复测确认消除回归（传入 `--cutoff-applied`），禁止以“后续优化建议”留尾巴；
   - 每次闭环完立即执行 `state_manager.py entry --target-id <id> --asm-file <path> --project-root "$PROJECT_ROOT" --abi0-verified` 销账。

---

### Phase 5：硬闸门验收、双架构回归与一键交付

编译排错详见 [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md)，报告与补丁导出详见 [migration-summary/SKILL.md](migration-summary/SKILL.md)：

1. **全仓库双架构回归**：`GOOS=linux GOARCH=arm64 go build/vet/test ./...`（默认 + 负向标签）与 `GOOS=linux GOARCH=amd64 go build/vet ./...`。
2. **强制完结硬闸门**：执行 `state_manager.py gate --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" --source-root "$SOURCE_ROOT"`，确认 `pending == 0`、`pending_accel_tags == 0`、零未修回归、全部已迁移内核 `.abi0` & 双标签校验通过、无 `CONTINUATION_NOTES.md` 等半途文档且原始源码未改。
3. **报告与自动基线补丁**：调用 `state_manager.py render` 生成 `$WORK_DIR/reports/migration_summary_report.md`，调用 `migration_workspace.py patch --source "$SOURCE_ROOT" --work-dir "$WORK_DIR"` 自动基于起始基线导出 `$WORK_DIR/reports/migration.patch`。

---

## 子 Skill 与核心脚本导航

| 模块 | 路径 | 职责 |
| :--- | :--- | :--- |
| 预检脚本 | `scripts/preflight_scan.py` | Phase 1 秒级只读环境/项目画像、纯 Go 加速标签检测与三轨分流 |
| 状态账本与硬闸门 | `scripts/state_manager.py` | `confirm` 建账、`prioritize` 排热点、`next-target` 派工、`gate` 拦截与报告渲染 |
| 隔离与基线补丁 | `scripts/migration_workspace.py` | 副本初始化（`init`）、只读校验（`check`）、联动闸门自动基线导出（`patch`） |
| C→Plan9 转译器 | `scripts/c2plan9.py` | Clang-only C Intrinsics → Go 1.16+ Plan 9 `.s`（支持 `--batch` 多变体合并） |
| 通用偏移探针 | `scripts/go_layout_probe.py` | `reflect.TypeOf` 实时探测任意 Go struct 偏移与 `[GC_PTR]` 指针标记 |
| CPG 体检摘要 | `scripts/plan9-cfg/{prepare,run,brief}.py` | 离线 Go 1.23+ 提取器、紧凑 `Function Brief` 与 `_bmi2` 同族变体归组 |
| ISA 语料速查 | `scripts/isa_lookup.py` | 按需查询 393 条 Plan 9 `amd64→arm64` 语义映射 CSV |
| 验证与基准器 | `scripts/plan9_tests.py`, `scripts/plan9_verify_entries.py` | 差分/保护页模板渲染与同进程 ABBA 自适应择优 |
| 阶段子 Skill | `environment-prepare/`, `dependency-analysis/`, `source-migration-scan/`, `sourcecode-build-verify/`, `migration-summary/` | 各阶段细则、错误速查表与参考文档 |

---

## 跨助手工具映射约定

正文中的「向用户提问」必须落到具体编程助手的结构化阻塞提问工具（如 Claude Code `AskUserQuestion`、OpenCode `question`、Antigravity `ask_question`），不得用纯文本回复代替确认闸门。
