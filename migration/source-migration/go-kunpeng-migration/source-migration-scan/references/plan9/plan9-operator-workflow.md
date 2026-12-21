# Plan 9 汇编迁移工作流

[avo](../avo-generation.md)、[Sonic Native](../native-loader-migration.md)、[差分清单与故障处理](plan9-failure-handling.md)。

ARM64 汇编、逐包串行、单档直出和验证次数须遵守 `SKILL.md` 原则 3、5、7。

## 1. 提取 CPG 与函数摘要

从阶段 1 已确认的 `asm_judgment_context` 恢复 `ASM_CONTEXT`。项目 Go ≥ 1.23 时优先给 prepare 传 `--build-go "$PROJECT_GO"` 匹配完整版本，否则可用宿主提取器。实验标签无法核实时须补齐工具链重扫并确认。严禁改报告或升级掩盖错误。

```bash
S="$SKILL_DIR/scripts"
python3 -B "$PLAN9_ANALYZER/plan9_analyzer.py" prepare --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$PLAN9_ANALYZER/plan9_analyzer.py" for-plan \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --package-dir "$PACKAGE" --project-go "$PROJECT_GO" "${ASM_CONTEXT[@]}" --tag "$TARGET_SLUG"
```

`PACKAGE` 为项目相对包目录，根包用 `.`。按包设标签，自动选择两端汇编。[显式输入、共享文件与布局](plan9-layout-inputs.md)。读 `analysis/<slug>/briefs.md` 及明细。失败停本包，禁用旧结果。`for-plan` 复用 `prepare` 缓存的提取器，无需再传 `--extractor`。完整 CFG 改用显式输入跑 `plan9_analyzer.py analyze --amd64 <文件> --save-cpg`，再由 `render-cfg` 渲染。

多区域回查用 `plan9_analyzer.py query --cpg <图> --function <ID>`，重复传 `--region`。

禁止让模型直接分析 amd64 汇编。`safe`、`unsafe`、`overrun` 变体不合并。

- `Go References`、`Caller`、`Dispatch` 区分续写、互补分支、调用方基线和分发变量。`Entry baseline` 仅供差分，缺失原因见括号。
- 按 `analysis/<slug>/index.json` 的 `directory` 查 `matches.json`，核对 `bindings`，保留 `residuals.json` 的计算。
- `Key regions`：循环的入口、出口条件、循环携带值与写入点，ABI 返回槽写入与状态写入分开统计。
- `full` 内核可直接编译，`partial` 只说明局部兼容，`manual_candidates` 和 `insufficient` 须补证，`incompatible` 不得使用。名称、ISA 与指令特征只用于召回。
- `Migration Route`、`C seed`、绑定、候选、无调用方及补证见[摘要读法](plan9-brief-routes.md)。
- [整函数与逐位差分](whole-kernel-shapes.md)、[双切片读写顺序](plan9-fp-pair.md)、[标量广播适配](plan9-fp-map.md)。定宽与掩码见[调用方验收](plan9-fixed-width-calls.md)，窄返回见 [ABI0 第 7 节](go-runtime-abi.md)。

## 2. 实现计划与编译

1. 先[核对目标声明、TEXT 与负向构建](plan9-suggest.md)（`target_review`）。全部入口须写入 `$WORK_DIR/build/csrc/<包>/plan.json`，注明源函数、各区域实现来源与证据指令。
2. 运行 `plan9_plan.py materialize`，内部先完整校验。失败或有 `pending` 须停止并按入口、区域补证，成功后才执行 `c2plan9.py --batch`。仅诊断可用 `validate`。见[生成记录](plan9-plan-records.md)。
3. 短标量叶函数走 C 批次。[外跳](plan9-external-jumps.md)须先验证转发条件。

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
   用 `render-diff` 或 `render-float-diff` 的 `--entry` 声明符号。每次真实调用前执行 `hitCount(t, hits, "<符号>")`。运行时设置独立的 `KP_DIFF_MANIFEST`，每个 `--expect-symbol` 须命中。按需用 `render-bench`、`render-guard`。
2. 语义与质量差分。候选和 `-tags noasmtest` 基线必须都退出 0，指标不得超差。仅需逐字节一致时加 `--require-identical`。
   ```bash
   python3 -B "$S/go_dual_build_diff.py" \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --go "$PROJECT_GO" \
     --cmd "go test ./$PKG_REL -run '<覆盖该入口的测试>' -count=1 -v" \
     --metric "size=<输出中压缩后字节数的正则>" --max-regression-pct 0.5
   ```
   回执默认写 `$WORK_DIR/reports/dual_build_diff.json`，退出码 2 表示未通过。
3. 按 [登记命令](plan9-plan-records.md) 逐入口登记并提交工作副本。必须提供生成器溯源、`--operator-id`（无匹配填 `none`）、`--abi0-verified`、`--dual-tags-ok`。`fixes` 为空时须加 `--fix-note`。按源符号登记还须传 `--source-symbol`、同一份 `--build-record` 和 `--gate-receipt "$PKG_RECEIPT"`。阶段 5 复核。
   `c2plan9.py` 的[双返回](plan9-pair-results.md)须验证 C 布局，禁止用两个字段代替 slice。`go_layout_probe.py inspect --types` 只接受能用 `T{}` 实例化的类型，须排除命名标量。
