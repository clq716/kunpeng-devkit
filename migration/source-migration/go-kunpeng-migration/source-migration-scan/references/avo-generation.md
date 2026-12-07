# avo 生成链迁移参考（avo 来源的 Plan 9 内核）

> 适用范围：`preflight.json` 含 `generators.avo` 非空，或阶段 3 选定 `generator_route == avo` 时按需读取。
> Sonic Native 见 [native-loader-migration.md](native-loader-migration.md)；Skill 内置算子路线见 [plan9-operator-workflow.md](../../references/plan9-operator-workflow.md)。

## 1. 来源分类与路径边界

- 选定 `generator_route=avo`（`track=generator`）时，标有 `generated_by == avo` 的文件用 `avo` 重新生成，不手改产物；同仓其余手写 `.s` 仍走 `asm2arm_build.py --mode SL` 流程。
- 选定 `generator_route=skill-builtin`（`track=perf-kernel`）时，所有可迁移 `.s` 都走内置 `plan9-cfg` 获取 C 与 `asm2arm_build.py --mode SL` 流程，
  新增独立的 `*_arm64.s` 并保持原 `*_amd64.s` 不动；严禁改跑 `avo`，也不得因目标仓库 `AGENTS.md` 的提示私自切换路径。

## 2. 阶段 2 与阶段 3：静态识别与强制确认

`preflight_scan.py` 按 Go import 扫描项目里的 `avo` 生成器（含自定义 fork 的 `replace` 与 `arm64` 生成代码），把对应 `.s` 标为 `generated_by: "avo"`。
存在可迁移 `.s` 且含 `avo` 生成源时，`preflight.json` 的 `confirmation_blockers` 会记入 `generator_route_choice`，并在 `stage_2_pending_items.md` 生成 `dep_generator_route`。

阶段 3 必须通过阻塞提问工具请用户二选一（严禁提供纯 Go 回退选项），再用 `confirm` 把 `generator_route` 写入状态：
- 选项目 `avo` 工具链：`state_manager.py confirm --work-dir "$WORK_DIR" --preflight "$PF" --track generator --decision generator_route=avo`
- 选 Skill 内置能力：`state_manager.py confirm --work-dir "$WORK_DIR" --preflight "$PF" --track perf-kernel --decision generator_route=skill-builtin`

正例（Good）：检测到 `avo` 生成器后阻塞提问二选一，并将 `generator_route` 写入 `--decision`。
反例（Bad）：未问用户直接锁 `perf-kernel`，却在阶段 4 擅自改跑 `avo`；或省略 `--decision` 强行自动 `confirm`。

## 3. 阶段 4：`generator_route=avo` 路线执行

仅当阶段 3 选定 `generator_route=avo` 时执行：

1. arm64 生成能力核实：核查生成器依赖模块（如 `go.mod` 中的 `avo` fork 或 arm64 lowering 参数）及可构建标志，写入验证日志。
2. 再生成：以 `avo` 源文件为输入运行生成器，产出独立 `*_arm64.s` 与对应 Go 声明，头部补全 Go 1.16+ 双构建标签（`//go:build arm64 && !noasm` + `// +build arm64,!noasm`）并保持原 `amd64` 文件不变。
3. 集成与登记：通过 `go_verify_gate.py pkg --stage full` 验证 `.abi0` 与双标签后，调用 `state_manager.py entry --route avo ... --gate-receipt ...` 登记。
4. 生成失败切换：若该 `avo` 不支持 arm64 或生成失败，先向用户说明并确认改用 Skill 内置能力，再执行
   `decision --id generator_route --choice skill-builtin` 与 `set-track --track perf-kernel`，随后转入阶段 4 的 `asm2arm_build.py --mode SL` 流程，严禁回退纯 Go。

## 4. 阶段 4 验证与阶段 5 验收

- 阶段 4：对 `avo` 产物与同仓其余 `*_arm64.s` 一并做差分比对和 ABBA 测速（`plan9_verify_entries.py` 支持 `migration: "avo"`）。
- 阶段 5：双架构回归（`go_verify_gate.py repo`）通过后用 `state_manager.py gate` 校核：选定 `avo` 时，仅对 `generated_by == avo` 的目标免检 `asm2arm_generated`，同仓其余 `> 60` 行手写 `.s` 仍必须走 `asm2arm_tool --mode SL`。
