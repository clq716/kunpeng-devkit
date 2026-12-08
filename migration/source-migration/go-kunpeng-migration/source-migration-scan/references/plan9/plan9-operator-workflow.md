# Plan 9 汇编迁移工作流（三库驱动 + `c2plan9.py`）

`avo` 路线见 [avo-generation.md](../avo-generation.md)；Sonic Native 专有链见 [native-loader-migration.md](../native-loader-migration.md)；三库资产结构见 [operator-libraries.md](operator-libraries.md)。

## 0. 基本约束

- 强制 ARM64 汇编：除静态 `hw-probe` 外，所有 `amd64` `.s` 必须交付 `*_arm64.s`，严禁标为 `pure-go-fallback`、`pure-go-verified` 或 `na`。
- 按包串行推进：单 Agent 用 `state_manager.py next-batch --max-parallel 1` 串行认领包（禁派子 Agent）；禁生成 `CONTINUATION_NOTES.md`。
- 单档位直出 + 快速验证：依据算子库先验选定最优单档位直接编译，每包仅跑 1 次 `go_verify_gate.py pkg --stage quick`，阶段 5 统一跑 `repo` 与 1 次 `quick-verify` ABBA。

## 1. 提取 CPG 与三库资产匹配

```bash
S="$SKILL_DIR/scripts"
python3 -B "$S/plan9-cfg/prepare.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR"
python3 -B "$S/plan9-cfg/run.py" --extractor "$WORK_DIR/build/plan9-cfg/plan9-cfg" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --amd64 "$ASM_FILE" --project-go "$PROJECT_GO" --tag "$TARGET_SLUG"
python3 -B "$S/plan9-cfg/brief.py" --cpg "$WORK_DIR/cpg/$TARGET_SLUG/cpg.json" \
  --project-root "$PROJECT_ROOT" --output-json "$WORK_DIR/reports/${TARGET_SLUG}_briefs.json" \
  --output-md "$WORK_DIR/reports/${TARGET_SLUG}_briefs.md"
```

- 只读 `*_briefs.md`（不整份读大 `.s` 或 `cpg.json`）；保留 `safe`/`unsafe`/`overrun` 语义边界不合并。
- 涉及 Go 宿主结构体偏移时先跑 `go_layout_probe.py inspect` 获取真实偏移；命中 `GC SAFETY ALERT` 时将指针写入移回 Go 层。
- 查看 `*_briefs.md` 中的 `Migration Route` 与 `recommended_tiers`：
  - `standard-kernel`：直接使用 `optimizations/kernels/<id>/meta.json` 的 `default_tier` 对应 C 文件；
  - `c2plan9-skeleton`：按 `matched_skeletons` 复用 `optimizations/skeletons/<id>/skeleton.h` 与对应 playbook；
  - `short-scalar-plan9`（`<= 45` 行无循环短叶）：参照 `atoms/abi-patterns/` 写出紧凑 ARM64 Plan 9 `.s` 或用 `c2plan9.py` 标量编译；
  - `go-pure-fallback` / `c2plan9-isa-synthesize`：结合纯 Go 回退、CPG、`atoms/isa-mapping.csv`（用 `isa_lookup.py` 查询）与 `atoms/primitives/`（`mem_ops.h` 处理内存拷贝/清零避免 `BL memcpy`）编写 freestanding C 放入 `$WORK_DIR/build/csrc/`。

## 2. 使用 `c2plan9.py` 编译（标准 Clang）

| 内核类型 | `-march` 与 `--tier` 选型 | 说明 |
| :--- | :--- | :--- |
| 标准核 / 骨架 / 向量循环 | 首选算子 `default_tier`（如 `armv8-a+simd` / `armv8-a+crc+crypto` / `armv8-a+simd+dotprod`） | 无需多档枚举试错 |
| SVE VLA 内核 | `-march armv8-a+sve` | C 代码写 `svwhilelt` VLA 循环，无需定制 LLVM `--vl` |
| 串行位流状态机 | `armv8-a`（标量）或 `armv8-a+simd` | 禁用 SVE，热字段驻留局部标量与 64-bit 位缓冲 |

```bash
python3 -B "$S/c2plan9.py" \
  --input "$C_SRC" \
  --go-sig "$GO_SIG" \
  --march "armv8-a+simd" \
  --output "$PROJECT_ROOT/$PKG_REL/${SYMBOL}_arm64.s" \
  --go "$PROJECT_GO"
```

- `c2plan9.py` 自动传入 `-I $SKILL_DIR/assets/plan9-arm64/atoms/primitives` 并使用系统标准 Clang + ELF64 `.text` 解析生成 Go 1.16+ 双标签 Plan 9 `WORD` 汇编，同时调 `go tool asm` 校验语法。
- 按需在 Go 侧补充 `*_arm64.go` 声明与兼容 Go 1.16+ 的 `//go:build` + `// +build` 互斥标签（`!noasmtest` 等）。

## 3. 单包快速校验与登记

1. 运行单包快速校验（默认 `--stage quick`：检查 `arm64`/`amd64` 编译、`-short` 单测、双标签与 `.abi0` 导出符号）：
   ```bash
   python3 -B "$S/go_verify_gate.py" pkg \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --pkg "$PKG_REL" \
     --stage quick --asm-file "$PKG_REL/${SYMBOL}_arm64.s" --expect-symbol "$SYMBOL" --go "$PROJECT_GO"
   ```
   缺微基准或需补充保护页/差分测试时，按需运行 `go_verify_gate.py render-bench` / `render-guard` / `render-diff`。
2. 校验通过后立即登记入口并提交工作副本 git 检查点（轻量 ABBA 留待阶段 5 统一运行）：
   ```bash
   python3 -B "$S/state_manager.py" entry \
     --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --pkg "$PKG_REL" --symbol "$SYMBOL" --route c2plan9 \
     --c2plan9-generated --operator-id "<matched_operator_or_empty>" \
     --selected-isa "<tier>" --status done \
     --asm-file "$PKG_REL/${SYMBOL}_arm64.s" --abi0-verified --dual-tags-ok
   ```
