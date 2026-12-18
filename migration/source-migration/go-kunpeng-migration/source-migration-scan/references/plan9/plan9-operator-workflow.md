# Plan 9 汇编迁移工作流（三库驱动 + `c2plan9.py`）

`avo` 路线见 [avo-generation.md](../avo-generation.md)；Sonic Native 专有链见 [native-loader-migration.md](../native-loader-migration.md)；实现计划与生成记录见 [plan9-plan-records.md](plan9-plan-records.md)；报错处理见 [plan9-failure-handling.md](plan9-failure-handling.md)。

## 0. 基本约束

强制 ARM64 汇编、按包串行、单档位直出与验证次数见主 `SKILL.md` 基本原则 3、5、7。

## 1. 提取 CPG 与函数摘要

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO" --tag "$TARGET_SLUG"
python3 -B "$S/plan9-cfg/brief.py" --cpg "$WORK_DIR/cpg/$TARGET_SLUG/cpg.json" \
  --project-root "$PROJECT_ROOT" --output-json "$WORK_DIR/reports/${TARGET_SLUG}_briefs.json" \
  --analysis-dir "$WORK_DIR/analysis/$TARGET_SLUG" \
  --output-md "$WORK_DIR/reports/${TARGET_SLUG}_briefs.md"
```

先读 `*_briefs.md`，禁止让模型直接分析 amd64 汇编。`safe`、`unsafe`、`overrun` 变体不合并。

- `Go References`、`Caller`、`Dispatch`：续写、互补分支、调用方基线与分发变量按角色列出。`Entry baseline` 为空时括号内是原因；它只是差分对照，不是 ARM64 交付物。
- 按 `analysis/<slug>/index.json` 的 `directory` 查 `matches.json`，核对 `bindings`，保留 `residuals.json` 的计算。
- `Key regions`：循环的入口、出口条件、循环携带值与写入点，ABI 返回槽写入与状态写入分开统计。
- `full` 内核可直接编译，`partial` 只说明局部兼容，`manual_candidates` 和 `insufficient` 须补证，`incompatible` 不得使用。名称、ISA 与指令特征只用于召回。
- `Migration Route` 与 `C seed` 分别是实施路线和编写 C 的参考；路线、参考、绑定、候选展示、无调用方入口和补证的读法见 [plan9-brief-routes.md](plan9-brief-routes.md)。

## 2. 实现计划与编译

1. 所有 ARM64 入口都写入 `$WORK_DIR/build/csrc/<包>/plan.json`，列明源函数、区域实现来源及证据指令。
2. 依次执行 `plan9_plan.py validate`、`materialize` 和 `c2plan9.py --batch`，命令见 [生成记录](plan9-plan-records.md)。校验失败按入口和区域修正计划。
3. `<= 45` 行无循环短叶可参照 `atoms/abi-patterns/` 写出，或用 `c2plan9.py` 标量编译并同样传 `--build-record`。

| 内核类型 | `-march` 选型 | 说明 |
| :--- | :--- | :--- |
| 标准核 / 骨架 / 向量循环 | 首选算子 `default_tier`（如 `armv8-a+simd` / `armv8-a+crc+crypto` / `armv8-a+simd+dotprod`） | 无需多档枚举试错 |
| SVE VLA 内核 | `-march armv8-a+sve` | C 代码编写 `svwhilelt` VLA 循环，编译器按谓词推进向量长度 |
| 串行位流状态机 | `armv8-a`（标量）或 `armv8-a+simd` | 禁用 SVE，热字段驻留局部标量与 64-bit 位缓冲 |

- 宿主结构体偏移先跑 `go_layout_probe.py inspect`，布局头放在 `$WORK_DIR/build/layout` 并写入计划的 `include_dirs`，归档时一并导出。
- `c2plan9.py` 自动传入 `-I $SKILL_DIR/assets/plan9-arm64/atoms/primitives`，用标准 Clang 把 freestanding C 编成 Go 1.16+ 双标签 Plan 9 `WORD` 汇编并调 `go tool asm` 校验。严禁手改机器码或栈元数据。
- 按需在 Go 侧补充 `*_arm64.go` 声明与 `//go:build` + `// +build` 互斥标签（`!noasmtest` 等）。入口签名与源函数不同时，计划里写明 `wrapper`。

## 3. 单包快速校验与登记

1. 单包快速校验（默认 `--stage quick`：检查 `arm64`/`amd64` 编译、`-short` 单测、双标签与 `.abi0` 导出符号）：
   ```bash
   PKG_RECEIPT="$WORK_DIR/build/verify/${TEST_NAME}_pkg.json"
   python3 -B "$S/go_verify_gate.py" pkg \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
     --stage quick --asm-file "$PKG_REL/${SYMBOL}_arm64.s" --expect-symbol "$SYMBOL" --go "$PROJECT_GO" \
     --build-record "$WORK_DIR/reports/plan9/$PKG_REL/${SYMBOL}_arm64.build.json" \
     --out "$PKG_RECEIPT" \
     --diff-manifest "$WORK_DIR/build/verify/${TEST_NAME}_diff_manifest.json"
   ```
   差分驱动用 `go_verify_gate.py render-diff --entry <符号>` 生成，调用候选入口前执行 `hitCount(t, hits, "<符号>")`，运行时设置 `KP_DIFF_MANIFEST`；每个 `--expect-symbol` 至少命中一次才通过。缺微基准或保护页测试时按需运行 `render-bench` / `render-guard`。
2. 语义与质量差分（候选构建与 `-tags noasmtest` 基线构建的退出码都必须为 0，指标不得超出容忍度；只有仍要求逐字节一致的入口才加 `--require-identical`）：
   ```bash
   python3 -B "$S/go_dual_build_diff.py" \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --go "$PROJECT_GO" \
     --cmd "go test ./$PKG_REL -run '<覆盖该入口的测试>' -count=1 -v" \
     --metric "size=<输出中压缩后字节数的正则>" --max-regression-pct 0.5
   ```
   回执默认写 `$WORK_DIR/reports/dual_build_diff.json`，退出码 2 表示未通过。
3. 按 [登记命令](plan9-plan-records.md) 逐入口登记并提交工作副本。必须提供生成器溯源、`--operator-id`（无匹配填 `none`）、`--abi0-verified`、`--dual-tags-ok`。`fixes` 为空时须加 `--fix-note`。按源符号登记还须传 `--source-symbol`、同一份 `--build-record` 和 `--gate-receipt "$PKG_RECEIPT"`。阶段 5 复核。
   工具能力边界：`c2plan9.py` 的 Go 包装层最多直接返回 2 个 GPR 或 2 个 FPR 标量，slice 返回要改成双字段 C struct 或 out-pointer；`go_layout_probe.py inspect --types` 只接受能用 `T{}` 实例化的类型，命名标量类型必须从 `--types` 去掉。
