---
name: sourcecode-build-verify
description: 当需要在鲲鹏 openEuler 上对迁移后的 Fortran 工程执行干净构建、运行单元测试、校验 ELF aarch64 产物与编译参数审计、执行数值容差回归比对，或排查编译链接与浮点数值偏差时使用本 Skill（仅询问为什么迁移后 Fortran 单测报错或结果对不上也触发）。不适用于前置工具安装或最终报告补丁打包。
license: MulanPSL-2.0
compatibility: 需要 Linux/arm64（鲲鹏）目标环境、Python 3.9+、gfortran 或毕昇 flang 及项目对应构建工具。
metadata:
  author: Kunpeng DevKit
---

# 阶段 5：全仓构建、测试与数值回归验收

本阶段按阶段 3 锁定的 `verify.level`（`L1_build`、`L2_test`、`L3_numeric`）执行回执签发与门禁校验。

## 1. 全仓构建与架构/开关审计（L1 必需）

```bash
python3 -B "$SKILL_DIR/scripts/build_receipt.py" build \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --cmd "<干净构建命令>" --require-arm64 --strict-fp
```

脚本自动检查构建返回码、编译参数是否夹带未登记 `waiver`（如 `-fallow-argument-mismatch`、`-std=legacy`、`-ffast-math`），并校验生成产物为 `aarch64` ELF。

## 2. 单元测试与数值回归（按锁定等级执行）

```bash
# L2 / L3：运行测试套件签发 test_receipt.json
python3 -B "$SKILL_DIR/scripts/build_receipt.py" test \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --cmd "<测试命令>"

# L3：对比输出与参考基线签发 numeric_receipt.json（可用 --ignore-pattern 排除耗时与时间戳行）
python3 -B "$SKILL_DIR/scripts/numeric_compare.py" \
  --reference "<参考输出路径>" --actual "<目标输出路径>" \
  --work-dir "$WORK_DIR" --rtol 1e-10 --atol 1e-12 \
  [--ignore-pattern "Elapsed|Time|Date"] [--section-start "<起始正则>"]

# 数值偏差诊断：编译告警审计与零初始化灵敏度对拍
python3 -B "$SKILL_DIR/scripts/build_receipt.py" diag --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --cmd "<含 -Wuninitialized -Warray-temporaries 的构建命令>"
python3 -B "$SKILL_DIR/scripts/build_receipt.py" init-diff --work-dir "$WORK_DIR" --zero-output "<零初始化输出>" --snan-output "<SNaN 初始化输出>"
```

## 3. 报错速查、数值排查与门禁放行

- 编译或链接报错：查 [build-error-quickfix.md](references/build-error-quickfix.md) 并用 `state_manager.py fix` 记录；同一 `summary` 累计 3 条或总修复超过 20 条时停止自动重试并请求用户介入。
- 数值超出容差：按 [numeric-triage-protocol.md](../references/numeric-triage-protocol.md) 逐层排查，必要时按 [precision-analyzer.md](references/precision-analyzer.md) 接入鲲鹏精度分析工具。
- 门禁放行：
  ```bash
  python3 -B "$SKILL_DIR/scripts/state_manager.py" gate \
    --work-dir "$WORK_DIR" --project-root "$PROJECT_ROOT" --source-root "$SOURCE_ROOT"
  ```
