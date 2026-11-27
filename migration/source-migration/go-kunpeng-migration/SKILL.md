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
5. **Clang-only `c2plan9` 主力通道（兼容 Go 1.16+）**：NEON / SVE / CRC32 / Crypto 内核优先写 freestanding C Intrinsics，经 `scripts/c2plan9.py`（Clang `-ffixed-x28 -ffixed-x18 -mno-outline-atomics`）转译为带 `WORD $0x...` 的 Plan 9 `.s`，机械拦截 `BL`、重定位与保留寄存器误用；`<50` 行极短标量/系统指令内核可直写 Plan 9。
6. **Code over Prompt 与单一真相源**：确定性探测、结构偏移探测、安全门禁与报告汇总均由 `scripts/` 脚本执行；全流程状态统一记录于 `$WORK_DIR/reports/migration_state.json`（`scripts/state_manager.py`）。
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

确认后用 `state_manager.py` 记录用户决策与分流轨道：

| 轨道（`preflight.json` 建议） | 适用项目 | 后续路径 |
| :--- | :--- | :--- |
| **`lightweight`**（轻量轨） | 纯 Go、仅缺 build tags、或少量短标量/运行时汇编（如 `goid`/hook） | 跳过 DevKit 与向量化管线 → 直接 Phase 3 修标签/标量移植 → Phase 5 验收（~10 分钟收工） |
| **`generator`**（生成器轨） | 含 `avo` 生成源或 Sonic Native 生成链 | 按 [avo-generation.md](source-migration-scan/references/avo-generation.md) 或 [native-loader-migration.md](source-migration-scan/references/native-loader-migration.md) 生成并集成（检查上游 arm64 性能参数）→ 其余手写 `.s` 视热度进 Phase 4 |
| **`perf-kernel`**（高性能内核轨） | 含手写 SSE/AVX/CRC/Crypto 或大体积 Plan 9 汇编 | 完整执行 Phase 3（绿基线 + Profile）→ Phase 4（逐热点闭环优化）→ Phase 5 |

---

### Phase 3：绿基线 + 端到端 Profile（先跑通，再看瓶颈）

详细步骤见 [source-migration-scan/SKILL.md](source-migration-scan/SKILL.md)：

1. **条件触发 DevKit 扫描**：仅当 `preflight.json` 中 `routing.devkit_required == true`（存在 CGO / 独立 C/C++ 代码）时执行 DevKit `-s go,c,c++,asm` 扫描；纯 Go + Plan 9 项目直接跳过 DevKit（DevKit 对 Plan 9 零覆盖）。
2. **构建与标签适配**：
   - 修复 CGO intrinsics/内联汇编与 `go.mod`/Bazel/Make/Blade 的 arm64 构建配置；
   - 核对并修复 `!arm64`、`!amd64` 排除式标签与 `noasmtest` 负向标签互斥（新增实现文件须带 `arm64 && !noasmtest`，兜底文件升级为 `(!amd64 && !arm64) || noasmtest`）；
   - 对无纯 Go 兜底的刚需短标量入口（如 `goid`/icache 维护）先完成兼容移植。
3. **验证 ARM64 绿基线**：
   - 在目标机跑通 `go build ./...`、`go vet ./...`、`go test ./...`（含 `-tags noasmtest`）；
   - **仅 `perf-kernel` 轨**：执行项目端到端 benchmark + `go test -cpuprofile="$WORK_DIR/reports/baseline_cpu.out"`，按 CPU 占比列出热点入口清单：
     - 有纯 Go 回退且端到端占比 `< 5%` 的冷入口 → **直接保持纯 Go**；
     - 占比 `≥ 5%` 或无纯 Go 回退的入口 → 进入 Phase 4 逐个闭环。

---

### Phase 4：逐热点小闭环迁移与优化（Plan 9 专项）

对 Phase 3 排出的每个热点入口，按 [plan9-operator-workflow.md](references/plan9-operator-workflow.md) 逐个执行单入口闭环（禁止批量盲改后统一排错）：

1. **轻量 CPG 体检摘要**：离线构建 `plan9-cfg`（宿主机 Go ≥ 1.23 直接构建，无需联网下载），运行 `run.py` + `brief.py` 输出紧凑 `Function Brief`（Go 签名、纯 Go 参考源码、`gc_pointer_writes` 安全告警、ISA/魔数指纹与建议路线）。若涉及宿主结构体偏移，用 `scripts/go_layout_probe.py inspect` 实时探测，严禁硬编码偏移。
2. **语义路由 & 多档代码生成**：
   - 命中 `assets/plan9-arm64/standard-kernels/` → 直接实例化 C Intrinsics；
   - 命中 `assets/plan9-arm64/playbooks/` → 依据蓝图契约 + `building-blocks/` 现场合成；
   - 未命中（开放世界）→ 基于纯 Go 语义 + `brief.md` + `scripts/isa_lookup.py`（查询 393 条 CSV 语料）+ `abi-examples/` 现场合成。
   - NEON/SVE/CRC/Crypto 经 **`scripts/c2plan9.py`**（Clang-only，`-I assets/plan9-arm64/building-blocks`，`--go` 核验兼容 Go 1.16+）生成 `scalar` / `neon` / `sve` 候选；`<50` 行极短标量/系统指令可直写 Plan 9。
   - 若 CPG 检出 `gc_pointer_writes`，强制将指针字段写回留在 Go 宿主层。
3. **5 关动态验证门禁**（全部通过才允许测速，失败反馈自动修复 ≤ 5 轮，否则淘汰该档）：
   - ① `arm64` + `amd64` + `-tags noasmtest` 构建与 `go vet`；
   - ② 独立 Oracle 差分对拍（复用 `assets/plan9-arm64/tests/`：`cases.json` + `writable_calls/states` 地址隔离检查）；
   - ③ `guard_page_test.go.tmpl` 尾保护页防 SIMD 越界读；
   - ④ 仅 SVE 候选：P0-2 并发抢占压测（8 goroutine × 3000 轮 + GC）；
   - ⑤ 目标包全量 `go test -race`。
4. **多尺寸 + 端到端 Benchstat 择优 & 运行时分级分派**：
   - 使用 `scripts/plan9_verify_entries.py --rounds-adaptive` 在目标机同进程测多尺寸梯度（`16B`～`256KB`）+ 退化分布 + 端到端基准；
   - 按实测收益生成**编译期 build tag + 运行时 HWCAP/长度阈值直接调用分派**（禁止热路径函数变量钩子），确保无 SVE 机器平滑回退 NEON/Go、极小输入无 ABI0 倒挂；端到端无收益则保留纯 Go。
   - 用 `state_manager.py entry` 登记该入口选型结果。

---

### Phase 5：双架构回归与一键交付

编译排错详见 [sourcecode-build-verify/SKILL.md](sourcecode-build-verify/SKILL.md)，报告与补丁导出详见 [migration-summary/SKILL.md](migration-summary/SKILL.md)：

1. 执行全仓库双架构回归：`GOOS=linux GOARCH=arm64 go build/vet/test`（默认 + `noasmtest`）与 `GOOS=linux GOARCH=amd64 go build/vet ./...`。
2. 调用 `state_manager.py render` 生成 `$WORK_DIR/reports/migration_summary_report.md`。
3. 校验 `SOURCE_ROOT` 未被修改后，用 `migration_workspace.py patch` 导出 `$WORK_DIR/reports/migration.patch`（排除二进制文件），并向用户输出结构化摘要与“必须执行 / 建议关注”清单。

---

## 子 Skill 与核心脚本导航

| 模块 | 路径 | 职责 |
| :--- | :--- | :--- |
| 预检脚本 | `scripts/preflight_scan.py` | Phase 1 秒级只读环境/项目画像与三轨分流 |
| C→Plan9 转译器 | `scripts/c2plan9.py` | Clang-only C Intrinsics → Go 1.16+ Plan 9 `.s`（WORD + 硬安全门禁） |
| 通用偏移探针 | `scripts/go_layout_probe.py` | `reflect.TypeOf` 实时探测任意 Go struct 偏移与 GC 指针标记 |
| CPG 体检摘要 | `scripts/plan9-cfg/{prepare,run,brief}.py` | 离线 Go 1.23+ 提取器与紧凑 `Function Brief` |
| ISA 语料速查 | `scripts/isa_lookup.py` | 按需查询 393 条 Plan 9 `amd64→arm64` 语义映射 CSV |
| 验证与基准器 | `scripts/plan9_tests.py`, `scripts/plan9_verify_entries.py` | 差分/保护页模板渲染与同进程 ABBA 自适应择优 |
| 状态与交付 | `scripts/state_manager.py`, `scripts/migration_workspace.py` | 单一真相源状态管理、报告一键渲染、只读源码校验与补丁导出 |
| 阶段子 Skill | `environment-prepare/`, `dependency-analysis/`, `source-migration-scan/`, `sourcecode-build-verify/`, `migration-summary/` | 各阶段细则、错误速查表与参考文档 |

---

## 跨助手工具映射约定

正文中的「向用户提问」必须落到具体编程助手的结构化阻塞提问工具（如 Claude Code `AskUserQuestion`、OpenCode `question`、Antigravity `ask_question`），不得用纯文本回复代替确认闸门。
