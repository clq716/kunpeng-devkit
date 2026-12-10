---
name: environment-prepare
description: 当需要在迁移 Fortran 项目前检查鲲鹏目标机的 CPU 架构、openEuler 版本、gfortran 或毕昇 flang、MPI、KML 与构建工具，并补齐缺失依赖时使用本 Skill（仅询问本机是否具备 Fortran 鲲鹏编译环境也触发）。不适用于修改 Fortran 源码、替换 MKL 调用或运行全仓回归。
license: MulanPSL-2.0
compatibility: 需要 Linux 环境、Python 3.9+；自动安装系统包需要包管理器与对应权限。
metadata:
  author: Kunpeng DevKit
---

# 阶段 1：环境检测与准备

按「探测 → 自动安装 → 复检」执行，本阶段不改动 `PROJECT_ROOT`，不向用户提问，装不上的项目写入 `stage_1_pending_items.md` 留待阶段 3 统一确认。

## 执行命令

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event start
python3 -B "$SKILL_DIR/scripts/fortran_preflight.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --stage-reports 1
python3 -B "$SKILL_DIR/scripts/tool_installer.py" --work-dir "$WORK_DIR"
python3 -B "$SKILL_DIR/scripts/fortran_preflight.py" \
  --project-root "$PROJECT_ROOT" --work-dir "$WORK_DIR" --stage-reports 1
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event end
```

## 工具配置与路线映射

路线所需工具由 [route-tools.json](assets/route-tools.json) 与 [tool-sources.json](assets/tool-sources.json) 统一驱动。自动安装失败、需要配置离线登记表或接入毕昇编译器时，按需读取：

- 机器级登记表与手动登记方法：[tool-registry.md](references/tool-registry.md)
- `gfortran` 与毕昇 `flang` 运行环境要点：[compiler-setup.md](references/compiler-setup.md)

## 执行边界

- 只读项目副本：禁止试编译、运行工程配置脚本或改动源码。
- 权限定界：写 `/opt/kunpeng-migration/manifest.json` 或装系统包失败时如实记入 `tool_install_report.json`，不得静默伪造通过。
