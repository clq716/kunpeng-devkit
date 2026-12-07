---
name: environment-prepare
description: 当需要在迁移 Go 项目前只读检查目标机的 CPU 架构、指令集特性、Go/Clang/DevKit 工具链及磁盘空间时使用本 Skill（即使只问当前机器能否编译或跑通 ARM64 Go 项目也应触发）。不适用于安装系统软件、修改环境变量或改动项目源码。
license: MulanPSL-2.0
compatibility: 需要 Linux 环境与 Python 3.9+，在目标 ARM64 主机上运行以采集真实 CPU 特性与工具链信息。
metadata:
  author: Kunpeng DevKit
---

# 阶段 1：环境检测与准备

本阶段通过单一只读脚本完成环境探测，严禁在用户确认前自动执行工具安装或 `sudo` 覆盖系统工具。

## 执行命令

```bash
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event start
python3 -B "$SKILL_DIR/scripts/preflight_scan.py" \
  --project-root "$PROJECT_ROOT" \
  --work-dir "$WORK_DIR" \
  --output "$WORK_DIR/reports/preflight.json" \
  --stage-reports 1 \
  --summary
python3 -B "$SKILL_DIR/scripts/state_manager.py" phase --work-dir "$WORK_DIR" --phase 1 --event end
```

脚本优先读取 `/opt/kunpeng-migration/manifest.json`，并采集：
- 目标机架构、CPU 型号、`/proc/cpuinfo` `Features`（`asimd`/`sve`/`sve2`/`crc32`/`aes`/`pmull`/`atomics`/`asimddp`/`i8mm`）与 `sve_vl_bytes`（取自 `/proc/sys/abi/sve_default_vector_length`，单位字节）；
- 已安装的全部 Go 版本、Clang（优先 LLVM-19）、`objdump`/`readelf`、DevKit CLI、`benchstat`、`qemu-x86_64`；
- 工作分区剩余磁盘空间（建议 ≥ 源码体积 × 5 且 ≥ 1 GB）及项目主构建系统（`go_mod`/`bazel`/`make`/`blade`）。

## 产物

| 文件 | 内容 |
| :--- | :--- |
| `reports/preflight.json` | 机器可读全量结果，阶段 2 与 `state_manager.py confirm` 直接复用 |
| `reports/environment_check_report.md` | 五张表：环境基础信息、Go 工具链、编译依赖状态、指令集能力、构建系统判定 |
| `reports/stage_1_pending_items.md` | 环境类待确认项（`env_` 前缀 YAML 块），无项时写「无待确认项」 |

## 执行边界

- 只读：不试编译、不运行探针、不安装工具、不修改 `PROJECT_ROOT` 与 `SOURCE_ROOT`。
- 不向用户提问：全部冲突项写入 `stage_1_pending_items.md`，由主控在阶段 3 统一提问。
- 缺失或版本不一致（Go 低于 `go.mod` 要求、存在可迁移 `.s` 但缺 `clang`、含 CGO/C/C++ 缺 `devkit`、磁盘不足）：
  由脚本汇总进 `stage_1_pending_items.md`；获得用户授权后再参考 [build-tools-reference.md](references/build-tools-reference.md) 或 [offline-dependencies.md](../references/offline-dependencies.md) 执行按需安装。
- 脚本已自动生成主机架构、Go 工具链与版本、Clang、DevKit、磁盘五类待确认项；脚本未探测的工具（如 CGO 所需的 `gcc`）由模型按同一 YAML 格式追加条目。
