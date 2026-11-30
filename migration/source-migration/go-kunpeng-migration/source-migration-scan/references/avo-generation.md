# avo 生成链迁移参考（avo 来源的 Plan9 内核）

> 适用范围：存在 Go 程序生成 Plan 9 汇编（avo）的源文件时按需读取。
> Sonic Native 见 [native-loader-migration.md](native-loader-migration.md)；手写 Plan 9 走 [plan9-operator-workflow.md](../../references/plan9-operator-workflow.md)。

## 1. 来源分类（与所有生成器产物统一）

- 生成器产物按生成链分类，不按文件后缀：avo 产物即使也是 `.s`，也不按手写 Plan9 处理。选了 avo 生成路线的内核不进入 CPG/算子匹配流程；其余手写 Plan9 内核仍走算子路线。
- avo 产物的可读性不构成手改许可：任何修改都回到 avo 源文件，修改后重新生成。

## 2. Phase 1 & 2：静态识别与确认（不预读、不验证）

仅做静态登记，不绑定具体仓库路径。`preflight_scan.py` 按形态识别 avo 生成器（如 `_generate/` 目录、`//go:build ignore` 生成器源文件或 `go.mod` 中含 Plan 9 生成器依赖），登记生成器位置、产物清单及是否含 arm64 关键词，不在本阶段读取实现或试编译。

存在 avo 生成源时，在 Phase 2 请用户确认：「这些 avo 源文件能否用于生成 arm64 汇编？」并按结果选路：

- 可生成时选路：
  1. avo 生成路线（`generator` 轨）：用 avo 源文件重新生成 arm64 汇编；这些内核不进入 Phase 4 算子优化流程，后续可按需二轮优化。
  2. 算子匹配路线（`perf-kernel` 轨）：基于 amd64 汇编产物进入 Phase 4 CPG 与 `c2plan9` 流程。
- 不可生成或不确定：直接进入 Phase 4 的 Plan 9 `*_arm64.s` 流程，不手写产物冒充生成，也不回退纯 Go。

确认结果通过 `state_manager.py confirm` 写入 `migration_state.json`。

## 3. Phase 3 & 4：avo 生成路线的执行

仅当 Phase 2 选定 avo 生成路线时执行：

1. arm64 分支核实：获取或复用 avo arm64 生成分支（项目自带分支优先；外部 fork 地址与 commit 记入验证日志）。此时才允许构建生成准备。
2. 再生成：以 avo 源文件为输入运行生成器，产出 `*_arm64.s` 与对应 stub，保持构建标签（如 `arm64 && !go1.27`）与 amd64 原实现完整保留。
3. 集成：按项目原有方式接入声明、分派与负向回退标签，并将完整生成命令写入 `state_manager.py entry` 备注。
4. 生成链不可用：arm64 分支缺失或生成失败时，不手写产物冒充生成，直接转入 Phase 4 Plan 9 算子流程产出并验证 `*_arm64.s`。

## 4. Phase 5：验证与总结

- 对 avo 产物做黑盒验证：双架构构建、全量测试、与 amd64 行为的差分比对和边界输入；不直接修补生成物，问题回到 avo 源文件修改并重新生成。
- 最终报告通过 `state_manager.py gate` 汇总每个目标所选路线、生成命令及实测结果。
