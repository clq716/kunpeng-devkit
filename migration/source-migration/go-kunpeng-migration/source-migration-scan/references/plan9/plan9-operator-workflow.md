# Plan 9 汇编迁移工作流

[avo](../avo-generation.md)、[Sonic Native](../native-loader-migration.md)、[差分清单与故障处理](plan9-failure-handling.md)。

须遵守主 Skill 原则 3、5、7。

常规迁移用[单包交付命令](plan9-deliver.md)，它按下面的顺序执行全部步骤。只在诊断单个步骤、签名生成不了差分矩阵或核对质量指标时按本文手工执行，之后仍可继续用该命令。

## 1. 提取 CPG 与函数摘要

按[构建条件](plan9-layout-inputs.md)恢复 `ASM_CONTEXT`。用阶段 3 确认的 `asm_judgment_context.go_bin` 构建一次提取器。

```bash
S="$SKILL_DIR/scripts"
BUILD_GO="$(cd "$S" && python3 -B -c '
import sys
from script_common import confirmed_build_go
print(confirmed_build_go(sys.argv[1]) or "")
' "$WORK_DIR")" || exit 1
test -x "$BUILD_GO" || exit 1
python3 -B "$S/plan9-analysis/plan9_analyzer.py" prepare --build-go "$BUILD_GO" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" || exit 1
EXTRACTOR="$WORK_DIR/build/plan9-cfg/plan9-cfg"
```

每包独立设置 `TARGET_SLUG`。`PACKAGE` 为项目相对目录，根包用 `.`。失败停本包，禁用旧结果。

```bash
python3 -B "$S/plan9-analysis/plan9_analyzer.py" analyze \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --project-go "$PROJECT_GO" \
  --package-dir "$PACKAGE" --tag "$TARGET_SLUG" --extractor "$EXTRACTOR" \
  "${ASM_CONTEXT[@]}" --save-cpg || exit 1
python3 -B "$SKILL_DIR/scripts/plan9_match.py" --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" --analysis-dir "analysis/$TARGET_SLUG" || exit 1
```

读 `matching/<tag>/migration-briefs.md`。按需[查图与布局](plan9-layout-inputs.md)。跨包筛查源端缺口时去掉 `--package-dir`、`--tag` 与 `--save-cpg`，加 `--exclude-preflight "$WORK_DIR/reports/preflight.json" --summary-only`，它跳过 Sonic Native 的 `.s`；结果不代替按包分析。

禁止让模型直接分析 amd64 汇编。`safe`、`unsafe`、`overrun` 变体不合并。

- `Go References`、`Caller`、`Dispatch` 区分续写、互补分支、调用方基线和分发变量。`Entry baseline` 仅供差分，缺失原因见括号。
- 按[两份索引](plan9-plan-records.md)对照事实与绑定，必须保留 `residuals.json` 中的剩余计算。
- `Key regions` 列出循环入口、退出条件、携带值和写入点。区分 ABI 返回槽与状态写入。
- `full` 直出层内核可直接编译，`partial` 只说明局部兼容，`manual_candidates` 和 `insufficient` 须补证，`incompatible` 不得使用。`References` 行的参考层只作阅读材料。
- [摘要读法](plan9-brief-routes.md)涵盖路线、C 参考、绑定和补证；通道与降级见[三通道](plan9-channels.md)。
- [整函数与逐位差分](whole-kernel-shapes.md)、[双切片读写顺序](plan9-fp-pair.md)、[标量广播适配](plan9-fp-map.md)。定宽与掩码见[调用方验收](plan9-fixed-width-calls.md)，窄返回见 [ABI0 第 7 节](go-runtime-abi.md)。

## 2. 实现计划与编译

1. 摘要有 `Trial run` 行先[试跑库内核](plan9-adopt.md)，认定的入口直接到第 3 步。其余先[核对目标声明、TEXT 与负向构建](plan9-suggest.md)（`target_review`）。全部入口须写入 `$WORK_DIR/build/csrc/<包>/plan.json`，注明源函数、各区域实现来源与证据指令。
2. 通道 C 入口先还原并验证标量 C，见[标量验证](plan9-scalar.md)。
3. `plan9_plan.py materialize` 先完整校验。失败或有 `pending` 须停下按入口、区域补证，成功后才执行 `c2plan9.py --batch`。仅诊断用 `validate`。
4. 短标量叶函数走 C 批次。[外跳](plan9-external-jumps.md)须先验证转发条件。

| 内核类型 | `-march` 选型 | 说明 |
| :--- | :--- | :--- |
| 标准核 / 骨架 / 向量循环 | 首选算子 `default_tier` | 无需多档枚举试错 |
| SVE VLA 内核 | `-march armv8-a+sve` | C 代码编写 `svwhilelt` VLA 循环，编译器按谓词推进向量长度 |
| 串行位流状态机 | `armv8-a`（标量）或 `armv8-a+simd` | 禁用 SVE，热字段驻留局部标量与 64-bit 位缓冲 |

- 宿主结构体偏移先跑 `go_layout_probe.py inspect`，布局头放在 `$WORK_DIR/build/layout` 并写入计划的 `include_dirs`，归档时一并导出。
- `c2plan9.py` 自动传入 `-I $SKILL_DIR/assets/plan9-arm64/atoms/primitives`，用标准 Clang 把 freestanding C 编成 Go 1.16+ 双标签 Plan 9 `WORD` 汇编并调 `go tool asm` 校验。严禁手改机器码或栈元数据。
- 按需补充 `*_arm64.go` 声明与 `//go:build` + `// +build` 互斥标签（`!noasmtest` 等）。入口签名与源函数不同时，计划里写明 `wrapper`。

## 3. 单包快速校验与登记

1. 默认 `--stage quick` 检查 `arm64`/`amd64` 编译、`-short` 单测、双标签与 `.abi0` 导出符号。
   ```bash
   PKG_RECEIPT="$WORK_DIR/build/verify/${TEST_NAME}_pkg.json"
   python3 -B "$S/go_verify_gate.py" pkg \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
     --stage quick --asm-file "$PKG_REL/${SYMBOL}_arm64.s" --expect-symbol "$SYMBOL" --go "$PROJECT_GO" \
     --build-record "$WORK_DIR/reports/plan9/$PKG_REL/${SYMBOL}_arm64.build.json" \
     --out "$PKG_RECEIPT" \
     --diff-manifest "$WORK_DIR/build/verify/${TEST_NAME}_diff_manifest.json"
   ```
   差分先用[差分预言机](plan9-diff-oracle.md)的矩阵，签名生成不了时才手写驱动与计数（`KP_DIFF_MANIFEST`），见[失败处理](plan9-failure-handling.md)；`render-bench`、`render-guard` 按需。
2. 语义与质量差分。候选与基线（`--baseline-tree "$SOURCE_ROOT"` 或 `--baseline-tags noasmtest`）须退出 0、指标不超差；逐字节一致加 `--require-identical`。
   ```bash
   python3 -B "$S/go_dual_build_diff.py" --project-root "$PROJECT_ROOT" --baseline-tree "$SOURCE_ROOT" \
     --work-dir "$WORK_DIR" --go "$PROJECT_GO" --cmd "go test ./$PKG_REL -run '<测试>' -count=1 -v" \
     --metric "size=<正则>" --max-regression-pct 0.5
   ```
   回执写 `$WORK_DIR/reports/dual_build_diff.json`，退出码 2 为未通过。
3. 按[登记命令](plan9-plan-records.md)逐入口登记并提交工作副本。必须提供生成器溯源、`--operator-id`（无匹配填 `none`）、`--abi0-verified`、`--dual-tags-ok`。`fixes` 为空时须加 `--fix-note`。
   按源符号登记还须传 `--source-symbol`、同一份 `--build-record` 和 `--gate-receipt "$PKG_RECEIPT"`。阶段 5 复核。
   `c2plan9.py` 的[双返回](plan9-pair-results.md)须验证 C 布局，禁止用两个字段代替 slice。`go_layout_probe.py inspect --types` 只接受能用 `T{}` 实例化的类型，须排除命名标量。
