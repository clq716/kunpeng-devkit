# Plan 9 汇编迁移工作流（三库驱动 + `c2plan9.py`）

`avo` 路线见 [avo-generation.md](../avo-generation.md)；Sonic Native 专有链见 [native-loader-migration.md](../native-loader-migration.md)；三库资产结构见 [operator-libraries.md](operator-libraries.md)。

## 0. 基本约束

强制 ARM64 汇编、按包串行、单档位直出与验证次数这三条硬约束见主 `SKILL.md` 基本原则 3、5、7，本页不重复。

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
| SVE VLA 内核 | `-march armv8-a+sve` | C 代码编写 `svwhilelt` VLA 循环，编译器按谓词推进向量长度 |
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
2. 语义与质量差分（验收判据）：改造后的内核允许与纯 Go 输出不同，必须用双构建差分证明两侧都正确、且候选在该入口的质量指标上不劣于基线：
   ```bash
   python3 -B "$S/go_dual_build_diff.py" \
     --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --go "$PROJECT_GO" \
     --cmd "go test ./$PKG_REL -run '<覆盖该入口的测试>' -count=1 -v" \
     --metric "size=<输出中压缩后字节数的正则>" --max-regression-pct 0.5
   ```
   候选构建与 `-tags noasmtest` 基线构建的退出码都必须为 0（round-trip 等功能正确），指标不得超出容忍度；只有仍要求逐字节一致的入口才加 `--require-identical`。回执默认写 `$WORK_DIR/reports/dual_build_diff.json`，退出码 2 表示未通过。
3. 校验通过后立即登记入口并提交工作副本 git 检查点（轻量 ABBA 留待阶段 5 统一运行）：
   ```bash
   python3 -B "$S/state_manager.py" entry \
     --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" \
     --pkg "$PKG_REL" --symbol "$SYMBOL" --route c2plan9 \
     --c2plan9-generated --operator-id "<matched_operator 或 none>" \
     --selected-isa "<tier>" --status done \
     --asm-file "$PKG_REL/${SYMBOL}_arm64.s" --abi0-verified --dual-tags-ok \
     --fix-note "<fixes 为空时说明为何无需修复>"
   ```
   登记必须带生成器溯源（`--c2plan9-generated` / `--asm2arm-generated`，或由 `--asm-file` 头部识别）、`--operator-id`（briefs 未匹配任何算子时填 `none`）、`--abi0-verified`、`--dual-tags-ok`；`fixes` 为空时还要 `--fix-note`。缺项时 `entry` 直接报错，阶段 5 门禁会复核同一组字段。
   工具能力边界：`c2plan9.py` 的 Go 包装层最多直接返回 2 个 GPR 标量（或 2 个 FPR 标量），slice 返回要改成双字段 C struct 或 out-pointer；`go_layout_probe.py inspect --types` 只接受能用 `T{}` 实例化的类型（结构体），命名标量类型（如 `type token uint32`）会生成非法代码，必须从 `--types` 去掉。
