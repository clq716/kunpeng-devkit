---
name: dependency-analysis
description: 当需要在修改 Fortran 代码前静态盘点源码格式（固定或自由格式）、编码与换行、构建系统、MKL/MPI/HDF5/NetCDF 依赖风险、以及测试与参考输出基线时使用本 Skill（仅询问项目依赖哪些库或能否在鲲鹏编译也触发）。不适用于修改源码、执行编译或导出补丁。
license: MulanPSL-2.0
compatibility: 需要 Python 3.9+ 与可读的本地 Fortran 工作副本。
metadata:
  author: Kunpeng DevKit
---

# 阶段 2：依赖分析与静态画像

复用阶段 1 产出的 `$WORK_DIR/reports/preflight.json`，本阶段严格只读，不试编译、不转码、不修改任何项目文件。

## 执行命令

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event start
python3 -B "$SKILL_DIR/scripts/fortran_preflight.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" \
  --from-json "$WORK_DIR/reports/preflight.json" --stage-reports 2 \
  --confirmed "$WORK_DIR/kunpeng_confirmed.md"
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 2 --event end
```

## 重点盘点项

1. 三份画像初判：源平台（Windows/Linux、Intel/GNU、固定/自由格式、GBK/BOM/CRLF）、目标配置（编译器、数学库、MPI）、验证基线（是否存在单元测试或参考数值）。
2. 单编译器族核查：若依赖 MPI、HDF5、NetCDF、FFTW 等提供 `.mod` 文件的 Fortran 库，按 [single-compiler-family.md](references/single-compiler-family.md) 登记重编需求。
3. 免检清单匹配：缺 `$WORK_DIR/kunpeng_confirmed.md` 时先从 [kunpeng_confirmed_template.md](assets/kunpeng_confirmed_template.md) 复制；命中依赖写入 `stage_2_switch_list.md`，切换操作按 [kunpeng-confirmed-write.md](references/kunpeng-confirmed-write.md) 留待阶段 3 确认后执行。
