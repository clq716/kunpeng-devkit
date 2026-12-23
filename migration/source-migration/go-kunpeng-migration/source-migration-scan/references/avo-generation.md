# avo 生成链迁移参考（avo 来源的 Plan 9 内核）

> 适用范围：`preflight.json` 含 `generators.avo` 非空，或阶段 3 选定 `generator_route == avo` 时按需读取。
> Sonic Native 见 [native-loader-migration.md](native-loader-migration.md)；Skill 内置算子路线见 [plan9-operator-workflow.md](plan9/plan9-operator-workflow.md)。

## 1. 来源分类与路径边界

- 选定 `generator_route=avo`（`track=generator`）时，标有 `generated_by == avo` 的文件用 `avo` 重新生成，不手改产物；同仓其余手写 `.s` 仍走三库算子与 `c2plan9.py` 流程。
- 选定 `generator_route=skill-builtin`（`track=perf-kernel`）时，所有可迁移 `.s` 都走 `scripts/plan9-analysis/plan9_analyzer.py analyze --save-cpg`、`plan9_match.py`、`plan9_plan.py materialize` 与 `c2plan9.py` 流程，
  新增独立的 `*_arm64.s` 并保持原 `*_amd64.s` 不动；严禁改跑 `avo`，也不得因目标仓库 `AGENTS.md` 的提示私自切换路径。

## 2. 阶段 2 与阶段 3：静态识别与强制确认

`preflight_scan.py` 按 Go import 扫描项目里的 `avo` 生成器（含自定义 fork 的 `replace` 与 `arm64` 生成代码），把对应 `.s` 标为 `generated_by: "avo"`。
存在可迁移 `.s` 且含 `avo` 生成源时，`preflight.json` 的 `confirmation_blockers` 会记入 `generator_route_choice`，并在 `stage_2_pending_items.md` 生成 `dep_generator_route`。

ARM64 能力只认真实证据：生成器已产出 ARM64 代码，或 `go:generate` 明确产出 arm64，才记 `has_arm64_capability: true`；自定义 fork 没有这类证据时记 `fork_arm64_unverified: true` 并按 `perf-kernel` 推荐。官方 `avo` 默认走 `skill-builtin`（Plan 9 路线），只有项目自带且有真实 ARM64 代码生成证据的 fork（或用户显式指定）才走 `avo`。`dep_generator_route` 的选项按实际检测到的生成器组装：只有 `avo` 时给 `skill-builtin`（推荐）与 `avo`；只有 Sonic Native 时给 `sonic-native`（推荐）与 `skip_sonic_native`，不含会丢目标的 `skill-builtin`；两者并存时 `skill-builtin` 只作用于 `avo` 产物，绝不读取 Sonic Native `.s`。

阶段 3 必须通过阻塞提问工具请用户二选一（严禁提供纯 Go 回退选项），再用 `confirm` 把 `generator_route` 写入状态：
- 选项目 `avo` 工具链：`state_manager.py confirm --work-dir "$WORK_DIR" --preflight "$PF" --track generator --decision generator_route=avo`
- 选 Skill 内置能力：`state_manager.py confirm --work-dir "$WORK_DIR" --preflight "$PF" --track perf-kernel --decision generator_route=skill-builtin`

正例（Good）：检测到 `avo` 生成器后阻塞提问二选一，并将 `generator_route` 写入 `--decision`。
反例（Bad）：未问用户直接锁 `perf-kernel`，却在阶段 4 擅自改跑 `avo`；或省略 `--decision` 强行自动 `confirm`。

## 3. 阶段 4：`generator_route=avo` 路线执行

仅当阶段 3 选定 `generator_route=avo` 时执行：

1. arm64 生成能力核实：核查生成器依赖模块（如 `go.mod` 中的 `avo` fork 或 arm64 lowering 参数）及可构建标志，写入验证日志。
2. 再生成：以 `avo` 源文件为输入运行生成器，产出独立 `*_arm64.s` 与对应 Go 声明，头部补全 Go 1.16+ 双构建标签（`//go:build arm64 && !noasm` + `// +build arm64,!noasm`）并保持原 `amd64` 文件不变。
3. 集成与登记：通过 `go_verify_gate.py pkg --stage quick` 验证 `.abi0` 与双标签后，调用 `state_manager.py entry --route avo ...` 登记。
4. 生成失败切换：若该 `avo` 不支持 arm64 或生成失败，先向用户说明并确认改用 Skill 内置能力，再执行
   `decision --id generator_route --choice skill-builtin` 与 `set-track --track perf-kernel`，随后转入阶段 4 的三库算子与 `c2plan9.py` 流程，严禁回退纯 Go。

## 4. 阶段 5 回归与验收

- 阶段 5：双架构全仓回归（`go_verify_gate.py repo`）与轻量 ABBA（`plan9_verify_entries.py quick-verify` 支持 `migration: "avo"`）通过后，用 `state_manager.py gate` 校核；同仓其余手写 `.s` 仍走三库算子与 `c2plan9.py`。
