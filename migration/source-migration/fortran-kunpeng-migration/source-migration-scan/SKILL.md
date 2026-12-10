---
name: source-migration-scan
description: 当需要扫描并改写 Fortran 源码中的 Intel 方言、固定格式 72 列截断、Windows 编码换行与 IFPORT 接口、MKL 到 KML 数学库调用、Fortran/C 混编 ABI，以及映射 ifort/ifx 编译选项时使用本 Skill（仅询问某个 Intel Fortran 扩展语法或编译开关在 gfortran 下如何改写也触发）。不适用于主机环境探测与工具安装、全仓回归验收或最终补丁打包交付。
license: MulanPSL-2.0
compatibility: 需要 Python 3.9+、git 及已锁定画像的隔离工作副本；启用编译器语义扫描时需本机已安装 gfortran 或毕昇 flang。
metadata:
  author: Kunpeng DevKit
---

# 阶段 4：源码适配与分模块推进

所有修改在 `PROJECT_ROOT="$WORK_DIR/source"` 内由单 Agent 按模块依赖顺序串行推进，禁止派发子 Agent 并发写同一工作副本。

## 1. Windows 来源编码与换行预处理

仅当阶段 3 决策允许批处理规范化时执行：

```bash
python3 -B "$SKILL_DIR/scripts/encoding_eol_prep.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --apply
```

## 2. 独立 C/C++ 子任务委托、模块拓扑与声明式扫描

1. 运行 `fortran_module_graph.py` 构建自底向上 `.mod` 依赖层与 Fortran/C 接口清单 `reports/abi_contract.json`；若含独立 C/C++ 且阶段 3 确认委托，按 [cpp-delegation.md](references/cpp-delegation.md) 携带 `abi_contract.json` 与 `source.os` 委托同级 `cpp-kunpeng-migration`，主流程不直接修改独立 C/C++ 文件。
2. 运行 `option_map.py` 映射编译选项（Windows 工程可传 `--sln <file>` 或 `--vfproj <file> --config Release --emit-cmake <CMakeLists.txt>` 导出构建骨架），再运行 `fortran_scan.py`（目标机已装编译器时加 `--use-compiler` 联动编译器语义前端；Linux 来源且本机已装 DevKit 时可传 `--devkit-summary` 合并官方扫描摘要），并用 `state_manager.py finding sync` 同步状态：

```bash
python3 -B "$SKILL_DIR/scripts/option_map.py" --target <gfortran|bisheng_flang> --flags "<原编译参数>"
python3 -B "$SKILL_DIR/scripts/fortran_scan.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" [--use-compiler] [--devkit-summary "$WORK_DIR/reports/devkit_summary.json"]
python3 -B "$SKILL_DIR/scripts/fortran_module_graph.py" --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --findings-json "$WORK_DIR/reports/findings.json"
python3 -B "$SKILL_DIR/scripts/state_manager.py" finding --work-dir "$WORK_DIR" sync --findings-json "$WORK_DIR/reports/findings.json"
python3 -B "$SKILL_DIR/scripts/state_manager.py" next-batch --work-dir "$WORK_DIR" --max-parallel 1
```

只读取 `reports/findings_brief.md` 与 `next-batch` 输出的当前层文件，避免整份吞入超大型源码。

## 3. 按问题域改写与回执登记

1. 编译器方言与格式扩展：按 [dialect-and-format.md](references/dialect-and-format.md) 改写 `!DEC$`、72 列截断、逻辑运算符、`STRUCTURE`/`RECORD`、格式读与 `REAL*10`。
2. 编译器隐含语义契约：按 [implicit-semantics.md](references/implicit-semantics.md) 核对 `RECL` 单位、数组拷贝/`POINTER`/`realloc_lhs`、隐式零初始化、`.TRUE.` 存储值与栈堆分配。
3. Windows 平台运行时：按 [windows-to-linux.md](references/windows-to-linux.md) 替换 `IFPORT`/`IFWIN`/`DFLIB`、非标准 `OPEN` 说明符、计时器与路径分隔符；必要时接入 `assets/fortran-arm64/shims/kp_intel_compat.f90`。
4. 数学库与 MPI：按 [mkl-to-kml.md](references/mkl-to-kml.md) 迁移 MKL 与环境变量。
5. 混编 ABI 接缝：按 [fortran-c-abi.md](references/fortran-c-abi.md) 改写为标准 `ISO_C_BINDING` 并与 C/C++ 委托产物对齐。

每修复一处调用 `state_manager.py finding resolve --id <id> --status fixed`，若经用户确认必须使用放宽开关（如 `-fallow-argument-mismatch`、`-std=legacy`），必须同步执行 `state_manager.py waiver add --flag <开关> --reason "<原因>"`。收尾前重跑 `fortran_scan.py` 与 `finding sync`，确保 `build_break` 与未豁免 `silent_wrong` 归零。
